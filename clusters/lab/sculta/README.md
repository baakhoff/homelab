# Sculta

[Sculta](https://github.com/wrong-nebula/sculta) (called forma until its
rename) is a small language for 3D parts: a few lines of text, evaluated into
a watertight mesh with its measurements. Here it runs as its HTTP worker,
`forma-server`, version 0.4.6, for lab-mcp's 3D tools: they send it a script,
and it answers with the part's invariants and size, a picture of it, or a
file to print or to keep (STL, 3MF, OBJ, GLB, STEP).

The image is upstream's release binary and nothing else
([images/sculta](../../../images/sculta/README.md)).

## Who reaches it

- **lab-mcp**, at `http://sculta.sculta.svc.cluster.local` (port 80 to the
  pod's 8080), straight to the Service. That is the only way a script gets
  in. The worker has no login of its own, so the door is the access control:
  one rule in this namespace's `networkpolicy.yaml` admits lab-mcp's pods,
  and the matching egress rule is in `clusters/lab/lab-mcp/networkpolicy.yaml`.
  Both halves are needed.
- **The admin, in a browser**, at <https://sculta.lab.baakhoff.com/spec>,
  and on Homepage under Tools. Behind the oauth2-proxy admin gate
  (`lab-admins` only), and for reading only: `/spec`, the language reference
  (`?dialect=compact`, `?gbnf=1` and `?topic=deform|curves|uv|remesh|scene`
  for the rest of it), and `/health`. Those are the two routed paths;
  `/v1/eval` and `/v1/process` are not, so every other path on the host is a
  404. The worker has no web interface.

## What it can reach

Nothing, not even DNS. It evaluates the text it is handed and answers with
what it computed. Upstream turns off reading files in the server, and a
mesh to work on arrives inside the request, so a script cannot fetch
anything from the house, the cluster or the internet, whatever it says. The
NetworkPolicy denies all egress so that this stays true if that ever
changes. CI runs the same checks against the image with no network at all.

Because egress is denied outright, this namespace has no
`networkpolicy-no-nas.yaml` ([docs/network.md](../../../docs/network.md),
"Pods and the LAN").

## What it keeps

Nothing. Each request is one script or mesh in and one answer out, and the
worker writes no file. The root filesystem is read-only and the pod has no
volume at all, not even an `emptyDir`. No volume, no backup entry: a lost
pod is replaced by an identical one. The scripts and the parts made from
them live wherever the agent put them.

## Limits

From forma-server itself, at 0.4.6:

- A request body of at most 16 MiB (413 past that), headers of at most
  16 KiB a line and 128 lines (431), and the whole request read within
  15 seconds (408). Chunked bodies are refused (501).
- At most 1024 statements a script. Of the meshes uploaded with one
  request it keeps 32; a 33rd pushes out the first.
- `FORMA_WORKERS` requests at once, two here, and up to eight per worker
  waiting. Past that it answers 503 at once.

And from the Deployment, because the server sets no limit on how long a
script runs or how much memory it takes:

- 1 GiB of memory. A script that builds a bigger mesh gets the pod killed
  and restarted, along with whatever else it was answering.
- Two cores. Scripts beyond that are slowed, not refused.
- `/health` is answered by the same workers. When both are busy for about
  two minutes, the liveness probe fails four times and the pod is
  restarted, which ends whatever held them.

One replica: a restart or a rollout leaves lab-mcp a few seconds without a
worker. A rollout starts the new pod before stopping the old one.

## Its logs

A start line (`forma-server 0.4.6 listening on http://0.0.0.0:8080
(workers=2)`) and, if a request panics, the method, the path and the panic
message. Never a request body. They go to Loki and `raw.logs` like every
pod's.

## Rolling it out

The Deployment names `ghcr.io/baakhoff/sculta:0.4.6`. The workflow
`.github/workflows/sculta-image.yml` can publish a new tag only from
`main`, after the exact image passes the HTTP tests and Trivy scan. Until
it exists, the first pod waits in `ImagePullBackOff` and retries. If
publication fails, check CI before retrying the rollout: rerun on `main`
after fixing a transient registry or scan error, or revert the Deployment
to a known-good published tag. The workflow never overwrites an existing tag.

After the first publish, check the package's visibility once: GitHub →
Packages → `sculta`. The cluster pulls without a secret, so it must be
**Public**. If it shows Private, Package settings → Danger zone → Change
visibility → Public. If the pod reports `ErrImagePull`, check this first.

The pod and its door:

```bash
kubectl -n sculta get deploy,pod,svc,ingress,networkpolicy
```

The Deployment should show `1/1`, the Service port `80/TCP`.

```bash
kubectl -n sculta rollout status deploy/sculta
```

```bash
kubectl -n sculta logs deploy/sculta
```

One line, `forma-server 0.4.6 listening on http://0.0.0.0:8080 (workers=2)`.

The worker from lab-mcp's side, through both halves of the door:

```bash
kubectl -n lab-mcp exec deploy/lab-mcp -- python -c "import urllib.request; print(urllib.request.urlopen('http://sculta.sculta.svc.cluster.local/health', timeout=5).read().decode())"
```

`{"status":"ok","version":"0.4.6","workers":2}`. A timeout here means one
half of the door is missing.

The full checks CI runs, against the cluster's worker. In one terminal on
the workstation:

```bash
kubectl -n sculta port-forward svc/sculta 8080:80
```

And in a second one, from the repo:

```bash
python3 images/sculta/tests/worker_checks.py http://127.0.0.1:8080 --version 0.4.6 --workers 2
```

Eleven lines starting `ok`, from `startup` to `body-limit`, and exit 0. The
first `FAIL` line names what differs and stops the run.

The gate routes nothing but the two read-only paths:

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://sculta.lab.baakhoff.com/v1/eval
```

`404`. In a browser, <https://sculta.lab.baakhoff.com/spec> shows the
language reference to `lab-admins` and a 403 to anyone else.

## Restarting it

Never `kubectl rollout restart`: Flux undoes it. Delete the pod and the
Deployment makes a new one:

```bash
kubectl -n sculta delete pod -l app.kubernetes.io/name=sculta
```

## Upgrading and rolling back

An upgrade is a pull request that moves the version in three places: the
Dockerfile's `ARG SCULTA_VERSION` with its three SHA-256 lines
(`images/sculta/README.md` has how to get them), the tag in
`deployment.yaml`, and the checks if the wire format changed. CI builds and
checks the new image on the pull request, and runs lab-mcp's Sculta tests
against it; the merge publishes it and Flux
rolls the pod to it.

Rolling back is a pull request that sets `deployment.yaml`'s tag back. Every
published tag stays in GHCR, so the old image is still there. Nothing is
kept, so there is nothing to migrate in either direction.

## Versions

- Running: [v0.4.6](https://github.com/wrong-nebula/sculta/releases/tag/v0.4.6),
  commit `48d3a9879a6b3662c47b7647edee0e91d1ef3d6c`.
- The HTTP API: [docs/reference/apis.md](https://github.com/wrong-nebula/sculta/blob/v0.4.6/docs/reference/apis.md)
  and [deploying the HTTP server](https://github.com/wrong-nebula/sculta/blob/v0.4.6/docs/how-to/deploy-http-server.md)
  at that tag.
- Licence: GPL-3.0-or-later. The image carries the licence, the
  corresponding source and the notices of what is linked in
  (`images/sculta/README.md`).
- Why it runs this way: [ADR 0010](../../../docs/decisions/0010-sculta-runs-as-a-worker-with-no-network.md).
