# lab cluster backup

Nightly restic backup of the lab cluster's persistent volumes to Hetzner Object
Storage, driven by a CronJob. Weekly retention pass and integrity check
alongside it.

The reasoning that is shared with node01 — why restic, why object storage, why
Object Lock changes what pruning does, why the lifecycle policy exists — is in
[`hosts/node01/backup/README.md`](../../../hosts/node01/backup/README.md) and
[ADR 0004](../../../docs/decisions/0004-restic-to-object-storage.md). This file
covers only what is different here, which is most of the mechanism and none of
the principles.

## How it differs from node01

**It is reconciled by Flux.** node01's backup is a systemd timer installed by
hand, and its README names that as a real gap: nothing detects drift, so an
edit to the script on the box leaves the repo quietly wrong. Everything here is
a Kubernetes object, so Flux reverts drift within minutes.

**The backups are atomic.** `restic-backup.sh` on node01 opens by admitting it
walks a live filesystem, so a database is read over several minutes and what
lands in the repository is crash-consistent rather than atomic — and names the
fix it could not afford: snapshot a copy-on-write pool, back up the frozen
snapshot, delete it. RBD snapshots *are* copy-on-write, so that is exactly what
happens here.

**There is no SQLite dump step.** node01 needs SQLite's online-backup API
because its file walk copies `db.sqlite3`, `-wal` and `-shm` minutes apart and
can catch a set that does not belong together. A snapshot captures all three at
one instant — which is the power-cut case SQLite's WAL recovery is built for.
Vaultwarden moved here and needed no special handling.

**It is a separate repository.** Same bucket, its own prefix, its own password
and its own retention. node01's repository is a frozen archive now that the
machine is wiped — nothing writes to it, nothing else holds what it holds, and
its password is what keeps it readable.

## How it works

The driver CronJob, per target volume:

1. creates a `VolumeSnapshot` of the source PVC and waits for `readyToUse`
2. creates a PVC cloned from that snapshot, sized from `status.restoreSize`
3. creates a Job that mounts the clone and runs `restic backup`
4. pulls the Job's output into its own log, then deletes all three

It needs three objects rather than one because a pod whose PVC does not exist
yet is never scheduled — the volume is bound before any container runs, so the
pod that creates the clone cannot be the pod that mounts it.

The snapshot, the clone and the Job all live in the **source volume's**
namespace, because a `VolumeSnapshot` must share a namespace with its PVC, a
clone must share one with its snapshot, and a pod can only mount a PVC in its
own namespace. Only the orchestration is central.

## Reboots wait for it

kured may start a node's reboot between 03:00 and 06:00 UTC, and drains the
node first (`clusters/lab/kured/`); a drain approved late in that window
can end after 06:00. The backup starts at 02:00 Copenhagen time - 01:00 UTC in
winter, 00:00 in summer - and has taken about three and a half hours at the
longest. A drain that evicts the driver fails the run, because the driver's
Job allows no retry: on 2026-12-10 kured drained node02 at 03:02 UTC, took
the driver with it, and that night's backup failed. An evicted restic pod
does not fail the run by itself: the driver tries every failed target once
more after a pause.

So while any Job in this namespace is active, the alert `BackupRunning`
(`alerts.yaml`) fires. kured asks Prometheus for firing alerts on each pass,
before it takes its lock and drains, and while one outside its ignore list
is firing it approves no new drain, on any node. The alert goes to
Alertmanager's `null` receiver and sends no message. The Pi's rack display
counts firing alerts as problems and leaves this one out by name
(`hosts/exitnode/oled/`); anything new that counts them has to do the same.
It reads the Job, not the clock, so summer time and a new schedule change
nothing here.

What the hold does not cover:

- kured asks once per pass and not again while it drains (up to 30
  minutes) or before it reboots. A drain it approved before the alert fired
  goes on. A node that finds the lock taken asks again on its next pass.
- The alert starts up to about a minute after a Job does:
  kube-state-metrics is scraped, and the rule evaluated, every 30 seconds.
  A run that starts inside the window - one started by hand, or the weekly
  prune once it is resumed (Sundays 04:00 Copenhagen time, 03:00 UTC in
  winter) - can start after kured has already asked.
- It counts the Jobs in this namespace, so the driver, which stays active
  from the first target to the last. The restic Jobs run in the services'
  own namespaces and are not counted. If the driver fails or is killed, the
  alert ends within about a minute, while a restic Job it started can still
  be running until its own deadline, and `KubeJobFailed` fires 15 minutes
  after Prometheus first sees the Job as failed. In between, nothing from
  this run holds kured.
- It reads the Job's state from kube-state-metrics. While that cannot be
  scraped, the alert ends once its series go stale, and holds nothing.

Before starting a run by hand inside the window, take kured's lock yourself,
with the DaemonSet's version in the request, so that kubectl cannot
overwrite a lock kured takes in the same moment:

```sh
rv=$(kubectl -n kured get ds kured -o jsonpath='{.metadata.resourceVersion}') &&
  kubectl -n kured annotate ds kured --resource-version="${rv:?no version read}" \
    weave.works/kured-node-lock='{"nodeID":"manual"}'
```

Paste it whole. Without a version kubectl sends the request unguarded; the
`&&` and the `:?` keep the second part from running when the first fails or
prints nothing.

If it refuses, you have not taken the lock. If it says the annotation
already has a value, the lock is held, and the message shows the value.
kured writes the node's name into it, and keeps the lock from before that
node's drain until at least two hours after the node is back or the drain
was given up. Wait, and run the command again. If it reports a conflict, the
DaemonSet changed in between, by kured or by anything else. Run the command
again. Never add `--overwrite`. Start the run only once the command has
printed `annotated`, and release the lock when the run has finished
(`clusters/lab/kured/README.md`, "To hold reboots for a while").

A run that hangs would hold reboots with it, so the nightly Job has a
deadline of twenty hours (`activeDeadlineSeconds` in `cronjob-backup.yaml`):
it fails before the next night's run is due, and `KubeJobFailed` says so. A
failed run holds reboots in turn, through that alert, until its Job is
deleted - by hand once its log is read, or after three days.

[ADR 0009](../../../docs/decisions/0009-reboots-wait-for-the-backup.md) has
the alternatives.

## What is backed up

In this order - the driver works through them one at a time, so the volumes
whose loss would hurt most are written first:

| # | Volume | Why there |
|---|---|---|
| 1 | `vaultwarden/vaultwarden-data` | the passwords; unrecoverable |
| 2 | `paperless/paperless-data` | the original documents; the whole point of the service |
| 3 | `pocket-id/pocket-id-data` | every passkey, user and OIDC client - every login in the lab |
| 4 | `firefly/firefly-data` | the household's books |
| 5 | `home-assistant/home-assistant-config` | devices, automations, history |
| 6 | `n8n/n8n-data` | workflows and the credentials they hold |
| 7 | `vikunja/vikunja-data` | the task board |
| 8 | `mealie/mealie-data` | recipes and meal plans |
| 9 | `sparkyfitness/data-sparkyfitness-postgres-0` | the food diary, workouts and measurements |
| 10 | `sparkyfitness/sparkyfitness-data` | meal and progress photos |
| 11 | `dawarich/data-dawarich-postgres-0` | the location history; what a phone recorded is not recorded anywhere else |
| 12 | `dawarich/dawarich-storage` | the original import files - Google Timeline and the like |
| 13 | `immich/data-immich-postgres-0` | the photos' albums, named faces, favourites and descriptions; the photos themselves are on the NAS (below) |
| 14 | `notes/data-outline-postgres-0` | Outline's documents, their history, collections and users |
| 15 | `notes/outline-data` | the images and attachments in those documents |
| 16 | `karakeep/karakeep-data` | saved links and the copies of their pages, which outlive the sites |
| 17 | `manyfold/data-manyfold-postgres-0` | the 3D models' tags, creators and collections; the files themselves are on the NAS, each model's details beside them in `datapackage.json` |
| 18 | `bmm/data-bmm-postgres-0` | BMM's profiles, connected accounts (their access tokens encrypted), posts and schedule, API tokens and audit log |
| 19 | `bmm/bmm-data` | the images uploaded to BMM for posts |
| 20-21 | Grafana, Alertmanager | dashboards and silences; convenient, not critical |
| 22 | `minecraft/minecraft-data` | the world |
| 23 | `plex/plex-config` | Plex's library database, watch history and settings; the films themselves are on the NAS |
| 24 | `cloudbeaver/data-cloudbeaver-postgres-0` | CloudBeaver's users and sessions; the shared connections are in git |
| 25 | `cloudbeaver/cloudbeaver-workspace` | the SQL scripts and own connections saved in CloudBeaver |
| 26 | `termix/termix-data` | the servers saved in Termix and their passwords and SSH keys, encrypted with the key in its Secret |
| 27 | `forgejo/forgejo-data` | the git server: the repositories that live only there, users and issues; the GitHub mirrors could be pulled again |
| 28 | `data/data-clickhouse-0` | the warehouse's history |
| 29-30 | `agents/slot-2`, `agents/slot-3` | session transcripts and unpushed work |
| 31 | `knowledge/data-postgres-0` | the knowledge base's documents, passages and sync state; Qdrant vectors are rebuilt from the sources |

Staged, not on the list yet: `music-assistant/music-assistant-data`, Music
Assistant's library, accounts and tokens, and play history. Its RoleBinding and
`restic-repo` Secret are in place; the target joins `BACKUP_TARGETS` in a later
change, once the owner has seen those, the volume and its data live
(`clusters/lab/music-assistant/README.md`, "Stages"). Listing it before then
would fail that target, and with it the night's run.

Firefly is near the front because the household's books cannot be rebuilt,
and because an agent can now delete through the Firefly
broker (`clusters/lab/firefly-broker/`) - the backup is the only undo.
ClickHouse is near the end because it is large and less urgent: the
services' own data is in their own volumes, and what only ClickHouse holds
is history - every snapshot ever taken, Home Assistant's state changes, the
logs. Its snapshot is crash-consistent, which MergeTree survives the way it
survives a power cut: parts are written whole and renamed into place.

The agent volumes were an exclusion at first - "a git clone, a login and
caches". What that missed is that each one holds every Claude Code session's
full transcript, and whatever work is not pushed yet. They go near the end
because they are the largest set. Their restic pod is different: `agents`
enforces the `restricted` Pod Security profile, which refuses a root pod, so
the driver runs restic there as uid 1000 under that profile
(`RESTIC_NONROOT_NAMESPACES`) - enough to read every file, since the agents
write everything as that uid. The agents quota keeps one pod's room for it.
`forgejo` is the same: `restricted`, and every file is uid 1000's.

Six agent homes left the list when their pods were retired: `homelab`,
`brand`, `epicurus`, `scratch`, `slot-1` and `slot-4`. Their claims went with
their manifests, and `ceph-block` deletes the volume behind a deleted claim
(`reclaimPolicy: Delete`), so their last snapshots here, under
`/data/agents/<name>`, are the only copy. The forget policy keeps them
([Known limitations](#known-limitations)) for as long as that policy and the
repository last; that is not a promise. Getting one back cannot follow
[Restoring](#restoring) as written, which assumes a root pod: `agents`
admits only `restricted` pods. The steps for an agent volume, never yet
tried, are in
[the agent pods runbook](../../../docs/runbooks/agent-pods.md#getting-files-back).

The `data` namespace allows no internet by default, so the restic pod gets
its way to the bucket from a policy of its own there
(`clusters/lab/data/networkpolicy.yaml`), matched by the label this driver
puts on every restic pod.

Vaultwarden is the reason this exists and is listed first on purpose: the
driver works through targets in order, so the one volume whose loss is
unrecoverable is written before the two that are merely convenient.

The exclusions are node01's own arguments from
[`restic-excludes.txt`](../../../hosts/node01/backup/restic-excludes.txt)
applied to this cluster:

| Volume | Why not |
|---|---|
| Prometheus | 15d retention and an 8GB cap, so it already deletes itself; its blocks churn constantly and losing it costs history, not capability |
| Loki | same argument at 7d, and its logs only start when Alloy was deployed |
| `photon/photon-data` | Photon's geocoding index, downloaded and built again by its next start (`clusters/lab/photon/README.md`) |
| `immich/immich-ml-cache` | Immich's machine-learning models, downloaded again on first use |
| `plex-media`, the films and series | an NFS volume on the NAS, like the photo library, and the films can be had again |
| `immich-library`, the photo library | an NFS volume on the NAS, which this driver cannot snapshot. The NAS snapshots it with ZFS; its off-site copy is the NAS's own business, not this repository's (`clusters/lab/immich/README.md`, Backup) |
| `manyfold-library`, the 3D models | an NFS volume on the NAS, like the photo library; the NAS snapshots it with ZFS (`clusters/lab/manyfold/README.md`, Backup) |
| `karakeep/karakeep-meilisearch` | Karakeep's search index, built again from its database by "Reindex all bookmarks" (`clusters/lab/karakeep/README.md`) |

Adding a volume is one entry in `BACKUP_TARGETS`, a `RoleBinding` in its
namespace, and a copy of the Secret below. The private Flux source adds its
own volumes the same way, through the ConfigMap `backup-extra`
(`BACKUP_TARGETS_EXTRA`, `clusters/lab/private/README.md`); they are backed
up after the ones here. Three things have to line up rather
than one, which is more work than node01's default-include file walk and buys
something back: a volume cannot end up backed up by accident, and cannot
quietly stop being backed up either.

## Install

### 1. The credentials

The Secret is **not in git** and cannot be — it is the one thing here that is
not reconstructible. It must exist in `backup` (for the prune job) and in every
namespace named in `BACKUP_TARGETS` (for the restic Jobs), because Secrets do
not cross namespaces.

Shape — real values go here and nowhere else:

```
RESTIC_REPOSITORY=s3:https://fsn1.your-objectstorage.com/baakhoff-lab-backup/lab
RESTIC_PASSWORD=<a NEW password, not node01's>
AWS_ACCESS_KEY_ID=<Hetzner S3 access key>
AWS_SECRET_ACCESS_KEY=<Hetzner S3 secret key>
HC_URL=<healthchecks.io ping URL, nightly lab backup>
HC_PRUNE_URL=<healthchecks.io ping URL, weekly lab prune>
```

`/lab` on the end of the repository URL is what makes this a separate
repository inside the existing bucket. The bucket's `lifecycle.json` already
applies to the whole bucket, so nothing needs re-applying there.

`RESTIC_PASSWORD` must also exist **outside this cluster**. A backup whose
password only lives in the thing it protects is not a backup.

Create it once per namespace and encrypt in place:

```
kubectl create secret generic restic-repo \
  --namespace backup \
  --from-env-file=/path/to/backup.env \
  --dry-run=client -o yaml > clusters/lab/backup/restic-repo.sops.yaml

sops --encrypt --in-place clusters/lab/backup/restic-repo.sops.yaml
```

Repeat for every namespace holding a backed-up volume — one per namespace in
the table above — into `restic-repo-<namespace>.sops.yaml`.
The quickest way from an existing copy, without the values ever touching the
screen:

```
sops -d clusters/lab/backup/restic-repo-vaultwarden.sops.yaml \
  | sed -E 's/^( +)namespace: vaultwarden$/\1namespace: <namespace>/' \
  > clusters/lab/backup/restic-repo-<namespace>.sops.yaml
grep -E '^ +namespace:' clusters/lab/backup/restic-repo-<namespace>.sops.yaml
sops --encrypt --in-place clusters/lab/backup/restic-repo-<namespace>.sops.yaml
```

The `grep` must show the new namespace before encrypting: sops writes these
files with four-space indentation, so a `sed` that expects two changes
nothing, silently. The files are the same secret differing only in
`metadata.namespace`, which is the same pattern the cert-manager Cloudflare
token follows.

The driver checks for this Secret — and for two of its keys — in every target's
namespace before it takes a single snapshot, and fails that target in seconds
with a message naming the namespace. Without that check a missing Secret is
close to invisible: the Job is created, its pod sits in
`CreateContainerConfigError` being retried, and a pod that never starts is not
a *failed* pod, so nothing marks the Job failed and the run simply waits out
its timeout.

Delete the plaintext env file afterwards. The pre-commit hook asserts every
staged `*.sops.yaml` is actually encrypted, but only if
`git config core.hooksPath .githooks` has been run in your clone.

### 2. Initialise the repository

Run once, ever. On an already-initialised repository it fails harmlessly.

```
kubectl -n backup run restic-init --rm -it --restart=Never \
  --image=restic/restic:0.19.1 \
  --overrides='{"spec":{"containers":[{"name":"restic-init","image":"restic/restic:0.19.1","args":["init"],"envFrom":[{"secretRef":{"name":"restic-repo"}}]}]}}'
```

### 3. Confirm the target names

The Grafana claim's name is predictable. The Alertmanager one is generated by
the prometheus-operator from the StatefulSet and its volumeClaimTemplate, is
about 98 characters long, and is sensitive to the chart version:

```
kubectl -n monitoring get pvc
```

If either differs from `BACKUP_TARGETS` in `cronjob-backup.yaml`, fix the
manifest. The driver fails loudly on a name it cannot resolve rather than
skipping it — a backup that silently omits the volume it was asked about is the
worst outcome available, because everything stays green.

### 4. Run it once, watched

```
kubectl -n backup create job --from=cronjob/backup backup-manual
kubectl -n backup logs -f job/backup-manual
```

## Verification

A snapshot listing is the only thing that proves the backup exists. A completed
Job proves a container exited zero, which is not the same claim.

```
kubectl -n backup run restic-check --rm -it --restart=Never \
  --image=restic/restic:0.19.1 \
  --overrides='{"spec":{"containers":[{"name":"restic-check","image":"restic/restic:0.19.1","args":["snapshots"],"envFrom":[{"secretRef":{"name":"restic-repo"}}]}]}}'
```

Expect one snapshot per target per night, all with host `lab`, each with its
own path under `/data/<namespace>/<pvc>`.

A snapshot of **zero files** is the one failure this listing cannot show you,
because it looks exactly like every other line in it. The restic Job refuses to
write one: it asserts the clone holds at least one file before `restic backup`
runs, and fails the target if it does not. That guard exists because a run on
2026-09-19 fired before a cutover had copied any data in and produced precisely
that — `processed 0 files, 0 B`, `==> ok`, `all targets backed up`, and a green
heartbeat. An empty snapshot is worse than a missing one, because it is the
newest for its path, so the restore in step 2 below exits zero having written
nothing.

One empty volume passes: one that has never been backed up. A volume added
to the backup before anything is on it - SparkyFitness's photos, until the
first photo - logs `EMPTY: ... nothing to back up yet, no snapshot written`
and counts as backed up. An empty volume that already has snapshots still
fails the target.

## Restoring

There is no way to restore *into* a volume a running workload has mounted, so
the shape is always: restore into a fresh PVC, then swap the workload onto it.

Only the swap needs downtime. The restore itself runs with everything up, which
is worth knowing because it moves the slow part outside the outage — the
rehearsal below was performed with Grafana serving traffic throughout.

1. **Create a PVC** of at least the original size, `storageClassName:
   ceph-block`.

2. **Run a Job** mounting that PVC at `/restore`, with `envFrom` the
   `restic-repo` Secret in that namespace, and args:

   ```
   restore latest --host lab --path /data/<namespace>/<pvc> --target /restore
   ```

   `--path` is what selects the right volume: every snapshot in this repository
   shares the host `lab`, so the path is the only thing distinguishing them.
   The files land at `/restore/data/<namespace>/<pvc>/`, mirroring the absolute
   path they were backed up from.

3. **Count what came back, before trusting it.** A `--path` that does not match
   restores nothing and exits zero, so a silent no-op is indistinguishable from
   success unless something asserts on the result. Mount the same claim in a
   throwaway Job and compare against the snapshot's own figures from
   `restic snapshots`:

   ```sh
   d=/restore/data/<namespace>/<pvc>
   [ -d "$d" ] || { echo "FAIL: --path did not match"; exit 1; }
   find "$d" -type f | wc -l
   du -sb "$d"
   ```

4. **Scale the workload to zero** so the RBD image is unmapped.

5. **Point the workload at the new claim** and scale it back up.

**Rehearsed 2026-09-19**, on Grafana's volume rather than on anything that
matters. Snapshot `ec08e5eb` restored into a fresh `ceph-block` claim in seven
seconds, and the filesystem afterwards held 1244 files and 528,950,384 bytes
against the snapshot's own 503.802 MiB — the gap is `du` counting directory
entries that restic does not, and the two agreeing to that tolerance is the
result being claimed.

Two things it settled beyond "the bytes come back". `grafana.db` returned owned
by uid 472 rather than root, so ownership survives the round trip; a restore
that flattened it would hand you a workload that starts and then cannot read its
own database, which fails much later and much less obviously. And steps 1–3 ran
with the workload up, which is what established that the scale-down belongs to
the swap rather than to the restore.

What it does not settle: whether a restored database is *consistent*. The RBD
snapshot is taken while the workload writes, so what comes back is the
power-cut case — SQLite's WAL recovery handles it, and that is the guarantee
being relied on, not one this rehearsal verified.

## When the check finds missing packs

The weekly prune runs `restic check` before it deletes anything and again at
the end. Either one failing with `pack <id>: does not exist`, `<id> not found
in repository` or `packs from index missing in repo` means a pack file the
index still lists is gone from the bucket.

Get it back before repairing anything. The bucket is versioned (Object Lock,
see node01's README), so a deleted pack is a delete marker over a noncurrent
version that the lifecycle rule keeps for **30 days**. Copying that version
back over its key restores it, and only adds to the bucket. Put the pack IDs
from the check's output in `P`:

```
P="<pack id> <pack id>"
kubectl -n backup run s3-restore --restart=Never --image=amazon/aws-cli:2.38.5 \
  --overrides='{"spec":{"containers":[{"name":"s3-restore","image":"amazon/aws-cli:2.38.5","command":["/bin/sh","-c"],"args":["set -e; E=--endpoint-url=https://fsn1.your-objectstorage.com; B=baakhoff-lab-backup; for p in '"$P"'; do k=lab/data/$(echo $p | cut -c1-2)/$p; d=$(aws s3api list-object-versions $E --bucket $B --prefix $k --query DeleteMarkers[0].LastModified --output text); v=$(aws s3api list-object-versions $E --bucket $B --prefix $k --query Versions[0].VersionId --output text); echo == $k deleted=$d version=$v; if [ x$v != xNone ]; then aws s3api copy-object $E --bucket $B --key $k --copy-source $B/$k?versionId=$v --query CopyObjectResult.LastModified --output text; fi; done; echo DONE"],"env":[{"name":"AWS_DEFAULT_REGION","value":"fsn1"}],"envFrom":[{"secretRef":{"name":"restic-repo"}}]}]}}'
kubectl -n backup logs -f s3-restore
kubectl -n backup delete pod s3-restore
```

`deleted=` is when the pack went, which names the run that deleted it.
`version=None` means there is no old version to bring back. Then rebuild the
index from what is in the bucket, and check:

```
kubectl -n backup run restic-check --restart=Never --image=restic/restic:0.19.1 \
  --overrides='{"spec":{"containers":[{"name":"restic-check","image":"restic/restic:0.19.1","command":["/bin/sh","-c"],"args":["restic repair index && restic check"],"envFrom":[{"secretRef":{"name":"restic-repo"}}]}]}}'
kubectl -n backup logs -f restic-check
kubectl -n backup delete pod restic-check
```

A check stops at the first missing packs it lists, so a second round can turn
up more: `repair index` names them as `removing not found pack file <id>`, and
those go into `P` for the next round. Repeat until it ends `no errors were
found`.

A check can also name a tree or blob that no pack in the index holds, so there
is no pack ID to put in `P`. Then bring back every pack the bucket still keeps
a deleted version of. Packs that really were unneeded only cost space until the
next prune drops them again:

```
kubectl -n backup run s3-fix --restart=Never --image=amazon/aws-cli:2.38.5 \
  --overrides='{"spec":{"containers":[{"name":"s3-fix","image":"amazon/aws-cli:2.38.5","command":["sleep","7200"],"env":[{"name":"AWS_DEFAULT_REGION","value":"fsn1"}],"envFrom":[{"secretRef":{"name":"restic-repo"}}]}]}}'
kubectl -n backup wait --for=condition=Ready pod/s3-fix --timeout=120s
kubectl -n backup exec -i s3-fix -- bash -s <<'EOF'
E=--endpoint-url=https://fsn1.your-objectstorage.com; B=baakhoff-lab-backup
export E B
aws s3api list-object-versions $E --bucket $B --prefix lab/data/ --query "DeleteMarkers[?IsLatest].[Key]" --output text > /tmp/keys
echo "deleted packs: $(wc -l < /tmp/keys)"
one() {
  v=$(aws s3api list-object-versions $E --bucket $B --prefix "$1" --query "Versions[0].VersionId" --output text)
  if [ "x$v" = xNone ]; then echo "none $1"; return; fi
  aws s3api copy-object $E --bucket $B --key "$1" --copy-source "$B/$1?versionId=$v" >/dev/null && echo "ok $1" || echo "fail $1"
}
export -f one
xargs -P 8 -I{} bash -c 'one {}' < /tmp/keys > /tmp/result
cut -d' ' -f1 /tmp/result | sort | uniq -c
EOF
kubectl -n backup delete pod s3-fix
```

Then `repair index && check` as above. If `repair index` stops on a lock left by
a pod that is gone, put `restic unlock && ` in front of it: without
`--remove-all`, it removes only locks nobody has refreshed for 30 minutes.

Run nothing that prunes while a check fails. A prune on an index that points at
missing packs drops them from it and repacks around them, and that loses more. Only a pack with no
version left calls for `restic repair snapshots --forget`, which cuts what
it held out of the snapshots that used it. The next nightly backup uploads
that data again if the volume still has it.

On 2026-10-26 this recovered ten packs deleted by the prunes of 10-11, 10-18
and 10-25. One snapshot, Dawarich's storage of 10-23, had been dropped with
`restic forget` before the old versions were found. Nothing else was lost.

On 2026-11-02 and 11-03 it took three rounds: 21 packs, then 22 more, then all
1,340 the bucket still kept, for one tree and three files that no listed pack
held. The deletions dated 10-11, 10-18 and 10-25, and twelve were from 10-26
12:46 UTC, during that day's recovery, not from a prune. The two oldest packs
had about a week of their 30 days left. Nothing was lost.

## Known limitations

- **The prune has deleted packs that were still needed, cause unknown.** The
  prunes of 2026-10-11, -18 and -25 each deleted packs that live snapshots
  still referenced, with no backup running at the time. The suspect is an
  incomplete S3 listing during the prune, a failure the restic forum describes
  on S3-compatible stores, but nothing here proves it. What contains it: the
  bucket keeps a deleted pack for 30 days, and the prune checks the repository
  before and after, so a loss shows up within a week and is recovered as in
  the section above. Not always within a week, as it turned out: the
  2026-11-01 check found packs from 10-11, three weeks old. So the prune is
  suspended (`suspend: true` in cronjob-prune.yaml) until the cause is known.
  Meanwhile nothing is deleted, and the bucket grows by what the nightly
  backups add.

- **The swap has not been rehearsed, only the restore.** Steps 1–3 above ran on
  2026-09-19; pointing a live workload at a restored claim and starting it has
  not been done, so that half of the procedure is still a plan.
- **A restored database is crash-consistent, not quiesced.** Nothing flushes or
  locks a workload before its snapshot, so every restore is the power-cut case.
  Fine for SQLite with WAL recovery, which is what the volumes here hold; not
  something to assume for an engine that does not recover as gracefully.
- **`HC_URL` only covers the backup.** It catches a backup that stops running;
  it says nothing about the cluster. That broader gap is now closed separately —
  Alertmanager's Watchdog goes to its own healthchecks.io check, see the note in
  `clusters/lab/monitoring/helmrelease.yaml`. Its own check rather than a share
  of node01's, because a single check pinged by two machines goes red only when
  both of them stop.
- **The cluster can delete its own backups.** The credential in the Secret has
  full access to the bucket, so a compromise of the cluster is a compromise of
  the backup — identical to node01's position and for the same reason: a
  Hetzner S3 key is project-scoped rather than bucket-scoped. Unchanged, and
  still not fixed.
- **A volume dropped from `BACKUP_TARGETS` keeps its snapshots forever**,
  because retention groups by path and nothing adds to that group again. Often
  what you want; nothing will remind you.
- **The driver image is 300MB of Alpine with kubectl, helm, kustomize and the
  AWS CLI in it**, because both official kubectl images are distroless and have
  no shell to run the driver in. An image built in this repo holding exactly
  kubectl and restic would replace it and let the driver and the restic Jobs
  share one image.
