# Knowledge storage

`knowledge.storage` keeps the searchable snapshot of each source: metadata and generations in
PostgreSQL 18 (psycopg 3), passages and vectors in Qdrant v1.16.3 (REST over httpx). Sync code
calls `setup()` and `replace()`; the API calls `search()` and `status()`.

```python
with Store() as store:                      # reads PG* and QDRANT_* from the environment
    store.setup()                           # idempotent; sync only
    store.replace("outline", docs, provider.embed)
    hits = store.search(["outline"], query, vector, limit)   # limit 1..60
    rows = store.status(["outline", "paperless"])            # zero rows for unsynced sources
```

`docs` is any iterable of adapter documents (`source, id, title, text, url, updated_at`) plus
`chunks`, a list of passages of at most 1600 characters. Documents without chunks are skipped.
`fingerprint(doc)` is a SHA-256 over the six adapter fields; hits carry the indexed one so the
caller can compare it with the live document.

## Data model

| Store | What |
|---|---|
| `knowledge_meta` | The embedding model and dimension the data was built with. A different model fails closed. |
| `knowledge_sources` | Per source: `active_generation`, `next_generation`, counts, `synced_at`. |
| `knowledge_documents` | `(source, generation, id)` with cleaned title, url, updated_at, fingerprint (over the original fields). |
| `knowledge_passages` | `(source, generation, point)` linking a Qdrant point to its document. |
| Qdrant `knowledge` | Per passage and generation: dense vector `dense` (3072, cosine, on disk, HNSW on disk) and sparse `bm25` (IDF modifier, index on disk); payload `source`, `gen`, `doc`, `text`; keyword index on `source`, integer index on `gen`. |

Two identities:

- The **passage key** is a content address: a UUID from SHA-256 of (model, source, document id,
  cleaned title, passage). The same key means the same embedding input, so a stored vector with that key
  may be reused instead of embedding the passage again; which stored vectors qualify is below.
- The **point id** is a UUID from SHA-256 of (passage key, generation). Every point belongs to
  exactly one generation of one source, and no two generations share a point.

Generation numbers come from `next_generation`, which is incremented and committed before an
attempt writes anything, so a failed or abandoned attempt never shares its number with a later one.

## Writing a snapshot

`replace()` takes a per-source session advisory lock (a second writer gets `StoreBusy`),
allocates a fresh generation and prepares one document at a time. Each catalog/write batch holds
at most 128 passages from at most 64 documents. A large document can span batches; its metadata
is recorded once, and each continuation counts toward both batch limits. Within each batch the
writer fetches donor vectors for at most 32 passages at a time: up to 64 point IDs across the
active generation and the previous attempt (`generation - 1`). It copies vectors whose payloads
match exactly and whose vectors are valid, releasing them before the next fetch. The rest are
embedded in calls of at most 16 texts. Upserts hold at most 16 points and wait for Qdrant to
report them `completed`. Only after every batch completes does the writer check Qdrant's exact
point count and publish: one PostgreSQL transaction flips `active_generation` and drops the
other catalog generations, then Qdrant points of older generations are deleted.

An attempt writes and deletes only its own generation's points, and its cleanup deletes only
generations below its own. A writer that loses its database session (and with it the lock) can
therefore not change what a later writer publishes: its late writes land in its own, unpublished
generation and its late cleanup cannot reach a newer one. A lost session fails the next catalog
call, so the abandoned attempt never publishes.

Any failure before attempting publish (invalid or duplicate document, a document from another
source, a scan or provider exception, a short or unconfirmed Qdrant write) leaves the published
snapshot untouched and searchable. The next attempt can reuse the vectors the failed attempt
finished. Only the active generation and the immediately preceding one are donors, so after two
failed attempts in a row the older attempt's vectors are not reused; those passages, and any
whose donor point is missing, altered or invalid, are embedded again. If PostgreSQL does not
acknowledge publish, the commit outcome may be unknown and cleanup is not attempted. If Qdrant
cleanup fails after acknowledged publish, `replace()` raises `StoreCleanupError`; the new
snapshot stays searchable, any stale points are ineligible for search, and the next successful
run deletes them. An empty iterable publishes an empty snapshot: callers must only call
`replace()` with an iterable that completes a full scan or raises on an incomplete scan.

## Searching

`search()` reads the active generations, runs the Qdrant query, then opens one repeatable-read
transaction that reads the active generations again and the hits' metadata. Generation numbers
only grow, so the same numbers mean no publish crossed the query. If one did, the whole search
runs again on the new snapshot, at most 3 times; then it fails closed with `StoreBusy`.

Qdrant runs a dense and a BM25 prefetch, each filtered to (source, active generation), fused with
RRF (k = 60) under the same filter; a query without word terms uses the dense retriever alone.
Every hit is then checked against PostgreSQL: the point must belong to the active generation of
its source, the payload must name the same source and document, and the point id must match the
passage text and generation. Anything else is dropped. Query and document vectors are scaled to
unit length in double precision, then rounded to single precision, which is what Qdrant stores.

BM25 terms are Unicode words with case and diacritics folded, 5-letter prefixes of longer words
(so inflected forms meet in any language), CJK bigrams, and identifier-like runs kept whole
(`INV-2024-0042`, `pg_dump`, `v1.16.3`). Term ids are a stable BLAKE2b hash; Qdrant applies IDF.

Ranking limits:

- **IDF is collection-wide.** Qdrant counts document frequency over every point in the
  collection: other sources, failed attempts and generations not yet cleaned up all count. The
  filters decide which points are eligible, not how they score: IDF never makes an unpublished
  point or another source's point eligible, and which published ids are eligible does not depend
  on it. Scores do, so the returned top `limit` and its order can change after another source
  syncs or a scan fails.
- **Ties have no defined order.** Qdrant sums RRF scores in single precision and defines no order
  among equal scores; documents ranked (1st, 2nd) and (2nd, 1st) by the two retrievers tie, and
  the result keeps Qdrant's order for them. An exact identifier match raises the BM25 rank, but a
  document that is far down the dense ranking can still be fused below another one.

## Errors and limits

Store failures are `StoreError` (`StoreBusy`, `StoreCleanupError`, `StoreInvalid`) with fixed,
content-free messages and no chained cause. Exceptions from the documents iterable or from
`embed` propagate unchanged. Qdrant responses are capped at 16 MiB, redirects are not followed,
and every answer's shape is checked: a malformed response is a vector store error. PostgreSQL
connections have a 10 s connect timeout and 300 s statement and idle-in-transaction timeouts.

Document text may be up to 1 MiB of UTF-8; longer text is rejected before it is hashed. Ids
follow the HTTP contract, urls must be safe relative paths or empty, and `updated_at` must be
empty or an ISO 8601 date or timestamp naming a real calendar moment (no `2026-02-30`, `24:00`,
`:60` seconds or `+24:00` offsets). Embeddings must be 3072 finite numbers, not all zero.

## Dependencies

| Package | Pin | Use |
|---|---|---|
| `psycopg[binary]` | `3.3.10` | PostgreSQL client (bundles libpq) |
| `httpx` | `0.28.1` | Qdrant REST client |
| `pytest` | `9.2.0` | tests only |

Services: `postgres:18.7` and `qdrant/qdrant:v1.16.3`.

## Tests

From `images/knowledge`:

```sh
python -m pytest tests/test_storage_unit.py tests/test_storage_catalog.py \
  tests/test_storage_wire.py tests/test_storage_behaviour.py tests/test_storage_harness.py
```

Offline, the behaviour suite runs against a loopback HTTP fake of the Qdrant REST subset and an
in-memory catalog; the catalog tests script the psycopg connection. The fake orders equal scores
by point id; tests do not rely on that, because real Qdrant defines no order.

The same behaviour suite also runs against real PostgreSQL and Qdrant, but only against a
disposable CI target, because it drops the knowledge tables and the collection before every
test. Setting either flag below asks for it; then the harness refuses, before any connection,
everything except exactly this environment:

| Variable | Value |
|---|---|
| `KNOWLEDGE_TEST_STORES` | `true` |
| `KNOWLEDGE_TEST_DISPOSABLE` | `true` |
| `PGHOST` / `PGPORT` | `127.0.0.1` / `5432` |
| `PGDATABASE` / `PGUSER` | `knowledge_test` / `knowledge_test` |
| `QDRANT_URL` | `http://127.0.0.1:6333` |
| `PGPASSWORD`, `QDRANT_API_KEY` | random per run, at least 16 printable characters, no spaces |

No other `PG*` variable may be set (`PGHOSTADDR`, `PGSERVICE`, `PGPASSFILE`, `PGOPTIONS`, ...).
Every test connection, the harness's own and each `Store`'s, checks the environment again and
pins libpq to the numeric address `127.0.0.1`. Production configuration is unaffected.
Generate both secrets in a step before the containers start (for example `openssl rand -hex 24`),
start `postgres:18.7` with that user, database and password and `qdrant/qdrant:v1.16.3` with
`QDRANT__SERVICE__API_KEY`, and wait until Qdrant's `/readyz` answers before running the tests.
