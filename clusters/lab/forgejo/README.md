# Forgejo

[Forgejo](https://forgejo.org) is a git server of our own: a copy of every
GitHub repository, kept in step by pull mirrors, and a home for
repositories that live only here. A web view of the code, its history and
blame, issues, pull requests and releases, much like GitHub's.

At <https://git.lab.baakhoff.com>, and on Homepage under Ops → Development.

## How it is put together

| File | What |
|---|---|
| `namespace.yaml` | the namespace, at Pod Security `restricted` |
| `deployment.yaml` | the server - web, API and its own SSH server in one rootless container - and its settings |
| `pvc.yaml` | the repositories, the SQLite database and `app.ini`, on a 20 GiB Ceph volume |
| `service.yaml` | the web for ingress-nginx, and git's SSH on port 2222 on every node |
| `ingress.yaml` | `git.lab.baakhoff.com`, behind the admin gate, with the Homepage tile |
| `networkpolicy.yaml` | ingress-nginx in to the web, anyone in to SSH, the mirror job, lab-mcp and Airflow in to the API; out open but for the NAS |
| `secret.sops.yaml` | the Pocket ID client and Forgejo's secret key - **created by hand, step 2** |
| `mirror.yaml` | the nightly job that mirrors every GitHub repository not mirrored yet |
| `mirror.sops.yaml` | its two tokens, GitHub's and Forgejo's - **created by hand, step 5** |

## Login

Pocket ID, through Forgejo's own OpenID Connect support, behind the
oauth2-proxy gate as well. In practice it is one passkey. There is no
password form and no sign-up form: an account is made at its first sign-in,
the Pocket ID client admits only `lab-admins`, and members of `lab-admins`
are Forgejo admins, checked at every sign-in.

## Using git with it

Over SSH, on port 2222. Add your public key once under Settings → SSH /
GPG Keys, then:

```bash
git clone ssh://git@git.lab.baakhoff.com:2222/<owner>/<repo>.git
```

Every node answers on 2222, and `*.lab.baakhoff.com` points at all three,
so it works from the house and over the tailnet. Not over HTTPS from
outside the cluster: the gate stops git's requests, which carry no
browser cookie.

To keep pushing to GitHub and have a second copy here, add it as a second
remote: `git remote add lab ssh://git@git.lab.baakhoff.com:2222/<owner>/<repo>.git`.

## Setup, in this order

Steps 1 to 3 come before the merge. The backup Secret has to be on the
branch: the backup driver fails its whole nightly run on a target whose
namespace has no `restic-repo` Secret. The pod waits in
`CreateContainerConfigError` until step 2's Secret exists.

**1. Pocket ID**, at <https://id.lab.baakhoff.com>, Administration → OIDC
Clients → Add:

| Field | Value |
|---|---|
| Name | Forgejo |
| Callback URLs | `https://git.lab.baakhoff.com/user/oauth2/pocket-id/callback` |
| PKCE | off |
| Public Client | off |
| Allowed User Groups | `lab-admins` |

The `pocket-id` in the callback is the name step 4 gives the sign-in source.

**2. The Secret**, from the repo root, on this branch. Run the `read`
lines one at a time. The secret key is generated and never shown.

```bash
read -rsp 'client id: ' CID; echo
read -rsp 'client secret: ' CSEC; echo

kubectl create secret generic forgejo \
  --namespace forgejo \
  --from-literal=OIDC_CLIENT_ID="$CID" \
  --from-literal=OIDC_CLIENT_SECRET="$CSEC" \
  --from-literal=FORGEJO__security__SECRET_KEY="$(openssl rand -hex 32)" \
  --dry-run=client -o yaml > clusters/lab/forgejo/secret.sops.yaml

unset CID CSEC
sops --encrypt --in-place clusters/lab/forgejo/secret.sops.yaml
```

On the Mac's zsh, the `read` lines are `read -rs 'CID?client id: '; echo`
and `read -rs 'CSEC?client secret: '; echo`.

Create it once. `SECRET_KEY` encrypts what Forgejo keeps secret in its
database, the mirrors' GitHub token and two-factor keys among them: a new
value makes those unreadable. To change only the client, edit in place
with `sops clusters/lab/forgejo/secret.sops.yaml`.

**3. The backup's Secret**, copied from an existing one without the values
touching the screen:

```bash
sops -d clusters/lab/backup/restic-repo-vaultwarden.sops.yaml \
  | sed -E 's/^( +)namespace: vaultwarden$/\1namespace: forgejo/' \
  > clusters/lab/backup/restic-repo-forgejo.sops.yaml
grep -E '^ +namespace:' clusters/lab/backup/restic-repo-forgejo.sops.yaml
sops --encrypt --in-place clusters/lab/backup/restic-repo-forgejo.sops.yaml
```

The `grep` must print `namespace: forgejo` before you encrypt. Commit and
push both files; the pre-commit hook checks that they are encrypted.

**4. After the merge**, wait for the pod, then add Pocket ID as the sign-in
source. Forgejo keeps sign-in sources in its database, not in `app.ini`, so
this is a command, run once; the client's ID and secret come from the pod's
own environment and never reach the screen:

```bash
kubectl -n forgejo rollout status deploy/forgejo --timeout=10m

kubectl -n forgejo exec deploy/forgejo -- sh -c 'forgejo admin auth add-oauth \
  --name pocket-id --provider openidConnect \
  --key "$OIDC_CLIENT_ID" --secret "$OIDC_CLIENT_SECRET" \
  --auto-discover-url https://id.lab.baakhoff.com/.well-known/openid-configuration \
  --scopes openid --scopes email --scopes profile --scopes groups \
  --group-claim-name groups --admin-group lab-admins \
  --required-claim-name groups --required-claim-value lab-admins \
  --skip-local-2fa'
```

Then open <https://git.lab.baakhoff.com> and sign in with Pocket ID: the
account it makes is an admin, named after your Pocket ID username.

**5. The tokens** for the three things that use Forgejo's API, each its
own, so each can be revoked alone. In Forgejo, Settings → Applications →
Generate new token:

| Name | Permissions | Goes to |
|---|---|---|
| `mirror` | repository: read and write; user: read | the mirror job |
| `lab-mcp` | repository: read; issue: read and write; user: read | lab-mcp |
| `airflow` | repository: read; user: read | the warehouse's ingest |

And on GitHub, a fine-grained token (Settings → Developer settings →
Fine-grained tokens): name `forgejo-mirror`, **All repositories**,
Repository permissions → Contents: read-only. Forgejo keeps it with each
mirror and pulls with it.

Then, from the repo root on the branch, one token at a time, none of them
reaching the screen. The mirror job's Secret:

```bash
read -rsp 'github token: ' GH; echo
read -rsp 'forgejo mirror token: ' FJ; echo
kubectl create secret generic forgejo-mirror --namespace forgejo \
  --from-literal=GH_TOKEN="$GH" --from-literal=FORGEJO_TOKEN="$FJ" \
  --dry-run=client -o yaml > clusters/lab/forgejo/mirror.sops.yaml
unset GH FJ
sops --encrypt --in-place clusters/lab/forgejo/mirror.sops.yaml
```

lab-mcp's and Airflow's, each into its existing Secret, whose values are
base64:

```bash
read -rsp 'forgejo lab-mcp token: ' T; echo
sops set clusters/lab/lab-mcp/secret.sops.yaml '["data"]["FORGEJO_TOKEN"]' "\"$(printf %s "$T" | base64 | tr -d '\n')\""
read -rsp 'forgejo airflow token: ' T; echo
sops set clusters/lab/airflow/sources.sops.yaml '["data"]["FORGEJO_TOKEN"]' "\"$(printf %s "$T" | base64 | tr -d '\n')\""
unset T
```

On the Mac's zsh, each `read -rsp 'X: ' V` is `read -rs 'V?X: '`.

**6. After that merge**, the mirrors need not wait for the night:

```bash
kubectl -n forgejo create job --from=cronjob/forgejo-mirror mirror-now
kubectl -n forgejo logs -f job/mirror-now
```

Airflow reads its Secret when the scheduler starts, so restart it once
for the new token: `kubectl -n airflow delete pod -l component=scheduler`.
lab-mcp restarts by itself with the change.

## The GitHub mirrors

Every repository the GitHub account owns, private ones and forks included,
is a pull mirror here with the same name and visibility. Forgejo pulls each
one every 8 hours; a repository's page has "Synchronize now". The nightly
job (`mirror.yaml`, 02:30) only adds what is new on GitHub. It never
deletes: a repository renamed or deleted on GitHub keeps its mirror here,
and the job's log names it.

A mirror is the code, every branch and tag. Not GitHub's issues, pull
requests or Actions.

**When the GitHub token expires**, the pulls start failing (the
repository's page says so). Make a new one, put it in `mirror.sops.yaml`,
and give it to each mirror under Settings → Repository → Mirror settings,
Authorization. Or delete the mirrors that GitHub still has and run the job:
it makes them again with the new token.

## What goes to the warehouse

`ingest_forgejo` (Airflow, daily at 05:15) snapshots every repository and
every commit on each one's default branch into `raw.forgejo`; dbt makes
`ods.forgejo_repos` and `ods.forgejo_commits` of them. Commit authors by
name and login, never by email address. Forgejo's own log lines reach
`raw.logs` like every pod's.

## In lab-mcp

As `git`: the repositories, branches, commits, files and diffs, read only,
and issues, read and write - for repositories that live here; a mirror's
issues stay on GitHub. With the `lab-mcp` token above, which cannot push or
delete. After a lab-mcp release that adds tools, restart the Hermes gateway
on the MacBook: it caches the tool list.

## Things to know

- **Locked out?** If Pocket ID is down there is no other way in: the
  password form is off. `FORGEJO__service__ENABLE_INTERNAL_SIGNIN: "true"`
  in `deployment.yaml` brings it back for an account that has a password
  (`forgejo admin user change-password` in the pod sets one).
- **Settings** are the `FORGEJO__section__KEY` variables in
  `deployment.yaml`, written into `app.ini` at every start; a setting
  changed by hand in `app.ini` is kept only if nothing here sets it.
- **Imports and mirrors** only from GitHub (`ALLOWED_DOMAINS`): add a
  domain there before mirroring from anywhere else.
- **CI** (Forgejo Actions) is off: it needs a runner, and there is none.
- **Upgrades:** Renovate opens a PR for each release; Forgejo migrates its
  database when the new version starts. The nightly backup is the undo.
- **Restart:** `kubectl -n forgejo delete pod -l app.kubernetes.io/name=forgejo`

## Backup

`forgejo/forgejo-data` is in the nightly backup (`clusters/lab/backup/`).
A restore needs `SECRET_KEY` from `secret.sops.yaml` too.
