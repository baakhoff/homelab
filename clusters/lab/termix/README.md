# Termix

[Termix](https://github.com/Termix-SSH/Termix) puts every server in one
browser page: an SSH terminal with tabs and split panes, each host's CPU,
memory, disk, network and uptime, a file manager over SFTP, the host's
Docker containers, and SSH tunnels. From any browser, the phone's included.

At <https://servers.lab.baakhoff.com>, and on Homepage under Platform.

## How it is put together

| File | What |
|---|---|
| `namespace.yaml` | the namespace, at Pod Security `baseline` |
| `deployment.yaml` | the app - nginx, the backend and its plugins in one container - and its settings |
| `pvc.yaml` | SQLite and the plugins, on a 2 GiB Ceph volume |
| `networkpolicy.yaml` | ingress-nginx in; out open but for the NAS, which gets SSH only |
| `service.yaml`, `ingress.yaml` | `servers.lab.baakhoff.com`, behind the admin gate, with the Homepage tile; the plugins' three paths past it, where Termix checks its own login |
| `kubectl.yaml` | the cluster account the Kubernetes plugin uses: reads all but Secrets, opens pod shells, deletes pods, cordons and drains nodes |
| `secret.sops.yaml` | the Pocket ID client and Termix's four keys - **created by hand, step 2** |

The SSH connections start from the pod, not from the browser: the browser
talks to Termix over a WebSocket, and Termix talks SSH to the host. So a
host must be reachable from the cluster, and it sees the connection
coming from the node the pod runs on.

The standard image, not `-full`: the terminal, the file manager, stats,
Docker, tunnels and single sign-on. `-full` adds some fifty plugins
(Proxmox, Kubernetes, an AI chat, ...) that can be added later from the
Plugins tab.

## Login

Pocket ID, through Termix's single sign-on plugin, set from
`deployment.yaml` rather than in the app, and behind the oauth2-proxy gate
as well. In practice it is one passkey. There is no password form and no
sign-up: an account is made at its first sign-in, the Pocket ID client
admits only `lab-admins`, and members of `lab-admins` are Termix admins,
checked at every sign-in.

**This is the most valuable thing in the lab to break into**: it holds a
key to every server. Hence both locks, and the keys inside it are
encrypted with `ENCRYPTION_KEY` from the Secret.

## What it reaches

Anything the pod can reach, on any port: the nodes, the exitnode, and
servers on the internet. The one exception is the NAS, which every other
open namespace is cut off from (`docs/network.md`, "Pods and the LAN"):
Termix gets port 22 there and nothing else.

Not the tailnet: a host reached only through Tailscale, like the
workstation away from home, is out of reach.

## Setup, in this order

Steps 1 to 3 come before the merge. The backup Secret has to be on the
branch: the backup driver fails its whole nightly run on a target whose
namespace has no `restic-repo` Secret. The pod waits in
`CreateContainerConfigError` until step 2's Secret exists.

**1. Pocket ID**, at <https://id.lab.baakhoff.com>, Administration → OIDC
Clients → Add:

| Field | Value |
|---|---|
| Name | Termix |
| Callback URLs | `https://servers.lab.baakhoff.com/plugin-api/sso/callback` |
| PKCE | on |
| Public Client | off |
| Allowed User Groups | `lab-admins` |

**2. The Secret**, from the repo root, on this branch. Run the `read`
lines one at a time: pasted together, the rest of the paste becomes the
input. The four keys are generated and never shown.

```bash
read -rsp 'client id: ' CID; echo
read -rsp 'client secret: ' CSEC; echo

kubectl create secret generic termix \
  --namespace termix \
  --from-literal=OIDC_CLIENT_ID="$CID" \
  --from-literal=OIDC_CLIENT_SECRET="$CSEC" \
  --from-literal=JWT_SECRET="$(openssl rand -hex 48)" \
  --from-literal=DATABASE_KEY="$(openssl rand -hex 32)" \
  --from-literal=ENCRYPTION_KEY="$(openssl rand -hex 32)" \
  --from-literal=INTERNAL_AUTH_TOKEN="$(openssl rand -hex 32)" \
  --dry-run=client -o yaml > clusters/lab/termix/secret.sops.yaml

unset CID CSEC
sops --encrypt --in-place clusters/lab/termix/secret.sops.yaml
```

On the Mac's zsh, the `read` lines are `read -rs 'CID?client id: '; echo`
and `read -rs 'CSEC?client secret: '; echo`.

Create it once. `DATABASE_KEY` opens the database and `ENCRYPTION_KEY`
every saved password and SSH key: new values lock Termix out of both. To
change only the client, edit in place with
`sops clusters/lab/termix/secret.sops.yaml`.

**3. The backup's Secret**, copied from an existing one without the values
touching the screen:

```bash
sops -d clusters/lab/backup/restic-repo-vaultwarden.sops.yaml \
  | sed -E 's/^( +)namespace: vaultwarden$/\1namespace: termix/' \
  > clusters/lab/backup/restic-repo-termix.sops.yaml
grep -E '^ +namespace:' clusters/lab/backup/restic-repo-termix.sops.yaml
sops --encrypt --in-place clusters/lab/backup/restic-repo-termix.sops.yaml
```

The `grep` must print `namespace: termix` before you encrypt. Commit and
push both files; the pre-commit hook checks that they are encrypted.

**4. After the merge**, wait for the pod:

```bash
kubectl -n termix rollout status deploy/termix --timeout=10m
```

A Termix with no users yet refuses every new account while registration
is off - the first one included. So for the first sign-in, turn it on by
hand; Flux sets it back at its next pass, since it differs from the repo:

```bash
kubectl -n termix set env deploy/termix ALLOW_REGISTRATION=true ALLOW_PASSWORD_LOGIN=true
```

Then open <https://servers.lab.baakhoff.com>: it goes straight to Pocket
ID and back, and the account it makes is an admin. Then look in the Plugins
tab: the standard image includes a telemetry plugin; turn it off.

**5. The servers.** In Termix, Credentials → New: username `btermix`,
no password, and an Ed25519 key. If Generate does nothing, make one on a
computer (`ssh-keygen -t ed25519 -f key -N "" -C termix`), paste the
private half into the form and delete both files after.

Every server has a user of its own for Termix, **`btermix`**: what came
through Termix shows as that user in the host's login log, and removing
its key takes Termix's access away without touching anyone else's. It
signs in with the key only and is in the sudo group, with a password of
its own that sudo asks for. That password is in Vaultwarden, so a stolen
Termix database gets a shell, not root.

On the Pi and the Ubuntu nodes, with the public key in place of `KEY`,
then a password for sudo:

```bash
sudo useradd -m -s /bin/bash -c Termix btermix
sudo install -d -m 700 -o btermix -g btermix /home/btermix/.ssh
echo 'KEY' | sudo install -m 600 -o btermix -g btermix /dev/stdin /home/btermix/.ssh/authorized_keys
sudo usermod -aG sudo btermix
sudo passwd btermix
```

On the NAS, in TrueNAS, Credentials → Users → Add: `btermix`, SMB and
TrueNAS access off, SSH access on with the public key, SSH password login
off, sudo commands **all** (not the passwordless kind). TrueNAS keeps an SSH
key in the user's home, so the home is `/mnt/tank/home/btermix`, on the
dataset `tank/home` ([NAS runbook](../../../docs/runbooks/nas-bring-up.md#6-truenas-settings)).
Made while editing a user rather than adding one, the folder has to exist
first: `sudo install -d -m 700 -o btermix -g btermix /mnt/tank/home/btermix`.

| Host in Termix | Address |
|---|---|
| exitnode | `192.168.68.65` |
| node02, node03, node04 | `192.168.68.102` - `.104` |
| nas | `192.168.68.105` |

All as `btermix`, port 22. Stats need nothing installed on the host:
Termix reads them over the same SSH connection.

**Remote desktop**, for a Mac or a Windows PC on the home network: Termix
speaks VNC and RDP itself, no guacd. On the Mac, System Settings → General
→ Sharing → Screen Sharing, and in Termix the host's Apple Remote Desktop
with the macOS login. On Windows (Pro), Settings → System → Remote
Desktop, and in Termix the host's RDP with the Windows login. Both have
their addresses from DHCP: a reservation on the router keeps them fixed.

## Kubernetes

The Kubernetes plugin (installed from the Plugins tab) runs `kubectl` over
SSH on a host; here node02, as `btermix`, with the kubeconfig of the
cluster account in `kubectl.yaml`. It sees pods, logs, events, YAML, nodes,
metrics and the custom resources, and can open a shell in a pod, delete a
pod and cordon or drain a node. It cannot read a Secret's value - so the
Helm section stays empty, Helm keeping its releases in Secrets - and cannot
change a workload: that is git's job.

The kubeconfig, made on the Mac from the account's token and written to
node02 without the token touching the screen. In zsh, from anywhere:

```bash
T=$(kubectl -n termix get secret termix-kubectl -o jsonpath='{.data.token}' | base64 -d)
CA=$(kubectl -n termix get secret termix-kubectl -o jsonpath='{.data.ca\.crt}')
printf 'apiVersion: v1\nkind: Config\nclusters:\n- name: lab\n  cluster:\n    server: https://127.0.0.1:6443\n    certificate-authority-data: %s\nusers:\n- name: termix\n  user:\n    token: %s\ncontexts:\n- name: lab\n  context:\n    cluster: lab\n    user: termix\ncurrent-context: lab\n' "$CA" "$T" \
  | ssh node02.lab 'umask 077 && cat > /tmp/btermix-kubeconfig'
unset T CA
ssh -t node02.lab 'sudo install -d -m 700 -o btermix -g btermix /home/btermix/.kube && sudo install -m 600 -o btermix -g btermix /tmp/btermix-kubeconfig /home/btermix/.kube/config && rm /tmp/btermix-kubeconfig'
```

Then in Termix, host node02 → Kubernetes: enabled, flavor **kubectl**,
kubeconfig path `/home/btermix/.kube/config`, Run with sudo off. Turn on
**Read only** if the edit buttons should not even try.

To revoke it, delete the Secret `termix-kubectl`: the token stops working
at once, Flux makes a new one, and the kubeconfig is made again as above.

## What goes to the warehouse

Termix's own log lines, like every pod's, reach `raw.logs` and `ods.logs`
through the collectors: sign-ins and errors. Its audit log, which session
went to which host, stays in its database for now; it has an API with
keys, but no pipeline reads it yet.

## Not in lab-mcp, on purpose

lab-mcp gives the local agent no shell anywhere, and Termix would be one
on every server. How a host is doing is already there: `metrics` reads
Prometheus, which watches every one of these machines.

## Memory

On 26.11.3 the container's memory grows until it reaches the 3 GiB limit
in `deployment.yaml` and is OOM-killed, taking every open session with it.
[Upstream #1981](https://github.com/Termix-SSH/Termix/issues/1981) reports
the same growth in 26.11.3; what holds the memory here is not known.
26.12.0 frees finished plugin streams and requests whose browser went
away. 26.12.1, in a container nearly out of memory, stops plugins nobody
uses before starting another. Its other change, stopping only a plugin's
process at the limit instead of the whole server, may not help here: on
cgroup v2 Kubernetes can kill all of a container's processes together,
and what these nodes do has not been checked. #1981 was reopened for
26.12.1, so this is a mitigation to watch, not a proven fix. The limit
stays 3 GiB.

26.12.0's notes say that with every capability dropped, stopping the
container skipped the final save; upstream's compose file adds `KILL` for
it. The container's first process is a root launcher that runs core and
each plugin as users of their own, and signalling another user's process
needs `KILL`. 26.12.1 falls back to sending the signal as that process's
own user; with `KILL` it sends it directly. It reaches only this
container's processes (no host PID namespace) and Pod Security `baseline`
allows it. Nothing else changes: no `NET_ADMIN`, no host access.

### Moving from 26.11.3

**Before the merge.**

- `Recreate` stops the old pod before the new one starts: every terminal,
  transfer and tunnel drops, and the page is down until the new pod is
  ready. Pick a quiet moment.
- The pod being stopped is 26.11.3 without `KILL`: its stop will likely
  skip the final save and end in a kill when the grace period runs out
  (none is set, so Kubernetes' default). 26.11.3 writes some changes only
  at a periodic save, every five minutes. As a precaution, make no changes
  in Termix for five minutes before the merge; it lowers the risk and
  guarantees nothing.
- From the snapshot list (`clusters/lab/backup/README.md`,
  "Verification"), note the ID of the newest `/data/termix/termix-data`
  snapshot. It is the rollback point: what changes after it is lost on a
  rollback.

**After the merge.** The claim `termix-data` stays and the new pod mounts
it; at its first start 26.12.1 changes the database's schema (its SQLite
migrations 0080 and 0081).

```bash
kubectl -n termix rollout status deploy/termix --timeout=10m
```

It prints `successfully rolled out`. Then:

```bash
kubectl -n termix get pod -l app.kubernetes.io/name=termix -o jsonpath='{range .items[*]}{.metadata.name} {.spec.containers[0].image} ready={.status.containerStatuses[0].ready} restarts={.status.containerStatuses[0].restartCount} last={.status.containerStatuses[0].lastState.terminated.reason}{"\n"}{end}'
```

One pod, image exactly `ghcr.io/termix-ssh/termix:26.12.1`, `ready=true`,
`restarts=0`, `last=` empty. `ready` only says the port answers, and nginx
starts before the backend, so the browser is the test: sign in through
Pocket ID, open a terminal and the file manager on one host and look at its
stats. In the Plugins tab the plugins run and the telemetry plugin is still
off; the Kubernetes plugin, if installed, lists pods. 26.12.0 tightened
what plugins may read and run: a plugin asking for a permission after the
move is that change.

**Over the next day or more**, in Grafana's Explore on Prometheus,
`container_memory_working_set_bytes{namespace="termix", container="termix"}`:
a line that keeps climbing towards 3 GiB means the growth goes on; one that
falls back as plugins go idle suggests the mitigation works. The `get pod`
command should still print `restarts=0`; `last=OOMKilled` means the
container hit its limit again. Neither says what holds the memory.

**Rolling back** needs a restore, not only a revert: 26.11.3 does not know
26.12.1's schema. Keep `termix-data` untouched and in `pvc.yaml`: Flux
prunes, and `ceph-block` deletes the data of a removed claim.

1. Add a fresh claim beside it in `pvc.yaml` (say `termix-data-restored`,
   `ceph-block`, 2Gi), nothing else, and merge that.
2. Restore the noted ID into it as in the backup README's "Restoring",
   step 2, but with
   `restore <ID>:/data/termix/termix-data --target /restore`, never
   `latest` (by then 26.12.1's data). The files then sit at the claim's
   root, where Termix reads them, not under `data/termix/termix-data/`:
   `db.sqlite.encrypted` must be at the top. Count them as in its step 3
   with `d=/restore`, then delete the Job.
3. Keys: the copy opens only with the `DATABASE_KEY` and `ENCRYPTION_KEY`
   it was saved with, so `git log -- clusters/lab/termix/secret.sops.yaml`
   must show no change since the snapshot.
4. One change, so 26.11.3 never starts on the migrated claim: the image
   back to `26.11.3` without `KILL`, `claimName` on the fresh claim, and
   the fresh claim instead of `termix/termix-data` in `BACKUP_TARGETS`
   (`clusters/lab/backup/cronjob-backup.yaml`) and the backup README's
   table.
5. Then open a terminal on a host with a saved key or password (the keys
   work), and after the next nightly run check the snapshot list for the
   fresh claim's path.

Changes made after the snapshot are lost. A restore of this volume has not
been tested.

## Things to know

- **Locked out?** If Pocket ID is down there is no other way in: the
  password form is off. `ALLOW_PASSWORD_LOGIN: "true"` in
  `deployment.yaml` brings it back for an account that has a password.
- **Upgrades:** Renovate opens a PR for each release; Termix migrates its
  database when the new version starts. The nightly backup is the undo; a
  restore of this volume has not been tested (Memory, "Rolling back").
- **Restart:** `kubectl -n termix delete pod -l app.kubernetes.io/name=termix`

## Backup

`termix/termix-data` is in the nightly backup (`clusters/lab/backup/`). A
restore needs `DATABASE_KEY` and `ENCRYPTION_KEY` from `secret.sops.yaml`
too.
