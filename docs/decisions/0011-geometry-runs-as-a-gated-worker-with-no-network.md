# 0011 — Geometry runs as a gated worker with no network, reached only through lab-mcp

- Status: accepted
- Date: 2026-12-16

## Context

The agents' 3D work needs more than Sculta gives them (0010): checks on
meshes they did not write (clearance, collision, wall thickness,
printability), parametric CAD that exports STEP, and Blender scenes and
renders. The engines for that are large Python libraries with native code -
a mesh library, a CAD kernel, Blender as a module - and what they are handed
is untrusted: meshes and CAD files from the web, parameters an agent wrote.
A render or a boolean on a bad mesh can take minutes and gigabytes.

lab-mcp, which offers the tools, holds the MCP token and the keys for every
other service, so the jobs must not run beside it. The cluster is three
small nodes that run everything else too, and the worker is wanted now and
then, not all day.

## Decision

The worker runs as its own Deployment in its own namespace,
`clusters/lab/geometry/`, from `images/geometry`, and lab-mcp calls it over
HTTP at `http://geometry.geometry.svc.cluster.local`. Not inside lab-mcp,
not inside Sculta's worker, and not as a second MCP server: lab-mcp stays
the only one, and the geometry tools are its tools.

The worker is held in the way Sculta's is:

- **No network out**, not even DNS (`egress: []`). Inputs arrive in the
  request, results leave in the answer.
- **In only from lab-mcp's pods**, by a NetworkPolicy door on both sides.
  No Ingress, not even for `/health`.
- **Nothing to take:** no service-account token, no Secret, no volume but a
  4 GiB `emptyDir` at `/tmp`, a read-only root, no capabilities, Pod
  Security restricted, its own uid.
- **One job at a time per pod** in a short-lived child process under a
  small supervisor, which enforces time limits by killing the child's
  process group.

What is new is how it shares the nodes:

- **A ceiling, not a reservation.** The pod may use 4 cores and 6 GiB, and
  requests 50m and 128 MiB, set low rather than measured; the scheduler
  counts those on its node for as long as the pod exists, job or no job.
  Nothing more is reserved: room for a job is borrowed while it runs, and
  before starting one the supervisor checks that the node and the
  container have the memory its profile needs and refuses the job if not.
- **Low priority, never preempting.** Its own PriorityClass, -50: below
  every service at 0, above the agent pods at -100 (0006). `Never` means
  the scheduler will not evict other pods to place the worker; it waits
  for room. Priority does not set the node-pressure eviction order on its
  own: the kubelet ranks first the pods using more memory than they
  request, then by priority, then by how far over they are. Neither the
  worker nor the agent pods is guaranteed to go first, and a running job's
  memory use can bring its node under pressure for other pods.
- **One replica, and `Recreate` for rollouts**, so changing the image or
  the spec never runs old and new side by side. That is all `Recreate`
  fences. A pod deleted, drained, evicted or lost with its node gets a
  replacement from its ReplicaSet that does not wait for the old one to
  finish terminating, so "one job at a time" holds per pod, not for the
  Service. The overlap is kept short rather than prevented: in a normal
  deletion a 15-second grace period, after which the kubelet kills the
  container and the job with it; a pressure eviction follows the kubelet's
  eviction policy instead. A pod held by a node that stopped answering
  stays until the node returns or the owner removes it, by the runbook's
  steps for an ambiguous replacement. Strict
  at-most-one would take a StatefulSet's identity, and with it waiting for
  a lost node before any replacement; a worker that keeps nothing and
  reaches nothing does not need that, and should not wait for it.
- **Shipped off, turned on by the owner.** The Deployment has zero replicas
  and lab-mcp's `GEOMETRY_WORKER_URL` is empty. Turning it on is two
  commits, worker first, then the address; turning it off is the reverse
  (`docs/runbooks/geometry-worker.md`). Saving packages to Manyfold is a
  third switch, `MANYFOLD_PACKAGE_SAVE_ENABLED`, off by default and separate
  from `MANYFOLD_SAVE_ENABLED`.

## Consequences

- A job that misbehaves is stopped by its time limit or by the container's
  memory limit, at worst with a restart of a pod that keeps nothing. Below
  those limits it still shares its node: its memory use can bring the node
  under pressure, and then the kubelet's ranking decides which pod is
  evicted.
- While it is off there is no pod: nothing pulled, scheduled or requested.
  While it is on, its 50m and 128 MiB requests count on its node whether
  or not a job runs; no idle usage has been measured.
- A job can be refused, or evicted while it runs, when the nodes are busy.
  A lost job may show as an unknown job or a missing result rather than a
  failure answer; the agent retries later.
- No backup and no storage to look after.
- A rollout or an emergency stop leaves the tools without a worker until
  the new pod is ready; a job running at that moment is lost.
- Any other replacement can give two workers for a while, each with its
  own job and its own 6 GiB ceiling: after a delete or drain normally up to
  the 15-second grace period, after a pressure eviction as the kubelet's
  policy allows, and with no fixed end when a node is lost. Each
  supervisor's memory check still applies on its own node. A job on the
  replaced pod is lost and its
  id unknown to the new one; since a job has no effect outside its pod,
  running it again is safe, and only a cut-off package save to Manyfold is
  checked by reading it back before it is repeated.
- The image is large, x86-64 only, and slow to pull the first time on each
  node.
- Each switch is a commit, so turning it on or off takes a merge and a Flux
  reconcile, not a command; `kubectl scale` stops it at once, but Flux
  restores git's value within ten minutes.
