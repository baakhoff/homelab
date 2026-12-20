# Music Assistant: activation

Files for the changes that follow the setup stage. They sit outside
`clusters/lab/`, so Flux applies none of them: each step below is its own
pull request that copies one step's files to the same paths under
`clusters/lab/`, and each waits for the checks of the step before it. Why the
stages exist: `clusters/lab/music-assistant/README.md`, "Stages", and ADR 0013.

| Step | Files | What changes |
|---|---|---|
| 1 | `step-1-admission/` | adds a ValidatingAdmissionPolicy for this namespace: baseline's checks, plus the host network for the server's own pod only |
| 2 | `step-2-pod-security/` | the namespace's Pod Security enforce label becomes `privileged`; baseline stays as warn and audit, and the policy enforces |
| 3 | `step-3-host-network/` | the server moves to the host network and opens its web server to the LAN while an admin exists; Service and Ingress come back; the setup stage's ingress lock goes (`step-3-host-network/REMOVE`) |
| backup | `backup/backup-target.patch` | the volume joins `BACKUP_TARGETS`. Independent of steps 1-3 |
| helper | none (edits `clusters/lab/music-assistant/pot-provider.yaml` itself) | starts the PO token helper (`replicas: 1`) and replaces `pot-provider-no-ingress` with `pot-provider-from-server`; its own pull request after step 3 ("The PO token helper") |

Each step also copies its `STAGE` file, so `clusters/lab/music-assistant/STAGE`
always names the step the Flux root is at: `setup`, `admission`,
`pod-security` or `host-network`. The tests in `tests/music-assistant/` (CI,
workflow `music-assistant`) check that the files under
`clusters/lab/music-assistant/` are exactly the setup stage's plus the copies of
every step up to that one, byte for byte, and nothing of a later step: a step
copied in part, skipped, edited after the copy or mixed with another fails
them. The backup patch is checked the same way: the target is either not
listed (patch applies) or listed with its README row (patch reverses), never
half. Make each step's pull request from the repository root on a branch from
`origin/main`, with that step's command and nothing else.

Commands below run on the workstation from the repository root, one at a time.
The test pods in `verify/pods/` are only ever sent with `--dry-run=server`: the
API server runs admission and stores nothing.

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

```
cp -R activation/music-assistant/step-1-admission/clusters/. clusters/
```

Adds `admission-policy.yaml` and sets `STAGE` to `admission`. Pull request,
merge, then:

```
kubectl get validatingadmissionpolicy music-assistant-pod-security -o jsonpath='{.metadata.generation} {.status.observedGeneration} {.status.typeChecking}{"\n"}'
```

Expect the same number twice (the API server has checked this version of the
policy), then no `expressionWarnings`. An empty status proves nothing on its
own: if the second number is missing, wait a minute and ask again. A warning
names an expression that does not type-check; send it back.

```
for f in activation/music-assistant/verify/pods/deny-before-cutover-*.yaml; do kubectl -n music-assistant create --dry-run=server --as=system:serviceaccount:kube-system:replicaset-controller -f "$f"; done
```

This is the proof that the policy is live. Pod Security baseline, which still
enforces here, admits both pods; the policy must refuse both. Expect two
errors that each contain
`ValidatingAdmissionPolicy 'music-assistant-pod-security' with binding 'music-assistant-pod-security' denied request: music-assistant:`.
A pod created instead, or a refusal that says `violates PodSecurity` without
naming the policy, means the policy is not enforcing: do not go on to step 2.

```
for f in activation/music-assistant/verify/pods/allow-restic-*.yaml; do kubectl -n music-assistant create --dry-run=server -f "$f"; done
```

Expect `pod/allow-restic-root created (server dry run)` and the same for
`allow-restic-uid-1000`: the backup's restic Job pods, root and non-root, are
still admitted.

```
kubectl -n music-assistant delete pod -l app.kubernetes.io/name=music-assistant
kubectl -n music-assistant get pods -l app.kubernetes.io/name=music-assistant -w
```

Expect the new pod to reach `1/1 Running` (Ctrl-C to stop watching). The
policy admits a pod labelled as the server only from the ReplicaSet
controller's own identity, so this also shows the cluster creates pods as
`system:serviceaccount:kube-system:replicaset-controller`, the identity step
2's exception rests on. If the pod stays absent,
`kubectl -n music-assistant get events --field-selector reason=FailedCreate`
shows the refusal; revert step 1 and send the message back.

Rollback: revert the step-1 pull request. The policy is fail-closed: if it
cannot be evaluated it refuses every new pod in this namespace, and reverting
removes it.

## Step 2: Pod Security moves to the policy

Only after step 1's checks.

```
cp -R activation/music-assistant/step-2-pod-security/clusters/. clusters/
```

Replaces `namespace.yaml` and sets `STAGE` to `pod-security`. Pull request,
merge, then:

```
kubectl get ns music-assistant --show-labels
```

Expect `enforce=privileged`, `warn=baseline`, `audit=baseline`.

```
kubectl -n music-assistant create --dry-run=server --as=system:serviceaccount:kube-system:replicaset-controller -f activation/music-assistant/verify/pods/allow-server-as-replicaset-controller.yaml
```

Expect a baseline warning naming `hostNetwork=true`, then
`pod/allow-server-as-replicaset-controller created (server dry run)`: the
exception works for the server's pod as its controller makes it.

```
kubectl -n music-assistant create --dry-run=server -f activation/music-assistant/verify/pods/allow-server-as-replicaset-controller.yaml
```

Expect a refusal by `ValidatingAdmissionPolicy 'music-assistant-pod-security'`
with a message starting `music-assistant:`: the same pod sent by anyone else
is refused.

```
for f in activation/music-assistant/verify/pods/deny-server-*.yaml; do kubectl -n music-assistant create --dry-run=server --as=system:serviceaccount:kube-system:replicaset-controller -f "$f"; done
kubectl -n music-assistant create --dry-run=server --as=system:serviceaccount:kube-system:job-controller -f activation/music-assistant/verify/pods/deny-host-network-job-pod.yaml
```

Expect three refusals by the policy: a server pod that is not hardened, or
whose container overrides the pod's non-root setting, is refused even from
the ReplicaSet controller, and a Job's pod - the only kind the backup driver
can have made here - never gets the host network.

```
for f in activation/music-assistant/verify/pods/deny-*.yaml activation/music-assistant/verify/pods/allow-restic-*.yaml; do kubectl -n music-assistant create --dry-run=server -f "$f"; done
```

Expect every `deny-` file refused, each naming
`ValidatingAdmissionPolicy 'music-assistant-pod-security'` (Pod Security no
longer refuses anything here), and both `allow-restic-` files created (server
dry run).

Rollback: revert the step-2 pull request; the label returns to baseline.

## Step 3: the host network

Only after step 2's checks.

```
cp -R activation/music-assistant/step-3-host-network/clusters/. clusters/
git rm $(cat activation/music-assistant/step-3-host-network/REMOVE)
```

Replaces the Deployment, adds the Service and Ingress, removes the setup
stage's ingress lock and sets `STAGE` to `host-network`. Pull request, merge.
At every start of the server process - not once per pod - the guard starts it
on every interface only if an enabled admin account exists in `/data/auth.db`;
otherwise it exits and the container restarts closed.

```
kubectl -n music-assistant get pods -o wide
```

Expect the server pod `1/1 Running` with the node's address as its IP.

```
kubectl -n music-assistant logs deploy/music-assistant -c music-assistant | grep 'guard:'
```

Expect `guard: open: an enabled admin exists; web server on 0.0.0.0:8095`.

```
curl -s -o /dev/null -w '%{http_code}\n' https://music.lab.baakhoff.com/info
```

Expect `200`. Then sign in at https://music.lab.baakhoff.com with the admin
account, and continue with "Setup, in this order" in the service README
(players, YouTube Music, Home Assistant).

On the node that runs the pod:

```
sudo ss -ltnp | grep -E ':(8095|8097|8927) '
```

Expect three listeners on all addresses (`0.0.0.0`, `*` or `[::]`).

If the server restarts in a loop with `guard: no enabled admin account` in its
log, the account database was lost or the account disabled: revert the step-3
pull request, make the admin again through the port-forward, then repeat
step 3.

Rollback: revert the step-3 pull request. The setup-stage pod pins the server
to loopback again at its next start.

## The PO token helper

`pot-provider` (`clusters/lab/music-assistant/pot-provider.yaml`) stayed at
`replicas: 0` with `pot-provider-no-ingress` refusing all ingress through
every step above: none of them changes it. Its HTTP endpoint on port 4416 has
no authentication, and only the YouTube Music source calls it. Its own pull
request, after step 3 and its checks, starts it: `replicas: 1` and
`pot-provider-from-server` replacing `pot-provider-no-ingress`. That pull
request was written from three things worked out before it:

- **What address the server's requests come from.** From step 3 the server is
  on the host network, so it has no pod a NetworkPolicy can select; its
  requests reach the helper from an address of the node it runs on. Measured
  live with a throwaway listener pod in this namespace and a request sent
  from the server's container: a pod on the same node (`node04`) was reached
  from `10.42.2.1` (that node's cni0 gateway) and a pod on `node02` from
  `10.42.2.0` (its flannel.1) - a node's own pod-network block, `.1` or `.0`.
  The server can run on `node02` (10.42.0.0/24), `node03` (10.42.1.0/24) or
  `node04` (10.42.2.0/24), so the rule is six `/32`s, port 4416 only.
- **What else that rule admits.** Every host-network pod and node process on
  those nodes that reaches pod IPs with the node as its source: the kubelet's
  probes of the helper (they pass), the monitoring stack's node-exporter
  DaemonSet, node services. Pods hold other addresses in those blocks (from
  `.2` up) and are not admitted.
- **That the rule holds.** After the merge and Flux:

  ```
  kubectl -n music-assistant get pods,endpoints -l app.kubernetes.io/name=pot-provider
  ```

  Expect the `pot-provider-...` pod `1/1 Running` and the Service's endpoint
  at its pod address. The YouTube Music source gets its token (a track plays;
  no `Unable to fetch PO Token`). A throwaway pod outside this namespace and
  one inside it both time out on port 4416:

  ```
  kubectl -n music-assistant run pot-deny --image=busybox:1.37 --restart=Never --rm -it -- wget -T 3 -qO- http://pot-provider.music-assistant.svc.cluster.local:4416/ping || echo blocked
  ```

  ```
  kubectl -n default run pot-deny --image=busybox:1.37 --restart=Never --rm -it -- wget -T 3 -qO- http://pot-provider.music-assistant.svc.cluster.local:4416/ping || echo blocked
  ```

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

```
git apply activation/music-assistant/backup/backup-target.patch
```

Pull request, merge. After the next nightly run, the listing in
`clusters/lab/backup/README.md`, "Verification", must show a snapshot under
`/data/music-assistant/music-assistant-data` (not the `EMPTY:` log line), and a
restore of it into a fresh claim ("Restoring", steps 1-3) must count files
back. A completed Job alone proves neither. Rollback: `git apply -R` of the
same patch.

The restic Job runs as root here, as for most targets. Uid 1000 works too:
adding `music-assistant` to `RESTIC_NONROOT_NAMESPACES` gives the driver's
non-root pod (`RESTIC_NONROOT_UID` 1000, the uid that owns the volume's
files); baseline and the policy admit both forms (`verify/pods/allow-restic-*`).
