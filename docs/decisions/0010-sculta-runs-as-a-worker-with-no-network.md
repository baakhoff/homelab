# 0010 — Sculta runs as a stateless worker with no network, reached only through lab-mcp

- Status: accepted
- Date: 2026-12-11

## Context

The agents get 3D tools: they write a few lines of Sculta, a language for
3D parts, and get back measurements, a picture or a file to print. Sculta's
evaluator is someone else's program, and what it evaluates is text an agent
wrote, possibly from something it read on the web. So a script has to be
treated as untrusted code, and the question is where it runs and what it can
touch there.

Upstream ships the evaluator as a library, a command-line tool, an MCP
server, and `forma-server`, an HTTP worker that takes a script and answers
with the result. The server turns off reading files, takes meshes to work on
inside the request, keeps nothing between requests, and has no login of its
own. It bounds the size and the read time of a request, but not how long a
script runs or how much memory it takes. Upstream publishes it as a static
binary with each release, under GPL-3.0-or-later.

## Decision

The worker runs as its own Deployment in its own namespace,
`clusters/lab/sculta/`, from upstream's release binary, and lab-mcp calls it
over HTTP. Not inside lab-mcp, and not as a process lab-mcp starts: lab-mcp
holds the token and the keys for every other service, and a script must not
run beside them.

The worker is held in from every side:

- **No network out**, not even DNS. Its NetworkPolicy denies all egress, so
  a script cannot reach the house, the cluster or the internet even if the
  evaluator could be talked into trying.
- **In only from lab-mcp's pods**, by a NetworkPolicy door on both sides,
  and from the ingress controller for two read-only paths behind the admin
  gate: `/health` and `/spec`, the language reference. Scripts are not
  routed through the Ingress at all.
- **Nothing to take:** no service-account token, no Secret, no volume, a
  read-only root, no capabilities, Pod Security restricted, its own uid.
- **Bounded:** two workers and upstream's queue in front of them, 1 GiB of
  memory and two cores, and a liveness probe that restarts a pod whose
  workers have been held for about two minutes.

The image is the release binary checked against a pinned SHA-256, copied
into an empty image beside its licence, its corresponding source and the
notices of what it links. Nothing is compiled here. CI checks the image as
the cluster runs it, with no network, against one known part over HTTP, and
publishes only that tested image.

## Consequences

- A script that misbehaves costs at most a restart of a pod that keeps
  nothing. The other requests in flight at that moment fail with it, and
  lab-mcp sees a few seconds without a worker.
- No backup and no storage to look after: the scripts and the parts live
  with whoever asked for them.
- Upstream's own limits are part of the contract: the 16 MiB body, the
  statement cap, the formats. An upgrade re-reads the server's source, moves
  the version and three checksums together, and passes the same checks
  before it is published. Renovate does not move it.
- Running someone else's binary means trusting their build. The checksum
  pins which build; the shipped source is the one the release names, not one
  we compiled and compared.
- The image is the x86-64 build only, which is what the nodes are.
- One replica. More would only add throughput, and nothing needs it yet.
