# Geometry worker: turning it on and off

The worker in [clusters/lab/geometry](../../clusters/lab/geometry/README.md)
ships switched off on both sides: its Deployment has `replicas: 0`, and
lab-mcp's Deployment gives it an empty worker address, which keeps the
geometry tools off. Each switch is a line in git, so turning it on or off is
a commit to `main` that Flux applies; nothing here is changed with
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
   kubectl get priorityclass geometry
   ```

   The Deployment shows `0/0`, the Service `80/TCP`, the PriorityClass
   `-50`.
3. **lab-mcp runs 0.3.0 with the tools off:**

   ```bash
   kubectl -n lab-mcp get deploy lab-mcp -o jsonpath='{.spec.template.spec.containers[0].image}{"\n"}'
   ```

4. **A node has room.** Nothing is reserved for jobs, but a Blender render
   wants up to 5 GiB while it runs; the supervisor refuses a job (503) when
   the node lacks it.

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
kubectl -n geometry get pod -o wide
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
3. `replicas: 0` in `clusters/lab/geometry/deployment.yaml`. The pod is
   deleted; a job still running ends as lost. Nothing else is lost: the
   worker keeps nothing.

To turn it off for good, a fourth commit removes `clusters/lab/geometry/`,
the geometry egress rule in `clusters/lab/lab-mcp/networkpolicy.yaml` and
the two lines in lab-mcp's Deployment; Flux prunes the namespace and the
PriorityClass.

**Rolling back a bad worker image** is a commit that puts the previous tag
back in the geometry Deployment. With `0.1.0`, the first, there is no
previous one: turn it off as above.

## Emergency stop

A worker that misbehaves is stopped at once with:

```bash
kubectl -n geometry scale deploy/geometry --replicas=0
```

Flux puts `replicas` back to what git says within ten minutes, so follow it
straight away with commits 2 and 3 of "Turning it off". Until then the tools
answer that the worker cannot be reached.

## Verification checklist

Switched off (after the first merge, and after turning it off):

- [ ] `kubectl -n geometry get deploy geometry` shows `0/0`.
- [ ] `kubectl get priorityclass geometry` shows `-50`.
- [ ] lab-mcp's pod has an empty `GEOMETRY_WORKER_URL`:
      `kubectl -n lab-mcp get deploy lab-mcp -o jsonpath='{.spec.template.spec.containers[0].env}'`.
- [ ] The agent's tool list has no geometry tools after a gateway restart.

Switched on:

- [ ] `kubectl -n geometry rollout status deploy/geometry --timeout=10m` succeeds.
- [ ] The pod's priority reads `geometry -50`, and its restart count is 0.
- [ ] `curl -fsS http://127.0.0.1:8080/health` answers through the
      port-forward.
- [ ] The three minimal examples succeed through the tools, and their
      output files open.
- [ ] A second job sent while one runs is refused as busy, not queued.
- [ ] `kubectl -n geometry logs deploy/geometry --tail=50` shows no job
      parameters and no file contents.
- [ ] After the jobs, `kubectl -n geometry get pod` still shows 0 restarts.
