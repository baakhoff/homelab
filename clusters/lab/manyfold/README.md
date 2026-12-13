# Manyfold

[Manyfold](https://manyfold.app) keeps the 3D models - downloaded from
Printables, Thingiverse or MakerWorld, bought, or designed here - in one
library, sorted by creator, collection and tag. Each model is shown in a
3D viewer in the browser, with its pictures and instructions beside it,
and goes to the slicer in one click: Bambu Studio, Orca, PrusaSlicer or
Cura.

At <https://models.lab.baakhoff.com>, and on Homepage under Home.

## How it is put together

| File | What |
|---|---|
| `namespace.yaml` | the namespace, at Pod Security `baseline` |
| `deployment.yaml` | the app - web server and background workers in one container - with Redis beside it on loopback; its settings, in a ConfigMap |
| `postgres.yaml` | its own Postgres 18, on Ceph |
| `pvc.yaml` | the library: the NAS share `tank/models`, over NFS through csi-driver-nfs |
| `networkpolicy.yaml` | ingress-nginx, Airflow's scheduler and the brand agent to the app, the app to Postgres |
| `networkpolicy-no-nas.yaml` | no pod here reaches the NAS ([why](../../../docs/network.md#pods-and-the-lan)) |
| `service.yaml`, `ingress.yaml` | `models.lab.baakhoff.com`, with the Homepage tile |
| `secret.sops.yaml` | the app's keys, the database password and the Pocket ID client - **created by hand, step 3** |

The files are on the NAS, in a folder per model, as they were downloaded
or uploaded. Manyfold writes beside them: a `datapackage.json` per model
with its name, tags, creator and licence, and the previews and renders it
makes, under `.manyfold/`. So the folders still say what each model is
without the database.

The container starts as root, gives its temporary folders to the NAS's
`manyfold` user and runs the app as that user, with only the capabilities
that hand-over needs - upstream's [hardening
guide](https://manyfold.app/sysadmin/security.html), read-only root and
all.

## Login

Pocket ID, through Manyfold's own sign-in, and behind the oauth2-proxy gate
as well, like Karakeep. In practice it is one passkey. There are no
Manyfold passwords: the password form is off (`FORCE_OIDC`).

**Manyfold makes an account for anyone Pocket ID lets through**, whatever
its own sign-up settings say, so who may sign in is decided in Pocket ID
alone: the client's *Allowed User Groups*. The first account to sign in is
the admin.

## Slicers

"Open in Bambu Studio" (and the others) hands the slicer a link to the
file, which it downloads by itself, without the browser's login. Those
links are open past the gate (`ingress.yaml`): each carries a signature
Manyfold made for that one file, valid for an hour. Bambu Studio opens
3MF files this way only; for an STL, download it and open it.

## Setup, in this order

Steps 1 to 3 come before the merge. Step 3's backup Secret has to be on the
branch: the backup driver fails its whole nightly run on a target whose
namespace has no `restic-repo` Secret. The pod waits in
`CreateContainerConfigError` until step 3's first Secret exists.

**1. The NAS.** In TrueNAS:

- *Credentials → Groups*: add `manyfold`. *Credentials → Users*: add
  `manyfold`, primary group `manyfold`, password disabled, shell
  `nologin`, no SMB. Its UID and GID must be `PUID` and `PGID` in
  `deployment.yaml`, 3002 and 3003, the next free ones after `media`; if
  TrueNAS gave others, change both.
- *Datasets*, under `tank`: `models`, preset **Generic**, not encrypted
  (like `media`: models can be fetched again, and the CPU's AES is slow),
  record size 1M, atime off, quota 200 GiB - the size in `pvc.yaml`.
  Permissions: owner `manyfold:manyfold`, mode 770.
- *Shares → NFS*: path `/mnt/tank/models`; networks `192.168.68.102/32`,
  `192.168.68.103/32` and `192.168.68.104/32`; Mapall user and group
  `manyfold`.

Check over SSH: `sudo cat /etc/exports` shows the new share for the three
addresses, each with `all_squash,anonuid=3002,anongid=3003`.

**2. Pocket ID**, at `https://id.lab.baakhoff.com`: a group
`manyfold-users` with the people who use Manyfold in it, then
Administration → OIDC Clients → Add:

| Field | Value |
|---|---|
| Name | Manyfold |
| Callback URLs | `https://models.lab.baakhoff.com/users/auth/openid_connect/callback` |
| PKCE | off - Manyfold does not send it |
| Public Client | off |
| Allowed User Groups | `manyfold-users` |

**3. The Secrets, on the workstation** from the repo root, on this branch,
in bash. Run the `read` lines one at a time: pasted together, the rest of
the paste becomes the input. The other two values are generated and never
shown.

```bash
read -rsp 'client id: ' CID; echo
read -rsp 'client secret: ' CSEC; echo

kubectl create secret generic manyfold \
  --namespace manyfold \
  --from-literal=SECRET_KEY_BASE="$(openssl rand -hex 64)" \
  --from-literal=DATABASE_PASSWORD="$(openssl rand -hex 24)" \
  --from-literal=OIDC_CLIENT_ID="$CID" \
  --from-literal=OIDC_CLIENT_SECRET="$CSEC" \
  --dry-run=client -o yaml > clusters/lab/manyfold/secret.sops.yaml

unset CID CSEC
sops --encrypt --in-place clusters/lab/manyfold/secret.sops.yaml
```

Create it once. `DATABASE_PASSWORD` is set in Postgres when the database is
first created, and `SECRET_KEY_BASE` signs every session and file link: new
values lock Manyfold out of its database and sign everyone out. To change
only the client, edit in place with
`sops clusters/lab/manyfold/secret.sops.yaml`.

Then the backup's copy of the restic credentials:

```bash
sops -d clusters/lab/backup/restic-repo-vaultwarden.sops.yaml \
  | sed -E 's/^( +)namespace: vaultwarden$/\1namespace: manyfold/' \
  > clusters/lab/backup/restic-repo-manyfold.sops.yaml
grep -E '^ +namespace:' clusters/lab/backup/restic-repo-manyfold.sops.yaml
sops --encrypt --in-place clusters/lab/backup/restic-repo-manyfold.sops.yaml
```

The `grep` must print `namespace: manyfold` before you encrypt. Commit and
push both files; the pre-commit hook checks that they are encrypted.

**4. Right after the merge: sign in first**, so the admin account is yours.
Run the schema job now rather than at the hour, so `raw.manyfold` exists
before the first ingest, and wait for the app:

```bash
kubectl -n data create job --from=cronjob/clickhouse-schema schema-manyfold
kubectl -n manyfold rollout status deploy/manyfold --timeout=10m
```

Then make the library, before anyone signs in. Manyfold sends everyone
who is not its admin away while it has no library - its Pocket ID sign-in
included, so with no admin yet, nobody gets in. Upstream expects its own
local admin to make the first library, and `FORCE_OIDC` has none. So it is
made from the command line, as the NAS user, which also checks the share
is writable:

```bash
kubectl -n manyfold exec deploy/manyfold -c manyfold -- s6-setuidgid 3002:3003 bin/rails runner 'l = Library.create!(path: "/libraries/models", name: "Models"); puts l.id'
```

It prints the library's number. "Path must be writable" means the dataset
is not owned by `manyfold`, mode 770 (step 1). Then open
<https://models.lab.baakhoff.com> and sign in with Pocket ID. Usage
reporting, under Settings, is off as it starts and stays off.

**5. Feed the data warehouse.** In Manyfold, Settings → API keys → New
API key: name `warehouse`, redirect URI `urn:ietf:wg:oauth:2.0:oob` (there
is none: the DAG asks for its own token), confidential, scopes **read**
only. It reads what your account can see, and changes nothing. Its UID and
secret, one line at a time:

```bash
read -rsp 'manyfold client id: ' MID; echo
read -rsp 'manyfold client secret: ' MSEC; echo
sops set clusters/lab/airflow/sources.sops.yaml '["data"]["MANYFOLD_CLIENT_ID"]' "\"$(printf %s "$MID" | base64 | tr -d '\n')\""
sops set clusters/lab/airflow/sources.sops.yaml '["data"]["MANYFOLD_CLIENT_SECRET"]' "\"$(printf %s "$MSEC" | base64 | tr -d '\n')\""
unset MID MSEC
```

Commit and push. Once Flux has applied it, restart the scheduler, because a
pod reads its environment only when it starts. Delete the pod rather than
`rollout restart`, which Flux undoes:

```bash
kubectl -n airflow delete pod -l component=scheduler
```

Then, in the Airflow UI, switch `ingest_manyfold` on - Airflow pauses every
new DAG until someone does - and trigger it, and after it the `warehouse`
DAG. Until the keys exist, that DAG's runs fail and nothing else is
affected.

**6. The brand agent's key.** In Manyfold, Settings → API keys → New API
key: name `brand`, redirect URI `urn:ietf:wg:oauth:2.0:oob`, confidential,
scopes **read** only. It reads every model and file your account can see
and changes nothing. Brand asks for a token with it (`POST /oauth/token`,
`grant_type=client_credentials`, `scope=read`, valid two hours) and sends
`Accept: application/vnd.manyfold.v0+json`; the API's own description is
at `/api` on the site. Put the key's UID and secret in brand's
`~/.config/brand/secrets.env` as `MANYFOLD_CLIENT_ID` and
`MANYFOLD_CLIENT_SECRET`, with
`MANYFOLD_URL=http://manyfold.manyfold.svc.cluster.local`, then restart
brand so it reads them:
`kubectl -n agents delete pod -l app.kubernetes.io/name=brand`. Deleting
the key in Manyfold takes the access back.

## Sculta revisions

lab-mcp's `models_save` saves a design made with Sculta into this library;
`models_search` and `models_get` find it again and give back its exact
source. `models_verify` reads a revision's files, or one file, back and
compares their sha256 with the ones given, and changes nothing.
`models_preview` inspects or changes the selected cover of an existing model.
Saving and changing the cover are off until the owner switches them on.

**What a save writes.** One revision is three files in one model, under
names no other save uses: `<name>.<revision>.sculta.txt` (the source, byte
for byte), `<name>.<revision>.3mf` and `<name>.<revision>.png` (a
preview). The revision is the UTC time and eight random hex characters,
for example `wall-bracket.r20261211T225938Z-e2803f5f.3mf`. Without a model
id the save makes a new model; with one it adds the files to exactly that
model. It never deletes, renames or replaces a file, and never repeats a
write. The files go through Manyfold's own upload, like a web upload, so
they sit in the library and are backed up like every other model; nothing
writes to the NAS directly. A save counts only when every file, read back
from Manyfold, matches what was sent. Otherwise the answer says which files
are pending or differ, with their names, ids and sha256, and how to check.

**Inspect the cover first.** Omit `file` from `models_preview(model_id)` to
see what Manyfold has selected, even if writes are disabled. For a selected
PNG, use the returned `models_get` download when available and view the
image before deciding to change it. View a native render on the Manyfold
model page. An attached image is not necessarily the selected cover.

**What a cover change writes.** Supply the exact filename of a regular PNG
in lab-mcp's workspace, with no folders or links (up to 16 MiB and 4096 px a
side; a blank value is invalid). The write requires
`MANYFOLD_SAVE_ENABLED=true`. The tool checks the model and exact filenames;
it stops on an incomplete or ambiguous listing. A full check is limited to
50 file details per listing, including any proposed new attachment.

- With no cover or when switching from a mesh, JPEG or Sculta revision PNG,
  it checks up to 12 other PNGs for a unique byte match. The original file
  stays intact. Without a match or conflicting files, it uses
  `preview-<the first 16 hex digits of its sha256>.png`: at most one upload,
  one attach request, and one selection request. An exact matching attachment
  needs only selection; a name collision with different bytes is refused.
- With a selected standalone PNG, matching bytes need no write. Otherwise it
  sends one replacement request to the existing filename and keeps that name
  and file ID, even if the name contains the old digest prefix. It does not
  overwrite mesh files, native renders, Sculta revision files or other
  attachments. It creates no model, revision or geometry and does not retry
  write requests.

Success requires reading back the expected bytes and confirming that the PNG
is selected. If selection fails or cannot be confirmed, a newly attached PNG
may remain. After `PENDING` or `UNKNOWN`, use the reported `models_verify`
call for bytes and `models_preview(model_id)` for selection, both read-only.
Do not retry the write based on that answer. The preflight recheck is not an
atomic guard against another editor; avoid simultaneous writes to the model.

`models_get` groups revisions before paging by newest first, separately
from the ordinary file list. It does not guess whether a group is complete
if the file details could not be confirmed. Each download gets its own
opaque workspace link, even if two library files have the same basename.

**How it signs in.** With the same `lab-mcp` key (`MANYFOLD_CLIENT_ID`,
`MANYFOLD_CLIENT_SECRET`), as two kinds of token:

| Token | Scope asked for | Used for | Kept |
|---|---|---|---|
| read | `read` | `api_call`, `models_search`, `models_get`, `models_verify`, cover inspection, preflight and read-back | until a minute before it runs out (two hours) |
| save | `write upload` | a save's uploads and create or attach; a cover's upload, attach and selection, selection only, or in-place replacement | for one save or cover write only |

Neither ever asks for `delete`, and a token granted more than was asked for
is not used. Every request goes to `http://manyfold.manyfold.svc.cluster.local`,
never to an address in Manyfold's answers, and redirects are not followed.
`api_call` on `models` is GET only, whatever the key allows.

`MANYFOLD_SCOPE`, which older setups needed for a key with more than
`read`, now can only narrow reads to `public`: `write`, `upload` and
`delete` in it are ignored. It can be taken out of the Secret; left in, it
does no harm.

**Switching it on, in this order:**

1. **The key's scopes.** In Manyfold, Settings → API keys, edit the
   `lab-mcp` key: scopes **read**, **write** and **upload**, with
   **delete** left off. The UID and secret stay the same. The key acts as
   the account that made it, which needs the contributor role or above
   (uploads are refused otherwise) and edit rights on any model receiving
   a revision or cover change. With no `lab-mcp` key yet, make one as in
   [lab-mcp's setup](../lab-mcp/README.md#setup), with these scopes.
2. **The switch**, in a pull request of its own, in one commit: the
   Secret, and the `lab-mcp/secret` annotation in
   `clusters/lab/lab-mcp/deployment.yaml` raised by one, so that when Flux
   applies it the pod restarts and reads the Secret
   ([lab-mcp's README](../lab-mcp/README.md#adding-or-changing-a-key)).
   On the workstation, from the repo root:

   ```bash
   sops set clusters/lab/lab-mcp/secret.sops.yaml '["data"]["MANYFOLD_SAVE_ENABLED"]' "\"$(printf %s true | base64 | tr -d '\n')\""
   ```

3. **Check**, by asking the agent:
   - `models_search()` lists the library. "Manyfold refused the sign-in
     for scope 'read' … invalid_scope" means the key may not use `read`:
     go back to step 1.
   - `models_save` of a small Sculta design, with a name like
     `lab-mcp check`: the answer starts "Saved revision", lists three
     files as `verified` with their sha256, and links the new model.
     "switched off on this server" means the switch is not read yet
     (step 2: is the annotation raised, and has Flux applied it?). Delete
     the check model in the web app if it is not wanted; lab-mcp cannot
     delete.
   - `api_call("models", "POST", "/models")` answers "models is read
     only: GET requests only".

**Switching it off.** Either stops new saves and cover writes. Inspection
still works and nothing saved goes away:

- In Manyfold, edit the `lab-mcp` key and take away **write** and
  **upload**. It works at once and needs no deploy; a save then stops at
  sign-in, before writing anything. A token issued before stays valid until
  it runs out, at most two hours, but lab-mcp drops its save token after
  each save or cover write.
- Set the switch to anything but `true`, in a pull request of its own that
  raises the `lab-mcp/secret` annotation too, as in step 2:

  ```bash
  sops set clusters/lab/lab-mcp/secret.sops.yaml '["data"]["MANYFOLD_SAVE_ENABLED"]' "\"$(printf %s false | base64 | tr -d '\n')\""
  ```

**What was checked, and what was not.** Checked against Manyfold
v0.154.1's source and request specs (`manyfold3d/manyfold`, tag v0.154.1):
the token request and its scopes (`read`, `write`, `delete`, `upload`;
client credentials; two-hour tokens), the tus upload at `/upload`
(tus-server 2.3.0), making a model and adding files with
`application/vnd.manyfold.v0+json` bodies, files being added by background
jobs, the JSON-LD answers, display names against file names, the raw file
route, and paging. lab-mcp's tests run all of it against a stand-in server
on the test machine, with made-up data; on pull requests, CI also runs a
save and its read-back against that stand-in with the real Sculta worker
making the 3MF and the preview (`images/lab-mcp/README.md`, "Testing").
Not checked against the lab's own server: signing in with these scopes;
how long its background jobs take (verification has one two-minute deadline,
including authentication and optional model details; files not verified by
then are reported as pending); its page size; whether it
gives a new model's address as a path or a full URL (both are handled);
the exact labels in its settings. A save that fails after uploading leaves
the uploads in no model and not in the library; whether Manyfold ever
clears them from its upload cache was not checked. Cover inspection, attach,
selection and replacement, and `models_verify` were tested against a
stand-in only. No cover write or rendered result was checked on the lab's
Manyfold server.

## What goes to the warehouse

Airflow's `ingest_manyfold` DAG copies what the `warehouse` application's
account can see into ClickHouse's `raw.manyfold`, daily at 04:10
(`pipelines/dags/ingest.py`). Every model and every file is a request of
its own, so once a day rather than every six hours.

| Table | One row per |
|---|---|
| `ods.manyfold_models` | model: name, caption, description, licence, creator, collections, tags, how many files, links |
| `ods.manyfold_model_files` | file of a model: name, type, size, whether it is presupported |
| `ods.manyfold_creators` | creator, with their links |
| `ods.manyfold_collections` | collection, with its creator and the collection it sits in |

The files themselves stay on the NAS.

**Who can read it:** anyone who can read `ods`, which includes the brand
agent's `brand` user.

## Things to know

- **Adding models**: upload in the web app (up to 1 GiB a file, zips
  unpacked), or copy folders onto the NAS share and run a scan from the
  library's menu. A folder per model; Manyfold finds the rest. The share
  is `smb://nas.lab/models`
  ([the NAS runbook](../../../docs/runbooks/nas-bring-up.md#the-smb-shares)).
- **When the NAS is away, Manyfold waits.** The share is mounted `hard`:
  anything touching the library blocks until the NAS answers again. A pod
  started meanwhile waits in ContainerCreating.
- **Upload reliability.** Keep one replica and one default worker thread.
  On 0.154.1 the same worker takes file promotion (`critical`) and metadata
  parsing (`scan`). If they overlap, the database can point back at the
  temporary upload after the file has moved into the library
  ([upstream issue](https://github.com/manyfold3d/manyfold/issues/6869)).
  Serializing these jobs trades background throughput for correctness.
  The performance worker remains separate. Recheck both queue assignments
  when upgrading, before increasing concurrency or adding a worker.
- **Changing worker settings.** Wait for Flux to apply the ConfigMap, pause
  uploads, and check for active, queued, scheduled and retry jobs before
  replacing the app pod as described in `deployment.yaml`. Redis and the
  temporary upload and ZIP directories do not survive pod replacement.
  Do not restart to repair a missing upload. Confirm the new worker has
  concurrency 1. On the next upload, verify the source, mesh and preview
  by checksum after processing finishes, then download and inspect the ZIP.
  An initial redirect queues a ZIP if none exists; it is not a successful
  download. If a file still returns 500, check its library copy before
  repairing any stale cache reference. Do not re-upload automatically.
  To roll back, restore the previous default concurrency in Git and repeat
  the same drain and replacement steps.
- **Upgrades only go forward.** Manyfold migrates its database at every
  start. Renovate opens a PR for each release - often, every week or two;
  read the release notes before merging. The nightly backup is the undo.

## Backup

- **The database** is in the cluster's nightly backup
  (`clusters/lab/backup/`): `manyfold/data-manyfold-postgres-0`. It holds
  the tags, creators, collections and accounts.
- **The library** is on the NAS, outside what the cluster backs up: the
  NAS snapshots it with ZFS, hourly and daily. Each model's
  `datapackage.json` carries its details too, so a library scanned into a
  fresh database gets them back.
