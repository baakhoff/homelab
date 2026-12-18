# Changelog

All notable changes to the knowledge image. The version is in `VERSION`
and is the image's tag.

## 0.1.2 (unreleased)

- The provider accepts one more rerank answer: `model` `rerank-v5.0-pro`
  together with `provider` exactly `Cohere`, on the pinned
  `cohere/rerank-5-pro` route only. The service and
  `python -m knowledge.provider --smoke` both use it; both stopped at
  `rerank answer names another model` on such an answer before. That id
  without `Cohere`, any other id or provider (`rerank-v5.0-fast`
  included), and an answer failing any other check still fail, and a
  changed pin accepts no alias. The embedding alias, the request, its ZDR
  policy and every other check are unchanged.

## 0.1.1 (unreleased)

- The provider accepts one more embedding answer: `model`
  `text-embedding-3-large` together with `provider` exactly `Azure`, on the
  pinned `openai/text-embedding-3-large` route only. The service and
  `python -m knowledge.provider --smoke` both use it; both stopped at
  `embedding answer names another model` on such an answer before. That
  id without `Azure`, any other id or provider, and any rerank alias still
  fail, and a changed pin accepts no alias. The request, its ZDR policy
  and every other check are unchanged.

## 0.1.0 (unreleased)

First version: the service's own code, behind gates that are all off by
default.

- HTTP API on port 8080 (`python -m knowledge`): `GET /healthz`, and with
  the bearer token `GET /v1/status`, `POST /v1/search` (hybrid keyword and
  vector) and `POST /v1/retrieve` (the same, reranked). No OpenAPI, docs,
  redirects or metrics routes.
- Requests are authenticated, rate limited, capped at 4 KiB and validated
  against the exact request shape before any work; errors are one fixed
  word.
- Every stored passage is re-read from its live source before it is
  returned or reranked: revoked, changed or newly excluded records drop out
  at once, and hits carry the live record's metadata.
- `python -m knowledge.sync` rebuilds each enabled source's index from live
  records. A source that fails or passes a cap before publish keeps its
  last snapshot; after a publish PostgreSQL did not acknowledge, either
  snapshot may be active; when only the cleanup after an acknowledged
  publish fails, the new snapshot stays active.
  `--dry-run` only scans and prints per-source volumes.
- Passages follow Markdown structure with the title and heading path, at
  most 1,600 characters with overlap, in any language. Links lose
  credentials, queries and fragments; records holding common credential
  formats are not indexed.
- Logs are telemetry events of fixed words and counters, never content.
- The image: Python 3.13 slim base pinned by digest, exact pins as binary
  wheels, non-root, read-only root; only the package and its pins are built
  in. CI runs every test in the image against throwaway PostgreSQL 18 and
  Qdrant 1.16.3 (the cluster's pinned images) that share one loopback with
  the tests and have no network, and publishes only the tested image.
- An end-to-end test runs the real modules through sync and the HTTP API
  against synthetic sources and provider on loopback; `production()` takes
  an optional HTTP transport for that, unset in the pods.
