# Knowledge base

One search across Outline, Paperless, Karakeep and Vikunja for lab-mcp's
tools: a sync reads each enabled source, splits it into passages, embeds them
and keeps them in Postgres and Qdrant; an API answers a query with the best
passages, each checked against the live source first. The code is
`images/knowledge` (`ghcr.io/baakhoff/knowledge`); why it is built this way is
[ADR 0012](../../../docs/decisions/0012-knowledge-base-is-a-gated-derived-index.md).

**Step 7: the lab-mcp tools are on.** The first manual Outline sync completed
on 2026-12-20. The API runs at `replicas: 1`; its step 5 checks passed on
2026-12-21. A sync run starts every fourth hour from 06:40 to 22:40
(`Europe/Copenhagen`), reads the enabled sources and embeds what changed;
the first scheduled run succeeded on 2026-12-21. lab-mcp holds the same
bearer and has `KNOWLEDGE_URL` set, so its four knowledge tools reach the API.

**Step 8: Karakeep configuration.** Both workload manifests set
`KNOWLEDGE_SOURCES` to `"outline,karakeep"` and `KNOWLEDGE_ZDR_VERIFIED` to
`"true"`. Karakeep requires its own scoped read-only key in the encrypted
runtime Secret, alongside the dedicated provider and scoped Outline keys.
Outline is the only source confirmed indexed. Karakeep's first successful
scheduled sync from the new CronJob template is not yet verified.

PostgreSQL and Qdrant each request one replica. Only PostgreSQL is enrolled
in nightly backups; a nonempty snapshot was verified on 2026-12-19 and no
restore has been tested. The [runbook](../../../docs/runbooks/knowledge.md)
records one-time exceptions for provider approval (Step 3), the first
Outline sync (Step 4), and Karakeep (Step 8). The Step 3 exclusion probes
remain unverified. `tests/knowledge-manifests` checks that each checkout is
compatible with the runbook; it cannot prove the order of merges or
reconciliation.

| File | What it is |
|---|---|
| `namespace.yaml` | The namespace, Pod Security `baseline` (below) |
| `resourcequota.yaml` | The ceiling for everything that can run here at once |
| `deployment.yaml` | The API, FastAPI on 8080 |
| `service.yaml` | `knowledge`, port 80 to 8080, cluster-internal |
| `cronjob.yaml` | The sync, `python -m knowledge.sync`, behind its `wait-for-network` init container |
| `postgres.yaml` | Postgres 18 and its Service |
| `qdrant.yaml` | Qdrant and its Service |
| `networkpolicy.yaml` | Deny by default, then each path below |
| `alerts.yaml` | `KnowledgeSyncStale` |
| `backup-rbac.yaml` | The backup driver's rights here; its direct Secret GET is narrowed, but its Jobs can mount namespace Secrets |
| `secret.sops.yaml` | `knowledge-runtime`, the owner's, from step 1 on |

## Who reaches it

Only lab-mcp, at `http://knowledge.knowledge.svc.cluster.local`, with the
bearer token `KNOWLEDGE_TOKEN` on every request but `GET /healthz`. There is
no web page, so no Ingress and no Pocket ID gate; the quota allows no
Ingress, NodePort or LoadBalancer. The API offers `GET /v1/status`,
`POST /v1/search` and `POST /v1/retrieve` and nothing else: no OpenAPI page,
no SQL, no arbitrary address. lab-mcp's egress rule to here comes with its
knowledge tools.

Postgres and Qdrant are reached by the API and the sync only; nothing reaches
the sync.

## What it can reach

The API and the sync: DNS, the two stores, and each source's API port —
Outline (`notes`, 3000), Paperless (8000), Karakeep (3000), Vikunja (3456) —
plus HTTPS outside the lab, for OpenRouter. Outline, Karakeep and Vikunja
already admit a short list of callers, so each has a
`networkpolicy-knowledge.yaml` adding these two pods to it; Paperless admits
every pod today and needs none. The stores reach nothing. The backup's restic
pod reaches DNS and HTTPS outside the lab.

These are NetworkPolicy rules, addresses and ports only. They cannot tell
OpenRouter from any other host on 443, or a source's read endpoints from its
write ones. What holds those lines: the provider address and models are fixed
in the image, the OpenRouter key is a dedicated one with its own guardrail,
and each source has its own read-only key. Karakeep's key acts as the
bookmark-owning account.

The wait below opens and closes a connection to the same destinations and
sends nothing, so it widens none of this.

## The start of a sync

k3s applies NetworkPolicy to a new pod a few seconds late, and until then a
destination's ingress rule refuses it. The sync opens Postgres at start with
no retry and its Job does not retry (`backoffLimit: 0`), so one early refusal
would fail the run. The init container `wait-for-network` therefore tries
the targets listed in its arguments in turn, retrying a refusal. They are the
two stores and each enabled source's Service; a target left behind by a
cleared source is still waited on until it is removed. It gives up 60 seconds
after it starts: no connection attempt begins after that, and a slow name
lookup can end it later. If a target is still unreachable then, it exits 1,
the sync never starts and the Job fails, which `KubeJobFailed` reports. The
log line of the wait gives the position of the target that was not reached,
counted from 1 in its argument list; it never names a host.
A source's Service is added to its arguments in the same commit that adds the
source to `KNOWLEDGE_SOURCES`. The API needs no wait: it opens the stores per
request, not at start, so a refusal in a new pod's first seconds fails that
one request and the next one is served.

## What it keeps

Postgres (`data`, 5 Gi): each source's documents, passages and sync state.
Qdrant (`storage`, 10 Gi): one vector per passage, 3072 dimensions
(`openai/text-embedding-3-large`). Both are derived from the sources and are
rebuilt together, never one alone. Postgres is in the nightly backup from
step 2 of the runbook; Qdrant is not. Both claims are kept when the stores
scale to zero (`persistentVolumeClaimRetentionPolicy: Retain`).

The backup's restic pod runs as root in the namespace of the volume it reads,
and Postgres's files are uid 70, mode 0700. That is why the namespace
enforces `baseline`, not `restricted`; every pod defined here meets
`restricted` on its own, and the test checks each one. The driver's Role
narrows direct GET to `restic-repo`. Its Job creation grant still lets a Job
mount `knowledge-runtime`: the backup driver is trusted with namespace Secrets.

## Its logs and alerts

The API and the sync write one JSON event per line, without content: no
query, no passage, no title, no document id, no key and no exception text.
The wait writes one such line too, on stderr: a fixed outcome word and
integers, never a host name.
Postgres logs errors without statement text, DETAIL or CONTEXT; Qdrant logs
warnings and errors only. Pod logs go to Loki and on to ClickHouse's raw logs
like every namespace's.

Alerts: kube-prometheus-stack's `KubeJobFailed` (a failed sync),
`KubeQuotaAlmostFull`/`KubeQuotaFullyUsed`/`KubeQuotaExceeded` and
`KubeContainerWaiting` already cover this namespace. `alerts.yaml` adds
`KnowledgeSyncStale`: when scheduled, 6 hours pending if no success was
recorded, or 24 hours since the last success plus 6 hours pending.

## Service checklist

- **Backed up:** Postgres's claim `knowledge/data-postgres-0`, from step 2,
  with the Role in `backup-rbac.yaml` and a `restic-repo` copy for this
  namespace. Qdrant is rebuilt from the sources instead.
- **Behind Pocket ID:** not applicable. There is no web listener; the API is
  cluster-internal, admits lab-mcp only, and wants the bearer token.
- **Feeding ClickHouse `raw`:** the content-free events reach the raw logs
  through the existing log pipeline. A model over them follows once the
  events are live.
- **lab-mcp tools:** `knowledge_search`, `knowledge_retrieve`,
  `knowledge_status` and `knowledge_sources`, in lab-mcp 0.4.0, on since
  step 7: `KNOWLEDGE_URL` is set and lab-mcp's Secret holds the bearer.
  Restart the Hermes gateway after a change to either.

## Pinned upstream behaviour

What the manifests rely on in the pinned images, each at that version. A
version bump means reading these again.

| Setting | Why | Upstream |
|---|---|---|
| `QDRANT__SERVICE__API_KEY` and every `QDRANT__…` variable | Environment variables override the config file, prefix `QDRANT`, `__` between levels | [src/settings.rs](https://github.com/qdrant/qdrant/blob/v1.16.3/src/settings.rs#L286) |
| `QDRANT__SERVICE__ENABLE_STATIC_CONTENT` | The web dashboard is on unless set, at `/dashboard`, and exempt from the API key | [src/actix/web_ui.rs](https://github.com/qdrant/qdrant/blob/v1.16.3/src/actix/web_ui.rs#L11-L14), [src/actix/mod.rs](https://github.com/qdrant/qdrant/blob/v1.16.3/src/actix/mod.rs#L89-L97) |
| `QDRANT__SERVICE__ENABLE_CORS` | CORS is on by default | [config/config.yaml](https://github.com/qdrant/qdrant/blob/v1.16.3/config/config.yaml#L257) |
| `QDRANT__TELEMETRY_DISABLED` | Usage reporting is on by default | [config/config.yaml](https://github.com/qdrant/qdrant/blob/v1.16.3/config/config.yaml#L334) |
| `QDRANT__LOG_LEVEL` | `INFO` by default | [config/config.yaml](https://github.com/qdrant/qdrant/blob/v1.16.3/config/config.yaml#L1) |
| `QDRANT__STORAGE__STORAGE_PATH`, `QDRANT__STORAGE__SNAPSHOTS_PATH` | Relative to the read-only working directory by default | [config/config.yaml](https://github.com/qdrant/qdrant/blob/v1.16.3/config/config.yaml#L19-L22) |
| `QDRANT_INIT_FILE_PATH` | Qdrant touches this file once started, in the read-only working directory unless set | [src/startup.rs](https://github.com/qdrant/qdrant/blob/v1.16.3/src/startup.rs#L13-L14) |
| `/livez`, `/readyz` | Liveness always answers; readiness waits for every shard; neither needs the API key | [src/actix/api/service_api.rs](https://github.com/qdrant/qdrant/blob/v1.16.3/src/actix/api/service_api.rs#L138-L149), [src/actix/mod.rs](https://github.com/qdrant/qdrant/blob/v1.16.3/src/actix/mod.rs#L89-L97) |
| Port 6333 only | gRPC listens on 6334 too; nothing here uses it, and policy admits only 6333 | [config/config.yaml](https://github.com/qdrant/qdrant/blob/v1.16.3/config/config.yaml#L251) |
| `PGDATA` left at its default | From 18 on, data lives in `/var/lib/postgresql/18/docker` below the volume at `/var/lib/postgresql` | [18/alpine3.25/Dockerfile](https://github.com/docker-library/postgres/blob/5f4fd2610c1a678ef1bc7ec2962e39f32d895387/18/alpine3.25/Dockerfile#L205-L208) |
| `PGDATA` default and the claim at `/var/lib/postgresql` | The entrypoint's check for data left at the old path stays quiet: nothing is mounted at `/var/lib/postgresql/data` | [18/alpine3.25/docker-entrypoint.sh](https://github.com/docker-library/postgres/blob/5f4fd2610c1a678ef1bc7ec2962e39f32d895387/18/alpine3.25/docker-entrypoint.sh#L246-L262) |
| uid 70, `/run/postgresql` on an emptyDir | The image's `postgres` user is uid 70; its socket directory is `/run/postgresql` | [18/alpine3.25/Dockerfile](https://github.com/docker-library/postgres/blob/5f4fd2610c1a678ef1bc7ec2962e39f32d895387/18/alpine3.25/Dockerfile#L11-L20) |
| `POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256` | Applies to host entries, including loopback, on fresh initialization only; existing data and bootstrap socket authentication are not changed | [entrypoint](https://github.com/docker-library/postgres/blob/5f4fd2610c1a678ef1bc7ec2962e39f32d895387/18/alpine3.25/docker-entrypoint.sh#L69-L85), [initdb](https://www.postgresql.org/docs/18/app-initdb.html) |
| `require_auth=scram-sha-256` | The operator SQL check requires libpq to see SCRAM authentication, separately from `pg_isready` | [libpq](https://www.postgresql.org/docs/18/libpq-connect.html#LIBPQ-CONNECT-REQUIRE-AUTH), [pg_isready](https://www.postgresql.org/docs/18/app-pg-isready.html) |
| `log_error_verbosity`, `log_min_error_statement` | `terse` drops DETAIL, HINT, QUERY and CONTEXT; `panic` keeps the statement text out of error lines | [Error reporting and logging](https://www.postgresql.org/docs/18/runtime-config-logging.html) |

Qdrant runs as uid 1000, gid 2000, fsGroup 3000, the values upstream's Helm
chart runs the same image with, read-only root and all.

## Limits

- One replica of each. A node drain stops search until the pod is back.
- The sync runs every fourth hour from 06:40 to 22:40, at most two hours each.
  A source changed at night is found at 06:40.
- `KNOWLEDGE_SOURCES` is the list of sources, and only these four exist. A new
  kind of source is a code change in `images/knowledge` first, then a door,
  an egress rule and a key here (runbook, More sources).
