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
(`knowledge/provider.py`, [PROVIDER.md](PROVIDER.md)), the stores
(`knowledge/storage/`, [STORAGE.md](STORAGE.md)) and the source adapters
(`knowledge/sources.py`, [SOURCES.md](SOURCES.md)) are separate modules
with their own docs, reached only through the interfaces in
`knowledge/deps.py`; the entry points import them at startup, never on
import. The offline evaluation tools are in [evaluation/](evaluation/README.md)
and are not part of the image.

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
30 documents. Each candidate must match the fingerprint of the live
record's six original adapter fields and an exact regenerated passage.
The record must still exist, meet the adapter contract and pass the
exclusions below. Between reads, the service retains only hit metadata
and matching candidate passages, not entire bodies or all their passages.
The hit's cleaned title, link and timestamp come from the live record.
Only kept passages reach the reranker. A dependency that fails, or
answers outside its contract, makes the request a 503 with no content.

A source that answers 403 or 404 on a re-read is treated as "gone" and the
passage is dropped. A 403 shows only that this one read was refused. It does
not show what the key can or cannot read: to confirm a key's reach, read its
user or role assignment and the source's sharing policy in that source.

## Sync

`python -m knowledge.sync` needs both `KNOWLEDGE_SOURCES` and
`KNOWLEDGE_ZDR_VERIFIED=true`. For each enabled source it scans the full
inventory, re-reads every record (a record revoked since the scan is
skipped, a changed one is taken as it is now), drops excluded records,
cuts passages and hands the documents to the stores, which embed them in
batches of at most 16 and publish the new snapshot only when it is
complete. Each source syncs on its own: a failure stops that source, the
others still sync, and the run exits 1. Its log line carries only fixed
words, never the error:

- Before publish (`"stage":"source"`, `"embed"` or `"store"`, or
  `"outcome":"blocked"` past 20,000 records or 100,000 passages) the
  source keeps its last good snapshot.
- `"stage":"store"` also covers a publish that PostgreSQL did not
  acknowledge. Its commit outcome is unknown: the old or the new snapshot
  may be active. Read `/v1/status`; the next successful sync settles it.
- `"stage":"cleanup"` means publish was acknowledged and only deleting the
  older vectors failed. The new snapshot is active and searchable, the
  stale vectors are never searched, and the next successful sync deletes
  them.

In every case the next sync copies the vectors of unchanged passages from
the active snapshot and from the attempt just before it, and embeds only
the rest (see [STORAGE.md](STORAGE.md#writing-a-snapshot)). Exit status:
0 all synced, 1 a source or the setup failed (cleanup included), 2 invalid
settings or arguments, 3 disabled.

`--dry-run` needs only `KNOWLEDGE_SOURCES`. It scans each source and
prints one JSON line per source: documents, passages, characters,
embedding batches and excluded records. It makes no provider call, opens
no store and does no re-reads.

### Passages and exclusions

Text is cut at Markdown headings outside code fences. The title and
heading path are context, capped together at 300 characters; a longer
prefix ends in an ellipsis and omits the heading tail. Empty sections do
not produce their own passages. Each passage fits within 1,600 characters
including context. The cleaned body is split at paragraph, line, sentence
(Latin, Cyrillic and CJK punctuation) or word boundaries, with up to about
200 characters of overlap. Text without a boundary is cut hard, not
truncated at the end of the body. Duplicate passages are kept once.

Before cutting, recognized web and FTP links lose credentials, queries
and fragments; recognized Markdown images keep their alt text. The cleaner
also removes control characters and recognizes inline `data:` URI tokens
with plain, percent-encoded or base64 payloads, including when the media
type is omitted. It does not decode the payload or parse all HTML and
Markdown. Whitespace, quotes and markup delimiters can end a match; split,
obfuscated or malformed forms may not be removed, and adjacent punctuation
may be treated as part of the URI.

The same cleaned title, capped at 256 characters after cleaning, is used
for passage context, the catalog, dense and sparse indexing, and API hits.
An empty cleaned title stays empty. Passage keys use this title so sync
does not reuse an embedding for different input. A record is not indexed
when its cleaned text or title matches a common credential format (private
keys, cloud and Git host tokens, chat bot tokens, JWTs, `password: ...`-style
assignments with a real-looking value) or is titled as a secret store
("Passwords", "API keys", "Recovery codes"). The match is deliberately
narrow so that text about passwords stays searchable; it is a safety net,
not a guarantee. Keep secrets out of the indexed sources.

## Logs

Each handled status, search or retrieve request, and each source processed
by sync, logs a JSON line of fixed words and counters, for example
`{"event":"api","route":"search","outcome":"ok","ms":41,"hits":3,"candidates":9,"checked":4,"dropped":1}`.
The API and sync entrypoints write only these fixed-field telemetry lines
through their stderr log handler, not raw HTTP client or server logs.
Uvicorn's access log is off. This does not control logs from other services.

## Limits

- Single household principal: whoever holds the token sees every enabled
  source. There are no per-user permissions.
- The secret filter is a heuristic.
- Search and retrieve re-read up to 30 distinct documents sequentially.
  Each Vikunja task can require a second request to check its project.
- Each source scan has hard caps: 20 000 documents, 128 MiB of kept
  documents in memory, 1 MiB of text per document and 8 MiB per source
  answer. A source past any of them fails its whole scan, and sync keeps
  that source's last snapshot; nothing is indexed in part. See
  [SOURCES.md](SOURCES.md#limits-and-memory).
- Nothing here has been run against the real provider or sources. The
  tests against real PostgreSQL and Qdrant run only in CI.

## Testing

Synthetic only, from this directory:

```sh
uv run --no-project --python 3.13 --with-requirements requirements.txt \
  --with-requirements requirements-test.txt python -B -m pytest -p no:cacheprovider tests ci
```

- Unit and HTTP contract tests use in-memory stand-ins and a real uvicorn
  server on loopback.
- `tests/test_integration.py` builds the real modules with `production()`
  and runs sync, `/v1/status`, `/v1/search` and `/v1/retrieve` against
  synthetic Outline, Paperless, Karakeep, Vikunja and OpenRouter services
  (`tests/world.py`), reached through the one HTTP transport `production()`
  accepts. It covers edits, archiving, deletion and 403s before the next
  sync, a Vikunja task whose project is archived after sync (dropped before
  rerank), an Outline re-read whose hidden record names another, missing or
  malformed id (a 503 at query time, a failed source at sync), store
  failures before, during and after publish, failing sources and providers,
  the ZDR policy per model, closed gates, failed syncs and the size limits
  the modules share. A socket guard fails any test that leaves loopback.
- Store and integration tests run against loopback fakes everywhere. Their
  real-store cases skip unless `KNOWLEDGE_TEST_STORES` or
  `KNOWLEDGE_TEST_DISPOSABLE` is set. Setting either one asks for real
  stores, and the harness then refuses to run unless both are `true` and the
  environment names exactly the disposable CI target below, because it drops
  the tables and the collection. Never set them locally.

CI (`.github/workflows/knowledge-image.yml`) builds the image and runs
every test inside it. PostgreSQL 18 and Qdrant 1.16.3, the cluster's images
pinned by digest, run as throwaway containers. PostgreSQL has no network;
Qdrant and the tests join its network namespace, so all three share one
loopback and nothing else. The test container gets `KNOWLEDGE_TEST_STORES=true`,
`KNOWLEDGE_TEST_DISPOSABLE=true`, `PGHOST=127.0.0.1`, `PGPORT=5432`,
`PGDATABASE=knowledge_test`, `PGUSER=knowledge_test` and
`QDRANT_URL=http://127.0.0.1:6333`, with random per-run credentials.
Production settings are unchanged. The tests, `evaluation/` and the test
pins are mounted read only, never built in, and any skipped test fails the
step. CI then starts the real server with no network to check it over
loopback. On `main` it publishes the tested image as
`ghcr.io/<owner>/knowledge:<VERSION>`, never over an existing tag.

## Upgrading

Change a pin in `requirements.txt` together with the full resolve
(`uv pip compile` for CPython 3.13 on x86-64 Linux), the base image by tag
and digest in the `Dockerfile`, then `VERSION` and `CHANGELOG.md`.
