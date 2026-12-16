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

- **One job at a time, per pod.** A second one sent to the same pod is
  refused (409) until the first ends. The supervisor kills a job that runs
  past its time limit or is cancelled, with its whole process group. This
  is each supervisor's promise about its own pod, not the Service's: while
  a replaced pod is still terminating, two pods can each run one job
  ("Stopping and replacement" below).
- **4 cores and 6 GiB per pod**, supervisor and job together: ceilings, not
  reservations for jobs. A job that goes past the memory limit is killed
  inside the container, which the kubelet restarts if the supervisor went
  with it; the job is lost, nothing else is.
- **Nothing reserved for jobs.** The pod requests 50m and 128 MiB, set low
  rather than measured, and the scheduler counts them on its node for as
  long as the pod exists, job or no job. A job uses room above them only
  while it runs. Before a job starts the supervisor checks that the node
  and the container have the memory its profile needs, and refuses it
  (503) if not.
- **Low priority, never preempting** (`priorityclass.yaml`, value -50):
  below every service and above the agent pods. `Never` means the
  scheduler does not evict other pods to place this one; it waits for room
  instead. Priority does not set the node-pressure eviction order on its
  own: the kubelet ranks first the pods using more memory than they
  request, then by priority, then by how far over they are. So neither the
  worker nor the agent pods is guaranteed to be evicted first, and a
  running job's memory use can bring its node under pressure for other
  pods.
- **One replica, never set higher.** `Recreate` keeps a rollout from
  doubling the worker, and nothing more (below). During a rollout the tools
  answer that the worker cannot be reached, for as long as the new pod
  takes to become ready.
- The request and file limits are the worker's protocol
  ([images/geometry](../../../images/geometry)).

## Stopping and replacement

**Stopping.** The supervisor is PID 1 in its container and gets SIGTERM;
it should end the running job's process group and exit. In a normal
deletion - a delete, a scale-down, a drain - the kubelet waits up to the
pod's 15-second grace period, kept short on purpose because the job is
lost on shutdown either way, then kills the container, and every process
in it with PID 1, the job's included. Those 15 seconds are not a wall
clock bound on every stop: they count from when the kubelet acts, an
eviction at a hard memory threshold gives no grace, one at a soft
threshold the grace the kubelet's settings give, and a node that stops
answering kills nothing until it returns. Nothing in the pod was kept.

**What `Recreate` does not fence.** It orders rollouts only: when the
Deployment's template changes, the old pod is gone before a new one is
created. Every other replacement is the ReplicaSet's, and it does not wait
for the old pod to finish terminating:

| How the pod goes | The overlap |
|---|---|
| a rollout (an image or spec change) | none: `Recreate` waits |
| `kubectl delete pod`, a kured drain | normally up to the 15-second grace period, from when the kubelet acts |
| an eviction under node pressure | as the kubelet's eviction policy allows: no grace at a hard threshold, the kubelet's own at a soft one |
| a container restart (liveness, out of memory) | none: same pod, restarted in place |
| its node stops answering | the replacement waits for the pod's tolerations, about five minutes by default; then for as long as the old pod shows `Terminating` or `Unknown`, with no fixed end: until the node returns or the owner removes it |

While two pods exist, each runs its own one job under its own 4 cores and
6 GiB, and each supervisor's memory check still refuses a job its node
cannot hold. The old pod is marked not ready when it starts terminating,
and once the replacement is ready new jobs go only to it. A job that was
running on the old pod is lost, and its id means nothing to the new one:
lab-mcp gets a 404 or no answer for it. A job has no effect outside the pod
that ran it, so running it again is safe. The one write that happens
elsewhere is lab-mcp's package save to Manyfold: check it with
`models_package_verify` before repeating a save that was cut off.

What to do when it is not clear which pod is the worker: the runbook,
"When a replacement is ambiguous".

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
go in, the three that turn it off, an emergency stop, what to do when a
replacement is ambiguous, and the checks after each step.
