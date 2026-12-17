# knowledge

The lab's knowledge service: one search over the text of approved sources
(Outline, Paperless, Karakeep, Vikunja). It indexes passages for keyword
and vector search, re-reads every candidate from its live source before
returning it, reranks only those verified passages, and answers with
relative links into the source. lab-mcp is its only client.

One image, two commands:

| Command | What it does |
|---|---|
| `python -m knowledge` (default) | the HTTP API on port 8080 |
| `python -m knowledge.sync` | rebuilds the index of every enabled source |
| `python -m knowledge.sync --dry-run` | scans the sources and prints volumes; no provider, no store |

This directory holds the service's own code. The provider client
(`knowledge/provider.py`), the stores (`knowledge/storage`) and the source
adapters (`knowledge/sources`) are separate modules with their own docs,
reached only through the interfaces in `knowledge/deps.py`; the entry
points import them at startup, never on import.

## Gates

Everything is off until the operator turns it on:

| Variable | Effect |
|---|---|
| `KNOWLEDGE_TOKEN` | the bearer token for every `/v1` route, at least 32 ASCII letters and digits; the API does not start without it |
| `KNOWLEDGE_SOURCES` | a comma-separated subset of `outline,paperless,karakeep,vikunja`; empty means no source is read, searched or reported |
| `KNOWLEDGE_ZDR_VERIFIED` | exactly `true` once the operator has verified the provider's zero-data-retention setup; anything else means no text goes to the provider, so no indexing and no search |

A malformed value stops the program with an error that names the variable,
never its value. The provider, store and source modules read their own
variables (keys, database and vector store settings).

## HTTP API

`GET /healthz` needs nothing and touches nothing. Every other route needs
`Authorization: Bearer <KNOWLEDGE_TOKEN>`.

`POST /v1/search` and `POST /v1/retrieve` take exactly:

```json
{"query": "how is the bridge set up", "sources": ["outline"], "limit": 5}
```

`query` is trimmed, 1 to 512 characters, no control characters except
tabs and line breaks. `sources` is optional (default: every enabled
source), unique, each one enabled. `limit` is optional, an integer from 1
to 10 (default 5). Any other key, type or value is a 400. Both answer:

```json
{"hits": [{"source": "outline", "id": "abc-123", "title": "Network",
           "text": "Network › Bridge\n\nThe bridge carries ...",
           "url": "/doc/network-abc123", "updated_at": "2026-12-01T10:00:00Z", "score": 0.82}]}
```

`url` is a path inside the source's own site (one leading `/`, letters,
digits and `/._~-` only) or empty. `search` orders by the stores' hybrid
score; `retrieve` reranks the verified passages and orders by that score.

`GET /v1/status` answers `{"sources": [{"source", "documents", "passages",
"synced_at"}]}` for the enabled sources, `synced_at` being the last
successful sync (UTC) or empty.

Errors are `{"error": "<word>"}`: `bad_request` 400, `unauthorized` 401,
`not_found` 404, `method_not_allowed` 405, `too_large` 413 (body over
4 KiB), `unsupported` 415 (not JSON), `rate_limited` 429 (over 60 requests
a minute, burst 20), `internal` 500, and 503 for `disabled` (a gate is
off), `busy` (four requests already in flight) and `unavailable` (the
provider, the stores or a source failed). No route redirects; there is no
OpenAPI, docs or metrics route.

### What a hit has passed

For each request the service embeds the query, asks the stores for up to
3 candidates per wanted hit (6 for `retrieve`, at most 60), and re-reads
each candidate's document from its source, once per document and at most
30 documents. A candidate is kept only when the live record still exists,
matches the adapter contract, has the fingerprint the index holds, is not
excluded (below), and still yields that exact passage. The hit's title,
link and timestamp come from the live record. Only kept passages reach the
reranker. A dependency that fails, or answers outside its contract, makes
the request a 503 with no content.

## Sync

`python -m knowledge.sync` needs both `KNOWLEDGE_SOURCES` and
`KNOWLEDGE_ZDR_VERIFIED=true`. For each enabled source it scans the full
inventory, re-reads every record (a record revoked since the scan is
skipped, a changed one is taken as it is now), drops excluded records,
cuts passages and hands the documents to the stores, which embed them in
batches of at most 16 and publish the new snapshot only when it is
complete. A source that fails, or passes 20,000 records or 100,000
passages, keeps its last good snapshot; the others still sync. Exit status:
0 all synced, 1 a source or the setup failed, 2 invalid settings or
arguments, 3 disabled.

`--dry-run` needs only `KNOWLEDGE_SOURCES`. It scans each source and
prints one JSON line per source: documents, passages, characters,
embedding batches and excluded records. It makes no provider call, opens
no store and does no re-reads.

### Passages and exclusions

Text is cut along its Markdown headings (outside code fences). Each
passage starts with the title and heading path, then up to 1,600
characters in total, split at paragraph, line, sentence (Latin, Cyrillic
and CJK punctuation) or word boundaries, with about 200 characters of
overlap; text with no boundary at all is cut hard, and nothing is dropped.
Empty sections give nothing and a repeated passage is kept once.

Before cutting, links lose credentials, queries and fragments, images keep
their alt text, inline `data:` content and control characters go. A record
is not indexed when it holds a common credential format (private keys,
cloud and Git host tokens, chat bot tokens, JWTs, `password: ...`-style
assignments with a real-looking value) or is titled as a secret store
("Passwords", "API keys", "Recovery codes"). The match is deliberately
narrow so that text about passwords stays searchable; it is a safety net,
not a guarantee. Keep secrets out of the indexed sources.

## Logs

Every request and every sync source logs one JSON line of fixed words and
counters, for example
`{"event":"api","route":"search","outcome":"ok","ms":41,"hits":3,"candidates":9,"checked":4,"dropped":1}`.
No query, text, title, id, link, exception message or credential is ever
logged; uvicorn's access log is off.

## Limits

- Single household principal: whoever holds the token sees every enabled
  source. There are no per-user permissions.
- The secret filter is a heuristic.
- Re-reads are sequential: a search costs up to 30 source requests.
- Nothing here has been run against the real provider, stores or sources.

## Testing

Synthetic only: in-memory stand-ins for the provider, stores and sources,
and a real uvicorn server on loopback. From this directory:

```sh
uv run --no-project --python 3.13 --with-requirements requirements.txt \
  --with-requirements requirements-test.txt python -B -m pytest -p no:cacheprovider tests ci
```

CI (`.github/workflows/knowledge-image.yml`) builds the image, runs every
test inside it against throwaway PostgreSQL 18 and Qdrant 1.16.3
containers on a network with no route out (`KNOWLEDGE_TEST_STORES=true`),
starts the real server with no network to check it over loopback, and on
`main` publishes the tested image as `ghcr.io/<owner>/knowledge:<VERSION>`,
never over an existing tag.

## Upgrading

Change a pin in `requirements.txt` together with the full resolve
(`uv pip compile` for CPython 3.13 on x86-64 Linux), the base image by tag
and digest in the `Dockerfile`, then `VERSION` and `CHANGELOG.md`.
