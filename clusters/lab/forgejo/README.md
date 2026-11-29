# Forgejo

[Forgejo](https://forgejo.org) is a git server of our own: a copy of every
GitHub repository, kept in step by pull mirrors, and a home for
repositories that live only here. A web view of the code, its history and
blame, issues, pull requests and releases, much like GitHub's.

At <https://git.lab.baakhoff.com>, and on Homepage under Platform.

## How it is put together

| File | What |
|---|---|
| `namespace.yaml` | the namespace, at Pod Security `restricted` |
| `deployment.yaml` | the server - web, API and its own SSH server in one rootless container - and its settings |
| `pvc.yaml` | the repositories, the SQLite database and `app.ini`, on a 20 GiB Ceph volume |
| `service.yaml` | the web for ingress-nginx, and git's SSH on port 2222 on every node |
| `ingress.yaml` | `git.lab.baakhoff.com`, behind the admin gate, with the Homepage tile |
| `networkpolicy.yaml` | ingress-nginx in to the web, anyone in to SSH; out open but for the NAS |
| `secret.sops.yaml` | the Pocket ID client and Forgejo's secret key - **created by hand, step 2** |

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

**5. The GitHub mirrors** come with the next change, which also gives
lab-mcp and the warehouse their tokens.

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
