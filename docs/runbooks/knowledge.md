# Knowledge base: turning it on and off

The initial release in `clusters/lab/knowledge/` shipped off. Use separate pull
requests to `main` in the order below, including the two changes in Step 2.
After Flux applies each commit, verify that step before continuing. CI checks
compatible settings and encrypted Secret structure; it cannot prove which
change landed or reconciled first, credentials, provider policy, backups, or
that an operator completed a check. One commit does not apply atomically.

## Before you start

- Verify that the knowledge image containing the reviewed provider and source
  changes was built and published on `main`. Use `PROVIDER.md` and `SOURCES.md`
  from that exact release's `images/knowledge/` source tree.
- Before Step 1, dispatch **knowledge manifests** with `store_smoke` set on
  a revision containing these exact manifests. Require the disposable Linux
  job to pass for both digest pins with manifest users, groups, writable
  mounts and read-only roots. Its mounts are temporary, not Ceph; it does not
  replace the live checks in Step 1. The companion application integration
  run is not this check.
- From an owner workstation, confirm the three workloads are at `0/0`, the
  `knowledge-sync` CronJob is suspended, and there are no claims or Secrets:

```bash
kubectl -n knowledge get deploy,statefulset,cronjob,pvc,secret
```

- Begin with a source principal that can read only synthetic documents. Do
  not broaden its visibility until the retention and access checks pass and
  that broader audience has been explicitly approved.
- Commands below are owner-only. Use Bash from the checkout root, a trusted
  terminal without tracing or session recording, `jq`, and SOPS with support
  for `set --value-stdin`. Do not paste secret-bearing output into a session.

### Stage credentials outside Git

Load this Bash block once in the workstation shell. It writes any readable
material to a private directory outside the checkout, verifies encryption
status and a clean decrypt/MAC check without displaying the result, then
installs only the verified ciphertext. A failure stops the step; do not stage
anything. Cleanup runs on exit and normal signals; if the shell is killed
forcibly, remove the private temporary directory before retrying.

```bash
stage_secret() (
  set +x
  set -euo pipefail
  umask 077
  local dst="$1" repo scratch tmp out install_tmp=''
  shift
  repo=$(git rev-parse --show-toplevel)
  [[ $(pwd -P) == "$repo" ]]
  [[ ! -L "$dst" && ! -d "$dst" ]]
  scratch=$(cd /tmp && pwd -P)
  case "$scratch/" in "$repo/"*) exit 1;; esac
  tmp=$(mktemp -d "$scratch/knowledge-secret.XXXXXXXX")
  trap 'rm -rf -- "$tmp"; if [[ -n "$install_tmp" ]]; then rm -f -- "$install_tmp"; fi' EXIT
  trap 'exit 1' HUP INT TERM
  out="$tmp/secret.sops.yaml"
  export SOPS_CONFIG="$repo/.sops.yaml"
  "$@" "$out" "$repo/$dst" >/dev/null 2>&1
  sops filestatus "$out" 2>/dev/null | jq -e '.encrypted == true' >/dev/null
  sops decrypt "$out" >/dev/null 2>&1
  install_tmp=$(mktemp "${dst%/*}/.knowledge-ciphertext.XXXXXXXX")
  install -m 0600 "$out" "$install_tmp"
  mv -f -- "$install_tmp" "$dst"
  install_tmp=''
)

create_runtime() {
  local out="$1" dst="$2" tmp="${1%/*}"
  [[ ! -e "$dst" ]] || return 1
  openssl rand -hex 24 | tr -d '\n' > "$tmp/PGPASSWORD"
  openssl rand -hex 32 | tr -d '\n' > "$tmp/QDRANT_API_KEY"
  openssl rand -hex 32 | tr -d '\n' > "$tmp/KNOWLEDGE_TOKEN"
  kubectl create secret generic knowledge-runtime --namespace knowledge --type=Opaque \
    --from-file="$tmp/PGPASSWORD" --from-file="$tmp/QDRANT_API_KEY" \
    --from-file="$tmp/KNOWLEDGE_TOKEN" --dry-run=client -o yaml > "$tmp/runtime.yaml"
  sops encrypt --filename-override "$dst" "$tmp/runtime.yaml" > "$out"
}

copy_restic() {
  local out="$1" dst="$2"
  [[ ! -e "$dst" ]] || return 1
  sops decrypt --output-type json clusters/lab/backup/restic-repo-vaultwarden.sops.yaml \
    | jq -e '
        select(.apiVersion == "v1" and .kind == "Secret" and .metadata.name == "restic-repo" and .metadata.namespace == "vaultwarden")
        | select((.data == null) != (.stringData == null))
        | (.data // .stringData) as $source
        | select(($source | type) == "object")
        | ($source | del(.HC_URL, .HC_PRUNE_URL)) as $fields
        | select(($fields | keys) == ["AWS_ACCESS_KEY_ID","AWS_SECRET_ACCESS_KEY","RESTIC_PASSWORD","RESTIC_REPOSITORY"])
        | select(all($fields[]; type == "string" and length > 0))
        | (if .data != null then $fields else ($fields | map_values(@base64)) end) as $data
        | {apiVersion:"v1", kind:"Secret", type:"Opaque", metadata:{name:"restic-repo", namespace:"knowledge"}, data:$data}
      ' \
    | sops encrypt --input-type json --output-type yaml --filename-override "$dst" > "$out"
}

set_runtime_key() {
  local name="$1" out="$2" dst="$3" value
  case "$name" in OPENROUTER_API_KEY|OUTLINE_API_KEY|PAPERLESS_API_TOKEN|KARAKEEP_API_KEY|VIKUNJA_API_TOKEN) ;; *) return 1;; esac
  # Read from the terminal, even when diagnostic stderr is suppressed.
  printf '%s: ' "$name" > /dev/tty
  IFS= read -rs value < /dev/tty
  printf '\n' > /dev/tty
  [[ -n "$value" ]] || return 1
  cp -- "$dst" "$out"
  printf '%s' "$value" | base64 | tr -d '\n' | jq -Res 'select(length > 0)' \
    | sops set --value-stdin "$out" "[\"data\"][\"$name\"]"
}

copy_mcp_bearer() {
  local out="$1" dst="$2"
  cp -- "$dst" "$out"
  sops decrypt --extract '["data"]["KNOWLEDGE_TOKEN"]' clusters/lab/knowledge/secret.sops.yaml \
    | jq -Res 'rtrimstr("\n") | select(test("^[A-Za-z0-9+/]+={0,2}$"))' \
    | sops set --value-stdin "$out" '["data"]["KNOWLEDGE_TOKEN"]'
}
```

Treat this as workstation-only. Review the encrypted manifest shape in CI;
never decrypt to the worktree to check it. Do not use an old key if a step fails.

## Step 1: Start the stores

Generate the three runtime values. The provider and source keys come later:

```bash
stage_secret clusters/lab/knowledge/secret.sops.yaml create_runtime
```

Set `replicas: 1` in both `postgres.yaml` and `qdrant.yaml` in the same commit.
On a fresh claim, Postgres sets the password from `PGPASSWORD` and initializes
TCP host authentication as SCRAM-SHA-256, without changing the local bootstrap
socket. Neither changing the Secret nor setting `POSTGRES_INITDB_ARGS` rewrites
an existing claim. After Flux applies the change, check both StatefulSets and
claims. `postgres-0` and `qdrant-0` must be ready; `data-postgres-0` (5 GiB)
and `storage-qdrant-0` (10 GiB) must be `Bound` on `ceph-block`.

```bash
kubectl -n knowledge get statefulset,pod,pvc
```

`pg_isready` checks whether the server accepts connections; it does not prove
authentication. Separately require a SQL query over pod-local loopback TCP with
libpq requiring SCRAM-SHA-256. This does not test the Service or NetworkPolicy
path. The remote shell supplies the credential in the client's environment:

```bash
kubectl -n knowledge exec statefulset/postgres -- sh -ec '
  exec 2>/dev/null
  set +x
  PGPASSWORD="${POSTGRES_PASSWORD:?}" psql -X -w -h 127.0.0.1 -p 5432 -U "$POSTGRES_USER" \
    -d "dbname=$POSTGRES_DB require_auth=scram-sha-256 connect_timeout=5" -Atc "SELECT 1"
'
```

Require exit zero and output `1`. Stop if this fails, including on an older
claim; do not weaken the check or treat this as a credential migration. For
Qdrant, forward the REST port to loopback only:

```bash
kubectl -n knowledge port-forward statefulset/qdrant 6333:6333
```

In another checkout-root Bash shell, this check prints only paths and status
codes, uses finite timeouts, and neither follows redirects nor supplies keys in
process arguments. `/readyz` must return `200`; unauthenticated `/collections`,
`/dashboard` and `/dashboard/` must return `401`. With the key, `/collections`
must return `200` and both dashboard paths must return `404`.

```bash
(
  set +x
  set -euo pipefail
  key=$(sops decrypt --extract '["data"]["QDRANT_API_KEY"]' clusters/lab/knowledge/secret.sops.yaml 2>/dev/null | base64 -d)
  [[ "$key" =~ ^[a-f0-9]{64}$ ]]
  probe() {
    local path="$1" expected="$2" header="$3" status
    status=$(printf '%s' "$header" | curl -q --noproxy '*' -sS --max-time 5 -H @- \
      -o /dev/null -w '%{http_code}' "http://127.0.0.1:6333$path")
    printf '%s %s\n' "$path" "$status"
    [[ "$status" == "$expected" ]]
  }
  probe /readyz 200 ''
  for path in /collections /dashboard /dashboard/; do probe "$path" 401 ''; done
  probe /collections 200 "api-key: $key"
  for path in /dashboard /dashboard/; do probe "$path" 404 "api-key: $key"; done
)
```

Close the port-forward. Stop on any mismatch.

## Step 2: Add the database to the nightly backup

**2a. Stage and verify the Secret.** If there is no retained `restic-repo`
Secret for `knowledge`, create it with the create-only helper:

```bash
stage_secret clusters/lab/backup/restic-repo-knowledge.sops.yaml copy_restic
```

Land the encrypted Secret on `main` without a backup target. Confirm it is
on `main` and Flux has applied it before opening the target change. For an
already retained Secret, confirm those same conditions instead of running
the helper again. Check the live Secret's presence without displaying data:

```bash
kubectl -n knowledge get secret restic-repo -o name
```

**2b. Enroll the target separately.** Append `knowledge/data-postgres-0` to
`BACKUP_TARGETS` in `clusters/lab/backup/cronjob-backup.yaml` and add its row
in the backup README. Wait for the new driver template to be applied.
Qdrant is not a target. The driver's Role narrows direct GET to
`restic-repo`, but Jobs it creates can mount other Secrets. The backup driver
must be trusted with namespace Secrets, including provider and source keys.

After the first run with the new target, follow the [backup runbook's
repository verification](../../clusters/lab/backup/README.md#verification).
Find the new run's `knowledge/data-postgres-0` section and record its
`snapshot <id> saved` ID (not a log transcript). In the configured repository,
use `restic snapshots --host lab --path /data/knowledge/data-postgres-0 --json`
to verify its full ID, exact path, host and time. Check those against this run,
not an earlier snapshot. Use `restic stats --mode restore-size --json <full-id>`
and require both `total_file_count` and `total_size` greater than zero. Record
only the ID, time and counts. A completed Job or `ok` is not proof: the driver
can succeed on an empty fresh volume without saving a snapshot. No new
nonempty snapshot for that exact target means stop here. These checks are
backup evidence, not a test restore.

## Step 3: Approve the provider

Use the exact deployed release's `PROVIDER.md` checklist, not a model from a
UI example. This is an operator attestation, not something inferred from a
key, an HTTP response, or the manifest. Before setting the flag:

1. Create a dedicated inference key with a small credit limit. Confirm this
   exact key is directly assigned to the dedicated guardrail; do not supply
   a management key to the service.
2. In that guardrail, enable ZDR for Anthropic, Google, OpenAI, xAI and other
   model groups. Deny Safety Retention explicitly: set
   `allow_safety_retention_google`, `allow_safety_retention_openai` and
   `allow_safety_retention_other` to `false`. Deny provisional providers,
   paid/free model training and free
   model publication. Set a small `limit_usd` and `reset_interval` together;
   leave data regions unset or include `global`. Allow exactly the models
   `openai/text-embedding-3-large` and `cohere/rerank-5-pro`, and exactly the
   providers `azure` and `cohere`. In the eligibility preview, verify the
   first model can route only to Azure and the second only to Cohere. If an
   optional verified-ZDR setting is used, it must also pass the smoke.
3. In the account, check Input & Output Logging and Broadcast are off or the
   key is excluded from each logging/broadcast destination. Turn off OpenRouter
   use of inputs/outputs and model training. Confirm there are no default
   plugins or BYOK keys. Verify the account and guardrail settings together,
   including any settings that could override or widen retention.
4. In an isolated workstation environment with the released package and its
   dependencies, load the dedicated key without echo from the secret store
   into `OPENROUTER_API_KEY` for the smoke process only, and set
   `KNOWLEDGE_ZDR_VERIFIED=true` for that process only. Run
   `python -m knowledge.provider --smoke`. Require both pinned-route synthetic
   positives and a separate denial on each probe: `403`, or a `404` the smoke
   prints as `HTTP 404 observed with guardrail model-refusal wording`; any
   other answer fails the smoke. Check the documented success output and zero
   exit. The two positives are billed. The two 403s alone, or that 404 in
   place of either, do not prove allowlist enforcement: confirm the denial
   reasons with the guardrail configuration and provider-side evidence,
   without enabling input/output logging. Stop if a denial could instead be a
   quota, routing, privacy, data-policy, permission or other policy error. Do
   not improvise other probes, send real text, or weaken the guardrail.
   Remove any local key copy from the shell.

Only after all checks pass, stage the same approved key:

```bash
stage_secret clusters/lab/knowledge/secret.sops.yaml set_runtime_key OPENROUTER_API_KEY
```

In the same commit, set `KNOWLEDGE_ZDR_VERIFIED: "true"` in `deployment.yaml`
and `cronjob.yaml`. The only running pods are still the stores. Reattest on
any change to the account, guardrail, key, or provider implementation. If
trust is in doubt, use the emergency stop before investigating.

### One-time Step 3 exception (2026-12-19)

The owner approved Step 3 only for Knowledge 0.1.3 and its dedicated key.
The owner attested to the privacy and guardrail checklist and accepted the
successful approved synthetic embedding and rerank calls. The full smoke
did not pass: the first exclusion probe returned an unrecognized `404`,
and the second did not run. This result does not establish the cause or
verify the exclusions.

The Step 2 backup target was enrolled, but the owner deferred proof of a
nonempty snapshot at that point. It was verified later the same day: nonzero
file count and size for the exact Postgres path. No restore was tested.

At that date this exception allowed only staging the encrypted key and
setting both approval flags. It did not authorize indexing or enable
traffic: sources stayed empty, API replicas stayed at zero, sync stayed
suspended and discovery stayed off. The owner authorized the later steps
separately; see the Step 4 exception. The exclusion probes were not run
again and remain unverified. The standard requirements above are unchanged.

## Step 4: Index the first source

Use the scopes in the released `SOURCES.md`. Start with Outline: a dedicated
Viewer and a scoped key for `/api/documents.list` and `/api/documents.info`,
with access only to the approved collections. If the service cannot provide
narrow enough read-only access, leave it off.

```bash
stage_secret clusters/lab/knowledge/secret.sops.yaml set_runtime_key OUTLINE_API_KEY
```

Set `KNOWLEDGE_SOURCES: outline` in both workload manifests in the same
commit, and add `outline.notes.svc.cluster.local:80` to the arguments of
`wait-for-network` in `cronjob.yaml` (it waits for the network policy of a
new pod before the sync starts). Once applied, verify the schedule is
suspended and there is no active or pending sync Job or leftover sync Pod.
Keep other manual runs blocked operationally; `Forbid` is not a lock on
hand-created Jobs. Start one:

```bash
kubectl -n knowledge create job --from=cronjob/knowledge-sync knowledge-sync-first
```

Require `Complete` within two hours and inspect only content-free run
counters. Stop on errors, unexpected content in logs, or a nonzero exit. Do
not enable the API before a successful run.

A failed wait looks like this: the Pod's init container `wait-for-network`
gave up 60 seconds after it started and exited 1, the sync container never
started and the Job failed. The init container's one line gives the
position of the target that was not reached, counted from 1 in its arguments:

```bash
kubectl -n knowledge logs job/knowledge-sync-first -c wait-for-network
```

### One-time Step 4 exception (2026-12-20)

**Before you start** asks for a first source principal that can read only
synthetic documents. The owner ran the first manual sync with the dedicated
Outline reader as it was, with access to every approved collection, after
being told that the run reads those documents and sends their passages to
the embedding provider. One synthetic page had been read through the same
key, Service and network policies beforehand. The Job completed, and its
log held only content-free counters. The standard requirement is unchanged
for every later source.

The owner authorized this sync, then starting the API (Step 5), and on
2026-12-21, once the Step 5 checks had passed, scheduling the sync (Step 6),
each with the Step 3 smoke still not passed in full: the approved embedding
and rerank calls succeeded, and the exclusions remain unverified.
The owner authorized the lab-mcp tools (Step 7) the same day, after the
first scheduled run had succeeded, with the exclusions still unverified.
The tools have no per-caller source rules: every holder of the lab-mcp
token can search what is indexed.

## Step 5: Start the API

Set `replicas: 1` in `deployment.yaml`. After Flux applies it, require the
rollout to be ready, then forward the port to loopback:

```bash
kubectl -n knowledge port-forward deploy/knowledge 8080:8080
```

Require `200` from `/healthz`, and an auth rejection from `/v1/status`
without a bearer. With the bearer, require `200` and only the approved
source, nonzero document and passage counts, and the expected sync time:

```bash
(
  set +x
  set -euo pipefail
  key=$(sops decrypt --extract '["data"]["KNOWLEDGE_TOKEN"]' clusters/lab/knowledge/secret.sops.yaml 2>/dev/null | base64 -d)
  [[ "$key" =~ ^[a-f0-9]{64}$ ]]
  printf 'Authorization: Bearer %s\n' "$key" | curl -q --noproxy '*' -fsS --max-time 5 -H @- http://127.0.0.1:8080/v1/status
)
```

Close the forward when done.

## Step 6: Schedule the sync

Before changing `suspend` to `false`, check that every manual Job has
finished and that no sync Pod is still active or terminating. After Flux
applies the change, `kubectl -n knowledge get cronjob knowledge-sync` should
show `SUSPEND` as `False`. Require a successful scheduled run at the next
slot (06:40, 10:40, 14:40, 18:40 or 22:40) before proceeding.

## Step 7: Turn on the lab-mcp tools

Only after the lab-mcp release with the knowledge tools and the API egress
rule is installed. Stage the same bearer in lab-mcp's encrypted Secret
without showing it. A legacy client dry-run manifest may omit `type`;
Kubernetes defaults that to `Opaque`. An explicitly set type must be `Opaque`.

```bash
stage_secret clusters/lab/lab-mcp/secret.sops.yaml copy_mcp_bearer
```

In the same commit, bump `lab-mcp/secret` in lab-mcp's `deployment.yaml` and
set the explicit env value (no port, path or trailing slash):

```yaml
- name: KNOWLEDGE_URL
  value: http://knowledge.knowledge.svc.cluster.local
```

Verify the new lab-mcp pod is ready, then restart the Hermes gateway so the
agent discovers the tools. `knowledge_status` should list only the approved
source; test `knowledge_search` with synthetic content and relative links.

## Step 8: Add the next source

One approved read-only principal at a time. Use the released `SOURCES.md`
for API scopes and the applicable token variable (`PAPERLESS_API_TOKEN`,
`KARAKEEP_API_KEY`, `VIKUNJA_API_TOKEN`). Vikunja needs `tasks/read_all`,
`tasks/read_one` and `projects/read_one` to check project visibility and
archive state, plus only the approved project shares. Do not grant writes.

Confirm no old manual sync is active or pending, and do not launch a manual
Job with the schedule on. Add the key as in Step 4 and append the source to
both `KNOWLEDGE_SOURCES` values in one commit, together with its target in
`wait-for-network` (`host:port` from the adapter's origin in
`images/knowledge/knowledge/sources.py`). Wait for Flux, then the next
successful scheduled Job made from the new template. If an older scheduled
Job was already running, its completion is not evidence for the new source.
Verify the new counts and sync time via Step 5 before adding another source.

### One-time Step 8 exception: Karakeep only (2026-12-22)

The owner approved preparing Karakeep without a synthetic-only trial, using
an attested `bookmarks:read` key on the owning account rather than a separate
reader account. Use a dedicated `KARAKEEP_API_KEY`: **Limited scopes** →
**Bookmarks** → **Read**, every other scope **None**. This covers all current
and future bookmarks owned by that account, without a list filter. Indexing
sends passages from titles, notes and saved text bookmarks to OpenRouter;
see the released `SOURCES.md`. Once indexed, those passages are searchable
by every holder of the lab-mcp token. Step 3 exclusions remain unverified.
The standard gates still apply to later sources.

Do not launch a manual sync. After Flux reconciles the source and wait-target
changes, require the next successful scheduled Job created from the new
template, then verify Karakeep's nonzero document and passage counts and
sync time via Step 5. Configuration or an old-template Job does not prove
indexing.

## Rollback

### Emergency stop

If provider trust is in doubt, **revoke the dedicated key at OpenRouter at
once**, without waiting for GitOps. If revocation cannot be confirmed,
arrange an immediate owner-controlled network cutoff before investigating.
This stops future provider calls, not requests already accepted. Do not
start any manual sync. Save the exact approved source set and prior service
stage for later recovery (not keys or source content).

In one GitOps commit: clear lab-mcp's `KNOWLEDGE_URL` if present, set the API
replicas to zero and the sync schedule to `suspend: true`, and set both
`KNOWLEDGE_SOURCES: ""` and `KNOWLEDGE_ZDR_VERIFIED: "false"` in **both**
workload manifests. Keep both stores running and backed up if already on.
Do not wait for GitOps to cut a suspect key. If urgent, the owner can suspend
and scale the workloads temporarily before the reconcile, but these live
changes are not durable. Verify Flux applied all stop settings.

Suspending a CronJob does not stop previously created Jobs. Delete **all**
sync Jobs, manual and scheduled, with foreground cascading:

```bash
kubectl -n knowledge delete jobs -l app.kubernetes.io/name=knowledge-sync --cascade=foreground --timeout=3m
```

Then check that no sync Job or Pod is left, including pending or terminating
Pods, and no API Pod is left. Also check for any manual Job created outside
the labeled template, and drain it too. If a schedule raced the stop, repeat
after confirming the new template and suspension are live. Do not report
stopped until these checks are clean. Restart the Hermes gateway after the
lab-mcp rollout if discovery was enabled.

```bash
kubectl -n knowledge get jobs,pods
```

### Planned pause or retirement

For a planned staged pause, clear discovery first, suspend the schedule and
drain sync Jobs as above, scale the API down, clear sources, then withdraw
approval. Never launch a manual Job during rollback. If both stores remain
up, keep backup enabled. To stop both stores, first complete **Quiesce the
knowledge backup** below, then set both replicas to zero. Scaling alone
retains both PVCs; it does not authorize deletion.

For retirement, use the same quiescence and obtain the separate destructive
approval below. Leave both stores at zero. Remove the runtime Secret only
when retiring it, not when rebuilding with the same credentials. Revoke
unneeded provider and source keys; remove the unused MCP bearer through the
lab-mcp process. Existing restic snapshots remain subject to backup retention;
retirement of the claims does not erase those copies.

## Restore

Rebuild both derived stores together from the sources; never pair a restored
Postgres with an unrelated Qdrant. Bring the source services back first if
needed. A tested point-in-time restore of the Postgres backup is a separate
procedure, not a substitute for this rebuild. Use the emergency stop and
record the exact previously approved sources and prior service stage. Then:

### Quiesce the knowledge backup

1. While the claims and stores still exist, record the last verified
   nonempty backup for the exact Postgres path using Step 2 (ID, time and
   counts). Verify it is still in the repository. Record each PVC's name/UID,
   bound PV name/UID, storage class, reclaim policy, and that no backup exists
   for the derived Qdrant claim. For a missing or unproven backup, stop;
   escalate any decision to proceed with probable loss explicitly to the owner.
2. Remove only `knowledge/data-postgres-0` and its README row in a GitOps
   change. **Keep the encrypted `restic-repo` Secret.** Before proceeding,
   confirm the applied driver CronJob's Pod template no longer names either
   knowledge claim, including via any extra target list. Do not suspend or
   change the global backup schedule or terminate a shared driver to drain
   Knowledge. Do not launch a manual or replayed run with the old target list.
3. Check all `backup` namespace driver Jobs **and Pods**, including manual
   runs, pending Pods and Jobs not counted under CronJob `ACTIVE`. Wait for
   every old-template run that could still name this target to finish/exit;
   ensure no such Job can retry or start later. A new-template backup of
   other namespaces can continue. Check again after the drain and before
   deletion. A wall-clock exclusion is not evidence.
4. In `knowledge`, verify there is no target backup Job, restic Pod, clone PVC
   or VolumeSnapshot left for either claim (driver names start `bk-` and have
   the claim name and target hash; inspect owners and snapshot source rather
   than guessing). Also verify there is no remaining bound snapshot content
   or other backup artifact that could hold either volume. If anything is
   left or unclear, stop and resolve it under the backup runbook before
   continuing. Keep the Secret through the driver and artifact drain,
   maintenance and any rebuild. Protect this target exclusion until both new
   claims are bound and usable; do not affect another namespace's backup.

### Destructive decision and rebuild

1. After backup quiescence and sync/API shutdown, set both StatefulSet
   replicas to zero and confirm both Pods are gone, neither PVC is mounted,
   both storage identities still match the recorded ones, and no relevant
   backup resources reappeared. Have the owner explicitly approve deleting
   **these two PVCs** with the recorded backup evidence and consequences:
   the Ceph volumes can be destroyed, Qdrant has no backup, index/sync state
   will be lost, and reindexing incurs provider costs. Do not treat a restore
   or retirement request as this confirmation.
2. Only after that confirmation, delete the two named claims (never the
   namespace or a selector). Wait for deletion, check reclaim completion for
   the old PVs, and do not reuse them accidentally. For retirement, stop here.
   If the backup Secret is no longer needed, it can be removed in a separate
   change only after full drain is confirmed and maintenance is complete.

```bash
kubectl -n knowledge delete pvc data-postgres-0 storage-qdrant-0
```

3. Restore `replicas: 1` for both stores together, keeping source/approval
   gates off, the API down and the sync suspended. Once Flux applies it,
   verify new PVC/PV identities and Step 1's authenticated store checks.
4. Reuse the retained backup Secret and verify it as in Step 2a. If absent,
   stage it on `main` and confirm Flux applied it first. Then re-enroll
   **only** the Postgres target as in Step 2b. Require a fresh, nonempty,
   target-specific saved snapshot from the newly initialized claim before
   touching provider or source gates; an old snapshot with the same path
   does not count.
5. Reattest the provider using Step 3 (replace any revoked key). Restore exactly
   the previously approved source list to both workloads, after rechecking
   credentials and visibility, and run one manual sync with scheduling still
   suspended. Verify success. Restore the prior API, schedule and discovery
   stage in that order, with Steps 5–7's checks. Do not automatically expand
   the source set or turn on something that was off before the incident.

## Monitoring

- **Alerts:** `KnowledgeSyncStale` is quiet when suspended. If enabled with
  no recorded success it fires after 6 hours continuously pending. With a
  recorded success it becomes pending at 24 hours since that success, then
  fires 6 hours later (at least 30 hours since success). A missing success
  metric is treated as no recorded success. The existing `KubeJobFailed`,
  quota and container waiting rules cover their own conditions.
- **State:** `kubectl -n knowledge get pods,cronjob,jobs,pvc`. Report only
  content-free sync counters and timings in a troubleshooting session.
- **Spend:** check the dedicated key's budget. A spent key or failed policy
  probe is not permission to increase spend or loosen the guardrail.

## More sources

The four built-in sources are the only accepted names. A new kind requires a
released adapter, a narrowly scoped read-only principal, and the minimal
network-policy door before Step 8. An index with a different audience or new
kind of private material is a separate decision, not a source-list edit.

A source taken out of `KNOWLEDGE_SOURCES` for good has its target removed
from `wait-for-network` in the same commit. The emergency stop and the pause
steps leave the targets where they are; the test suite allows that.
