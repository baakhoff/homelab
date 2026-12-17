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
| `knowledge_documents` | `(source, generation, id)` with title, url, updated_at, fingerprint. |
| `knowledge_passages` | `(source, generation, point)` linking a Qdrant point to its document. |
| Qdrant `knowledge` | Per passage: dense vector `dense` (3072, cosine, on disk, HNSW on disk) and sparse `bm25` (IDF modifier, index on disk); payload `source`, `doc`, `text`, `gens`; keyword index on `source`, integer index on `gens`. |

Point ids are content addresses: a UUID from SHA-256 of (model, source, document id, title,
passage). The same passage under the same title is the same point, so it is never embedded
twice.

## Writing a snapshot

`replace()` takes a per-source advisory lock (a second writer gets `StoreBusy`), allocates a
fresh generation and streams the documents in batches of at most 64 documents or 128 passages.
Per batch it records metadata, reuses points that exist with exactly the expected payload,
embeds only the rest (at most 16 texts per call) and tags every point of the batch with the new
generation. Before publishing it checks that Qdrant holds exactly the expected number of points
for the generation. Publishing flips `active_generation` and drops the other generations in one
PostgreSQL transaction; then points outside the new generation are deleted from Qdrant.

Any failure before the flip (invalid or duplicate document, a document from another source, a
scan or provider exception, a short Qdrant write) leaves the published snapshot untouched and
searchable. A rerun reuses every point already written. If the Qdrant cleanup after the flip
fails, `replace()` raises; the stale points are invisible to search and the next run deletes
them. An empty iterable publishes an empty snapshot: callers must only call `replace()` after a
complete scan.

## Searching

`search()` reads the active generations and the hits' metadata in one repeatable-read
transaction. Qdrant runs a dense and a BM25 prefetch, each filtered to (source, active
generation), fused with RRF (k = 60); a query without word terms uses the dense retriever alone.
Every hit is then checked against PostgreSQL: the point must belong to the active generation of
its source, the payload must name the same source and document, and the point id must match the
passage text. Anything else is dropped.

BM25 terms are Unicode words with case and diacritics folded, 5-letter prefixes of longer words
(so inflected forms meet in any language), CJK bigrams, and identifier-like runs kept whole
(`INV-2024-0042`, `pg_dump`, `v1.16.3`). Term ids are a stable BLAKE2b hash; Qdrant applies IDF.

## Errors and limits

All failures are `StoreError` (`StoreBusy`, `StoreInvalid`) with fixed, content-free messages
and no chained cause. Exceptions from the documents iterable or from `embed` propagate
unchanged. Qdrant responses are capped at 16 MiB and redirects are not followed; PostgreSQL
connections have a 10 s connect timeout and 300 s statement and idle-in-transaction timeouts.
Document text may be up to 16 MiB (it is only hashed), ids follow the HTTP contract, urls must be
safe relative paths or empty, and `updated_at` must be an ISO date or timestamp or empty.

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
  tests/test_storage_wire.py tests/test_storage_behaviour.py
```

Offline, the behaviour suite runs against a loopback HTTP fake of the Qdrant REST subset and an
in-memory catalog; the catalog tests script the psycopg connection. With
`KNOWLEDGE_TEST_STORES=true` the same behaviour suite also runs against real PostgreSQL and
Qdrant. It drops the knowledge tables and the collection before every test, so it refuses any
host but loopback. Use it only with throwaway CI service containers, for example:

```yaml
services:
  postgres:
    image: postgres:18.7
    env: {POSTGRES_USER: knowledge, POSTGRES_DB: knowledge, POSTGRES_PASSWORD: ci-only-not-a-secret}
    ports: ["5432:5432"]
    options: --health-cmd "pg_isready -U knowledge" --health-interval 2s --health-retries 30
  qdrant:
    image: qdrant/qdrant:v1.16.3
    env: {QDRANT__SERVICE__API_KEY: ci-only-not-a-secret}
    ports: ["6333:6333"]
env:
  KNOWLEDGE_TEST_STORES: "true"
  PGHOST: 127.0.0.1
  PGPORT: "5432"
  PGDATABASE: knowledge
  PGUSER: knowledge
  PGPASSWORD: ci-only-not-a-secret
  QDRANT_URL: http://127.0.0.1:6333
  QDRANT_API_KEY: ci-only-not-a-secret
```

Wait for Qdrant before the tests, e.g.
`curl -fsS --retry 30 --retry-connrefused --retry-delay 1 http://127.0.0.1:6333/readyz`.
