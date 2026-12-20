# Music Assistant: activation

Files for the changes that follow the setup stage. They sit outside
`clusters/lab/`, so Flux applies none of them: each step below is its own
pull request that copies a step's files to the same path under `clusters/lab/`,
and each waits for the checks of the step before it. Why the stages exist:
`clusters/lab/music-assistant/README.md`, "Stages", and ADR 0013.

| Step | Files | What changes |
|---|---|---|
| 1 | `step-1-admission/` | adds a ValidatingAdmissionPolicy that enforces baseline in this namespace, with one exception: the host network for the server's own pod |
| 2 | `step-2-pod-security/` | the namespace's Pod Security enforce label becomes `privileged`; baseline stays as warn and audit, and the policy enforces |
| 3 | `step-3-host-network/` | the server moves to the host network and opens its web server to the LAN; Service and Ingress come back; delete the file named in `step-3-host-network/REMOVE` |
| backup | `backup/backup-target.patch` | `git apply` it: the volume joins `BACKUP_TARGETS`. Independent of steps 1-3 |

Commands run on the workstation from the repository root, one at a time. The
test pods in `verify/pods/` are only ever sent with `--dry-run=server`: the API
server runs admission and stores nothing.

## After each merge

```
flux get kustomizations
```

Expect `flux-system` with `READY` `True` and the merge commit in its revision
before running a step's checks. `False` with a message: the step did not
apply; send the message back before going on.

## Before any step: the setup stage is done

The setup stage's checks in `clusters/lab/music-assistant/README.md` have
passed, and the admin account exists (made through the port-forward).

## Step 1: the admission policy

Copy `step-1-admission/clusters/lab/music-assistant/admission-policy.yaml` to
`clusters/lab/music-assistant/`, pull request, merge. Then:

```
kubectl get validatingadmissionpolicy music-assistant-pod-security -o jsonpath='{.status.typeChecking}{"\n"}'
```

Expect `{}` or an empty line: no `expressionWarnings`. A warning names an
expression that does not type-check. The policy fails closed, so a bad
expression refuses every new pod in this namespace: revert the step-1 pull
request and send the warning back.

```
kubectl get validatingadmissionpolicybinding music-assistant-pod-security
```

Expect one line with the binding's name.

```
for f in activation/music-assistant/verify/pods/allow-restic-*.yaml; do kubectl -n music-assistant create --dry-run=server -f "$f"; done
```

Expect `pod/allow-restic-root created (server dry run)` and the same for
`allow-restic-uid-1000`: the backup's restic Job pods, root and non-root, are
still admitted.

```
for f in activation/music-assistant/verify/pods/deny-*.yaml; do kubectl -n music-assistant create --dry-run=server -f "$f"; done
```

Expect five refusals. At this step Pod Security baseline still enforces, so
some of them name `PodSecurity` rather than the policy; both are refusals.

```
kubectl -n music-assistant delete pod -l app.kubernetes.io/name=music-assistant
kubectl -n music-assistant get pods -l app.kubernetes.io/name=music-assistant -w
```

Expect the new pod to reach `1/1 Running` (Ctrl-C to stop watching): the
policy admits the setup-stage server pod. If it stays absent,
`kubectl -n music-assistant get events --field-selector reason=FailedCreate`
shows the refusal; revert step 1.

## Step 2: Pod Security moves to the policy

Only after step 1's checks. Copy
`step-2-pod-security/clusters/lab/music-assistant/namespace.yaml` over the one
in `clusters/lab/music-assistant/`, pull request, merge. Then:

```
kubectl get ns music-assistant --show-labels
```

Expect `enforce=privileged`, `warn=baseline`, `audit=baseline`.

```
kubectl -n kube-system get serviceaccount replicaset-controller
```

Expect it to exist: the controller manager then creates pods as
`system:serviceaccount:kube-system:replicaset-controller`, the identity the
policy's exception names. If it does not exist, use
`--as=system:kube-controller-manager` in the next command instead, and say
which one worked.

```
kubectl -n music-assistant create --dry-run=server --as=system:serviceaccount:kube-system:replicaset-controller -f activation/music-assistant/verify/pods/allow-server-as-replicaset-controller.yaml
```

Expect a baseline warning naming `hostNetwork=true`, then
`pod/allow-server-as-replicaset-controller created (server dry run)`: the
exception works for the server's pod as its controller makes it.

```
kubectl -n music-assistant create --dry-run=server -f activation/music-assistant/verify/pods/allow-server-as-replicaset-controller.yaml
```

Expect a refusal with `music-assistant: hostNetwork is for the server pod
only`: the same pod sent by anyone else is refused.

```
kubectl -n music-assistant create --dry-run=server --as=system:serviceaccount:kube-system:replicaset-controller -f activation/music-assistant/verify/pods/deny-server-not-hardened.yaml
kubectl -n music-assistant create --dry-run=server --as=system:serviceaccount:kube-system:job-controller -f activation/music-assistant/verify/pods/deny-host-network-job-pod.yaml
```

Expect `the host-network server must run non-root...` for the first and
`hostNetwork is for the server pod only` for the second: a Job's pod - the
only kind the backup driver can have made here - never gets the host network.

```
for f in activation/music-assistant/verify/pods/deny-*.yaml activation/music-assistant/verify/pods/allow-restic-*.yaml; do kubectl -n music-assistant create --dry-run=server -f "$f"; done
```

Expect every `deny-` file refused with a message starting `music-assistant:`
(now the policy alone refuses), and both `allow-restic-` files created (server
dry run).

Rollback: revert the step-2 pull request; the label returns to baseline.

## Step 3: the host network

Only after step 2's checks. Copy the three files in
`step-3-host-network/clusters/lab/music-assistant/` to
`clusters/lab/music-assistant/` (the Deployment replaces the setup stage's),
delete `clusters/lab/music-assistant/networkpolicy-setup-no-ingress.yaml`,
pull request, merge. The new pod's init container opens the web server only if
an enabled admin account exists; otherwise it fails and the pod does not
start.

```
kubectl -n music-assistant get pods -o wide
```

Expect the server pod `1/1 Running` with the node's address as its IP.

```
kubectl -n music-assistant logs deploy/music-assistant -c bind-all
```

Expect `guard: an admin exists; web server opened to all interfaces`.

```
curl -s -o /dev/null -w '%{http_code}\n' https://music.lab.baakhoff.com/info
```

Expect `200`. Then sign in at https://music.lab.baakhoff.com with the admin
account, and continue with "Setup order" in the service README (players,
YouTube Music, Home Assistant).

On the node that runs the pod:

```
sudo ss -ltnp | grep -E ':(8095|8097|8927) '
```

Expect three listeners on all addresses (`0.0.0.0`, `*` or `[::]`).

Rollback: revert the step-3 pull request. The setup-stage pod pins the server
to loopback again on its next start.

## Backup enrolment

Independent of steps 1-3, once these show the prerequisites live. Key and
file names only; no values are printed.

```
flux get kustomizations
```

Expect `READY` `True` at the latest `main`: the RoleBinding, the Secret and
the volume are applied.

```
kubectl -n music-assistant get secret restic-repo -o go-template='{{range $k, $v := .data}}{{$k}}{{"\n"}}{{end}}'
```

Expect the same key names as `kubectl -n vaultwarden get secret restic-repo`
shows with the same template.

```
kubectl auth can-i create jobs -n music-assistant --as=system:serviceaccount:backup:backup-driver
kubectl auth can-i create pods -n music-assistant --as=system:serviceaccount:backup:backup-driver
```

Expect `yes`, then `no`.

```
for f in activation/music-assistant/verify/pods/allow-restic-*.yaml; do kubectl -n music-assistant create --dry-run=server -f "$f"; done
```

Expect both `created (server dry run)`: admission, whichever stage the
namespace is at, lets the restic Job's pod in, as root and as uid 1000.

```
kubectl -n music-assistant get pvc music-assistant-data
kubectl -n music-assistant exec deploy/music-assistant -c music-assistant -- ls /data
```

Expect `Bound`, then a listing with `settings.json` and `auth.db` among the
names: the admin account and settings are on the mounted volume, so the first
backup has files to write.

Then, on a branch from `origin/main`:
`git apply activation/music-assistant/backup/backup-target.patch`, pull
request, merge. After the next nightly run, the listing in
`clusters/lab/backup/README.md`, "Verification", must show a snapshot under
`/data/music-assistant/music-assistant-data` (not the `EMPTY:` log line), and a
restore of it into a fresh claim ("Restoring", steps 1-3) must count files
back. A completed Job alone proves neither.

The restic Job runs as root here, as for most targets. Uid 1000 works too:
adding `music-assistant` to `RESTIC_NONROOT_NAMESPACES` gives the driver's
non-root pod (`RESTIC_NONROOT_UID` 1000, the uid that owns the volume's
files); baseline and the policy admit both forms (`verify/pods/allow-restic-*`).
