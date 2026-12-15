# Geometry

A worker for lab-mcp's geometry tools: mesh checks (measure, clearance,
collision, wall thickness, printability, comparison), parametric CAD with
STEP, STL and 3MF out, and Blender scenes and renders. lab-mcp sends it a
job - an operation, its parameters and the input files - and fetches the
report and the output files when the job is done. Units are millimetres.

The image, `ghcr.io/baakhoff/geometry:0.1.0`, is built from
[images/geometry](../../../images/geometry): a small HTTP supervisor
(`python -m geometry_worker`, port 8080) that runs one job at a time in a
short-lived child process. It holds no credentials and keeps nothing.

**It is off.** The Deployment has zero replicas and lab-mcp's
`GEOMETRY_WORKER_URL` is empty, so nothing runs, nothing is reserved and the
tools are not offered. The owner turns it on with two commits, worker
first, as [the runbook](../../../docs/runbooks/geometry-worker.md) says.
Why it is built this way: [ADR 0011](../../../docs/decisions/0011-geometry-runs-as-a-gated-worker-with-no-network.md).

## Who reaches it

- **lab-mcp**, at `http://geometry.geometry.svc.cluster.local` (port 80 to
  the pod's 8080), straight to the Service, and only once
  `GEOMETRY_WORKER_URL` is set to that address in
  `clusters/lab/lab-mcp/deployment.yaml`. That is the only way a job gets
  in. The worker has no login of its own, so the door is the access control:
  one rule in this namespace's `networkpolicy.yaml` admits lab-mcp's pods,
  and the matching egress rule is in `clusters/lab/lab-mcp/networkpolicy.yaml`.
  Both halves are needed.
- **Nobody else.** No Ingress, no Homepage entry, no other namespace. The
  owner reaches `/health` with `kubectl port-forward` (the runbook).

## What it can reach

Nothing: `egress: []`, not even DNS. A job's files and parameters arrive in
the request, and its results leave in the answer; the worker fetches no URL
and calls no service. Because egress is denied outright, this namespace has
no `networkpolicy-no-nas` ([docs/network.md](../../../docs/network.md),
"Pods and the LAN").

It has nothing to take either: no service account token, no Secret, no
config map, no volume but its scratch, a read-only root, no capabilities,
uid 10001, Pod Security `restricted`.

## What it keeps

Nothing that outlives the pod. Inputs, outputs and the engines' caches go to
`/tmp`, an `emptyDir` on the node's disk capped at 4 GiB and gone with the
pod; a finished job's result is held there until it expires, and is a 404
after that. lab-mcp keeps what it fetches in its own workspace, under that
pod's 48-hour rule. No backup entry, no PVC.

## Limits

- **One job at a time.** A second one is refused (409) until the first
  ends. The supervisor kills a job that runs past its time limit or is
  cancelled, with its whole process group.
- **4 cores and 6 GiB for the pod**, supervisor and job together. A job
  that goes past the memory limit is killed with the pod; nothing is lost.
- **Nothing reserved.** The pod asks for 50m and 128 MiB, what the idle
  supervisor needs, so it holds no room on a node while it waits. Before a
  job starts the supervisor checks that the node and the container have the
  memory its profile needs, and refuses it (503) if not.
- **Low priority, never preempting** (`priorityclass.yaml`, value -50):
  below every service and above the agent pods. Under memory pressure a
  running job is evicted before any service; the scheduler waits for room
  rather than moving another pod.
- **One replica at most, replaced rather than doubled** (`Recreate`): during
  a rollout the tools answer that the worker cannot be reached, for as long
  as the new pod takes to become ready.
- The request and file limits are the worker's protocol
  ([images/geometry](../../../images/geometry)).

## Its logs

The supervisor never logs a job's parameters or files
([images/geometry](../../../images/geometry)); what it does log, Loki keeps
like every other pod's.

```bash
kubectl -n geometry logs deploy/geometry --tail=50
```

## Turning it on and off

In [docs/runbooks/geometry-worker.md](../../../docs/runbooks/geometry-worker.md):
what must exist first, the two commits that turn it on and the order they
go in, the three that turn it off, an emergency stop, and the checks after
each step.
