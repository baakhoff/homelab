# Geometry worker: turning it on and off

The [geometry worker](../../clusters/lab/geometry/README.md) and lab-mcp
have separate switches. To start from the off state, check for `replicas: 0`,
an empty worker address and package saving set to `"false"`. Each switch
is a line in git. Flux applies each commit to `main`; nothing here is changed with
`kubectl edit`. The owner runs every `kubectl` command below.

The order matters. The worker comes up before lab-mcp is told where it is,
and lab-mcp forgets the address before the worker goes away, so the tools
never point at a pod that is not there.

## Before turning it on

1. **The images exist.** `ghcr.io/baakhoff/geometry:0.1.0`, published by
   the geometry image's workflow after its tests passed, and
   `ghcr.io/baakhoff/lab-mcp:0.3.0`, the first lab-mcp with the geometry
   tools. Check each package's visibility once: GitHub → Packages →
   `geometry`. The cluster pulls without a secret, so it must be **Public**;
   if it shows Private, Package settings → Danger zone → Change visibility →
   Public.
2. **The switched-off objects are in place**, from the merge that added
   them:

   ```bash
   kubectl -n geometry get deploy,svc,networkpolicy
   ```

   ```bash
   kubectl get priorityclass geometry
   ```

   The Deployment shows `0/0`, the Service `80/TCP`, the PriorityClass
   `-50`.
3. **lab-mcp uses the pinned image with the geometry tools off:**

   ```bash
   kubectl -n lab-mcp get deploy lab-mcp -o jsonpath='{.spec.template.spec.containers[0].image}{"\n"}'
   ```

   The image tag should match [`images/lab-mcp/VERSION`](../../images/lab-mcp/VERSION).

4. **A node has room.** Nothing is reserved for jobs, but a render job
   (`blender_render`, `blender_multiview`, `blender_turntable`) wants up to
   5 GiB while it runs. Before each job the worker checks that the node's
   `MemAvailable` and the container's headroom under its 6 GiB limit both
   leave the job's profile memory plus 256 MiB, and refuses it otherwise
   (503 `insufficient_memory`, or `memory_unknown` when it cannot read
   them: it fails closed).

   ```bash
   kubectl top nodes
   ```

## Turning it on

**Commit 1, the worker.** In `clusters/lab/geometry/deployment.yaml`:

```yaml
  replicas: 1
```

After Flux applies it:

```bash
kubectl -n geometry rollout status deploy/geometry --timeout=10m
```

```bash
kubectl -n geometry get pod -o wide
```

```bash
kubectl -n geometry get pod -o jsonpath='{.items[0].spec.priorityClassName} {.items[0].spec.priority}{"\n"}'
```

The pod is `1/1 Running` and the priority line reads `geometry -50`. The
first pull of a large image can take minutes; `ErrImagePull` means the tag
is not published or the package is private (step 1 above). Then its health,
in one terminal:

```bash
kubectl -n geometry port-forward deploy/geometry 8080:8080
```

and in another:

```bash
curl -fsS http://127.0.0.1:8080/health
```

**Commit 2, the tools.** Only once the worker is ready. In
`clusters/lab/lab-mcp/deployment.yaml`:

```yaml
- name: GEOMETRY_WORKER_URL
  value: http://geometry.geometry.svc.cluster.local
```

After Flux applies it, lab-mcp restarts with the address:

```bash
kubectl -n lab-mcp rollout status deploy/lab-mcp
```

Restart the Hermes gateway on the machine the agent runs on, which reads
the tool list only when it starts. Then run each engine's minimal example
from the tools' documentation (`images/lab-mcp/README.md`) once, with
synthetic inputs: a CAD box exported as STEP, STL and 3MF, a mesh
inspection of that box, and a Blender box rendered at 128 px with one
sample.

**Commit 3, saving packages to Manyfold, only if wanted.** It needs both
opt-ins: this value and `MANYFOLD_SAVE_ENABLED=true` in lab-mcp's Secret
(`models_save`'s switch); with either off, or any value but `true`,
`models_package_save` is refused. Check the Manyfold key's scopes first, as for
`models_save` ([clusters/lab/manyfold/README.md](../../clusters/lab/manyfold/README.md#sculta-revisions)).
In `clusters/lab/lab-mcp/deployment.yaml`:

```yaml
- name: MANYFOLD_PACKAGE_SAVE_ENABLED
  value: "true"
```

## Turning it off

The same switches in reverse, one commit each, each applied before the
next:

1. `MANYFOLD_PACKAGE_SAVE_ENABLED` back to `value: "false"`, if it was on.
2. `GEOMETRY_WORKER_URL` back to `value: ""`. lab-mcp restarts and stops
   offering the tools; restart the Hermes gateway so the agent drops them.
3. `replicas: 0` in `clusters/lab/geometry/deployment.yaml`. The pod gets
   SIGTERM: the worker stops taking jobs, kills a running one, deletes its
   storage, results not yet fetched included, and exits 0. Nothing else is
   lost: the worker keeps nothing. Off means no pod at all, a terminating
   one included, so wait for that:

   ```bash
   kubectl -n geometry wait --for=delete pod -l app.kubernetes.io/name=geometry --timeout=2m
   ```

   It normally returns within seconds: in a normal deletion the grace
   period is 15 seconds. If it times out, a pod is held, most likely by a
   node that stopped answering; see "When a replacement is ambiguous".

Removing the worker for good is not one of these steps. The manifest tests
in `images/lab-mcp/manifest-tests` require its objects, so decommissioning
is a separate change that also updates those tests and the docs that name
the worker. The three steps above turn it off and leave its objects in
place.

**Rolling back a bad worker image** is a commit that puts the previous tag
back in the geometry Deployment. With `0.1.0`, the first, there is no
previous one: turn it off as above.

## Emergency stop

A worker that misbehaves is stopped at once, before any commit, with:

```bash
kubectl -n geometry scale deploy/geometry --replicas=0
```

Then wait until its pod is gone:

```bash
kubectl -n geometry wait --for=delete pod -l app.kubernetes.io/name=geometry --timeout=2m
```

The pod gets SIGTERM: the worker kills the running job at once, deletes its
storage and exits; on a node that answers, one that has not exited after
the 15-second grace period is killed by its kubelet. A node that stops
answering kills nothing until it returns ("When a replacement is
ambiguous").

This stop is not in git. Flux puts `replicas` back to what git says within
ten minutes, and a pod starts again; until `replicas: 0` is applied from
git, reconciliation can bring the worker back at any time, and the tools
reach it whenever it runs. So follow the stop straight away with steps 1, 2
and 3 of "Turning it off", in that order, one commit each, each applied
before the next: package saving back to `"false"` first, if it is on, then
the empty `GEOMETRY_WORKER_URL`, then `replicas: 0`.

## When a replacement is ambiguous

`Recreate` orders rollouts only. A pod that is deleted, drained by kured,
evicted under memory pressure or lost with its node gets a replacement that
does not wait for the old one to finish terminating, so for a while, with
no fixed end, there can be two (clusters/lab/geometry/README.md, "Stopping
and replacement"). Each runs at most one job; neither knows the other's.

Signs: more than one geometry pod, a pod in `Terminating` or `Unknown`, or a
tool reporting that the worker does not know a job it was following.

1. Look at the pods and their nodes:

   ```bash
   kubectl -n geometry get pods -o wide
   ```

   ```bash
   kubectl get nodes
   ```

2. **The old pod is `Terminating` on a `Ready` node.** A normal handover;
   it normally goes within the 15-second grace period, counted from when
   its kubelet acts. Nothing to do. If it stays for minutes on a node that
   is `Ready`, the kubelet is stuck on it:
   `kubectl -n geometry describe pod <old pod>` says why.
3. **The old pod is `Terminating` or `Unknown` on a `NotReady` node.** The
   node is lost, and the pod on a `Ready` node is the worker. The old one is
   not ready, so it gets no new jobs. If the node may come back, leave it:
   its kubelet kills the pod when it returns. Only once the node is known to
   be off, remove the record:

   ```bash
   kubectl -n geometry delete pod <old pod> --grace-period=0 --force
   ```

   That deletes the API object, not the process. On a node that is in
   fact still running, the old worker would run on until the node rejoins;
   it reaches nothing and keeps nothing, but holds that node's memory. So
   never force it while the node may be up.
4. **Still unsure, or exactly one is wanted now:** go through zero for a
   moment. This is a temporary scale-down for a clean replacement, not the
   full emergency stop: run only that section's two commands, the scale to
   zero and the wait, and none of its commits. Wait until no geometry pod
   is left, removing one held by a node only as in step 3. Then let Flux
   put back the one replica git says, at once or within ten minutes:

   ```bash
   flux reconcile kustomization flux-system --with-source
   ```

   That brings the worker back only while git says `replicas: 1`;
   reconciling a git state of `replicas: 0` leaves it off. If the worker is
   to stay off, follow the full emergency stop, its commits included,
   instead.

5. **The jobs.** Count every job that was running across the replacement as
   lost, whatever its last state said. A job has no effect outside its pod,
   so running it again is safe. Do not repeat an interrupted Manyfold save:
   use the returned `models_package_verify` call if available, or inspect
   Manyfold directly if the model ID is unknown. A missing result does not
   rule out a write. See [package verification](../../images/lab-mcp/packages.md#verifying).

## Verification checklist

Switched off (after the first merge, and after turning it off):

- [ ] `kubectl -n geometry get deploy geometry` shows `0/0`.
- [ ] `kubectl -n geometry get pods` finds no pod, not even a `Terminating` one.
- [ ] `kubectl get priorityclass geometry` shows `-50`.
- [ ] lab-mcp's pod has an empty `GEOMETRY_WORKER_URL`:
      `kubectl -n lab-mcp get deploy lab-mcp -o jsonpath='{.spec.template.spec.containers[0].env}'`.
- [ ] The agent's tool list has no geometry tools after a gateway restart.

Switched on:

- [ ] `kubectl -n geometry rollout status deploy/geometry --timeout=10m` succeeds.
- [ ] `kubectl -n geometry get pods -o wide` shows exactly one pod, on a
      `Ready` node, and none `Terminating`.
- [ ] The pod's priority reads `geometry -50`, and its restart count is 0.
- [ ] `curl -fsS http://127.0.0.1:8080/health` answers through the
      port-forward.
- [ ] The three minimal examples succeed through the tools, and their
      output files open.
- [ ] A second job sent while one runs is refused as busy, not queued.
- [ ] `kubectl -n geometry logs deploy/geometry --tail=50` shows one JSON
      object per line, each with `ts` and an `event` from the worker's log
      table, metadata only: no file name, no job parameters, no file
      contents and no exception message. The jobs above show as `request`
      lines and `job_started`/`job_finished` events, in no fixed order; the
      refused second job is a `request` with status 409 and no
      `job_started`. `listening` opens the pod's log and need not be among
      the last 50 lines.
- [ ] After the jobs, `kubectl -n geometry get pod` still shows 0 restarts.
