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
- **One job at a time** in a short-lived child process under a small
  supervisor, which enforces time limits by killing the child's process
  group.

What is new is how it shares the nodes:

- **A ceiling, not a reservation.** The pod may use 4 cores and 6 GiB, and
  asks for 50m and 128 MiB. Room for a job is borrowed while it runs; before
  starting one the supervisor checks that the node and the container have
  the memory its profile needs and refuses the job if not.
- **Low priority, never preempting.** Its own PriorityClass, -50: below
  every service at 0, above the agent pods at -100, which stay the first to
  go (0006). Under memory pressure a running job is evicted before any
  service, and the worker never moves another pod to make room.
- **One replica at most, replaced rather than doubled** (`Recreate`), so two
  6 GiB pods never coexist.
- **Shipped off, turned on by the owner.** The Deployment has zero replicas
  and lab-mcp's `GEOMETRY_WORKER_URL` is empty. Turning it on is two
  commits, worker first, then the address; turning it off is the reverse
  (`docs/runbooks/geometry-worker.md`). Saving packages to Manyfold is a
  third switch, `MANYFOLD_PACKAGE_SAVE_ENABLED`, off by default and separate
  from `MANYFOLD_SAVE_ENABLED`.

## Consequences

- A job that misbehaves costs at most a restart of a pod that keeps
  nothing. With one job at a time, it takes only itself down.
- While it is off it costs nothing: no pod, no pull, no reservation. While
  it is on and idle it costs about one small pod.
- A job can be refused, or evicted while it runs, when the nodes are busy.
  The services win; the agent retries later.
- No backup and no storage to look after.
- A rollout or an emergency stop leaves the tools without a worker until
  the new pod is ready; a job running at that moment is lost.
- The image is large, x86-64 only, and slow to pull the first time on each
  node.
- Each switch is a commit, so turning it on or off takes a merge and a Flux
  reconcile, not a command; `kubectl scale` stops it at once, but Flux
  restores git's value within ten minutes.
