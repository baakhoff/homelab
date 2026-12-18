# Changelog

All notable changes to the knowledge image. The version is in `VERSION`
and is the image's tag.

## 0.1.3 (unreleased)

- `python -m knowledge.provider --smoke` accepts a guardrail-specific HTTP
  404 on a denial probe, as well as the 403, and prints it as
  `HTTP 404 observed with guardrail model-refusal wording, cause not
  checked`. Before, it stopped at `denial probe
  openai/text-embedding-3-small answered HTTP 404, expected 403`. Only
  the probes' own requests read a 404, within 16 KiB, identity-encoded,
  strictly parsed and within the time budget, closing included; the body
  is never printed or logged. Only some fields and categories of the live
  404s were kept, not their words or complete key sets, so the rule is
  intentionally narrow and was chosen on synthetic cases: `error` with
  only an integer `code` 404, a string `message` and `metadata` holding
  only a string `failed_routing_step` (a string `user_id` beside it is
  tolerated, not observed), and a message whose every clause either
  refuses the model directly or is the one neutral note that endpoints
  match the data policy, with the guardrail linked to the refusal (not
  just inside a model ID) or as the step's last word, neither negated nor
  disabled, and no word for another cause. Any other 404 or status fails
  the smoke before the next probe. A match shows the refusal's wording,
  not that the model allowlist caused it. Check 3 and the stop line now
  cover a 404 and name routing, privacy and data policy among the causes
  to rule out. The service, the 403 handling, the ZDR check and every
  request are unchanged.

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
