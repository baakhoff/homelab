# Retrieval evaluation

Compare two ranked document runs against the same hand-labelled questions. The evaluator and lexical baselines are offline Python 3.13 standard-library scripts. They do not load the service, use credentials or call a network. This harness is part of the initial knowledge service release (0.1.0), not a deployable component.

## Inputs and output

Files contain one JSON object per line, encoded as UTF-8. Blank lines are not allowed, even at the end; a newline terminating the last record is fine. The field names below are exact; extra fields, duplicate JSON keys and duplicate records are rejected.

| File | One line |
| --- | --- |
| Labels | `{"qid":"q-01","language":"en","relevant":[{"source":"paperless","id":"ZX-407"}]}` |
| Ranked run | `{"qid":"q-01","latency_ms":14.2,"hits":[{"source":"paperless","id":"ZX-407"}]}` |
| Questions (baseline or collector only) | `{"qid":"q-01","query":"Where are the ZX-407 washers?"}` |
| Corpus (baseline only) | `{"source":"paperless","id":"ZX-407","title":"Stock card","text":"The kit includes two brass washers."}` |

Use opaque question IDs, not words copied from a question. Both `qid` and document `id` accept 1–128 ASCII letters, digits, dots, underscores or hyphens. Relevance and hits identify documents by the exact, case-sensitive `(source, id)` pair: identical IDs in different sources do not collide. Sources are `outline`, `paperless`, `karakeep` and `vikunja`. Language labels are case-sensitive tags such as `en`, `ru` and `sr-Latn`; use a consistent tag per query language (not document language). Every question must have at least one distinct relevant document. An empty ranked hit list is a valid miss. A run must have exactly one row per labelled `qid`, no extras, no repeated documents within a row, and finite nonnegative latency in milliseconds. Hit order is the ranking. Questions are stripped and must contain 1–512 Unicode code points after trimming.

`evaluate.py LABELS BASELINE CANDIDATE [--k 5]` reports query count, macro-averaged quality and latency percentiles for each run overall and by language. For positive K, recall@K divides relevant hits in the first K ranks by all labelled relevant documents; hit-rate@K is the fraction of queries with any relevant hit; MRR@K uses the reciprocal of the first relevant rank (zero on a miss); binary nDCG@K discounts relevant hits by `1/log2(rank+1)` and divides by the ideal ranking at the same K. Latency p50/p95 use the nearest-rank rule (`ceil(p × n)` on sorted samples) over all queries including misses, independent of K. Use the same collection limit at least as large as K across both runs; short rankings are scored as supplied.

All deltas are candidate minus baseline. `regressions` lists a paired query when any quality metric fell, even if another metric improved. Latency appears in the aggregate deltas, not the per-query regression list. A quality regression is not a CLI error; input errors exit 2 without an output report. The report contains no query text, document IDs, passages or URLs. Given the same input data it is deterministic; collecting new timings will change latency values.

## Offline smoke run

The bundled files are hand-authored synthetic material only. They cover English, Russian, Serbian in both scripts, Kazakh, two cross-language questions, an exact-ID source collision, Russian inflection and multi-document relevance. They are pipeline checks, not estimates of service or model quality.

From this directory, use a writable scratch directory (the example uses `$TMPDIR`; set it first if unset):

```sh
python3.13 -B baseline.py synthetic/corpus.jsonl synthetic/questions.jsonl --mode words > "$TMPDIR/kb-words.jsonl"
python3.13 -B baseline.py synthetic/corpus.jsonl synthetic/questions.jsonl --mode trigrams > "$TMPDIR/kb-trigrams.jsonl"
python3.13 -B evaluate.py synthetic/labels.jsonl "$TMPDIR/kb-words.jsonl" "$TMPDIR/kb-trigrams.jsonl" --k 5
```

Use these baselines only for synthetic smoke checks, not real corpora: short or numeric IDs can match ordinary query tokens and take precedence over relevance. Both modes prefer literal identifier tokens, then matches after stripping trailing periods, then lexical matches. Each group ranks by cosine overlap of binary feature sets over ID, title and body. They use Unicode normalization and case folding; the modes use either whole words or word-internal character trigrams (including word boundaries). Zero-overlap documents without an identifier match are omitted; remaining ties break by `(source, id)`. Neither mode translates or uses an embedding model. Baseline timings cover scoring and ranking against the prepared in-memory index, not file reads or indexing. They are not comparable to service round-trip timings.

From the repo root the local test command is:

```sh
uv run --offline --no-project --python 3.13 --with pytest python -B -m pytest -p no:cacheprovider images/knowledge/tests/test_evaluation*.py
```

## Optional operator collection (not part of the offline run)

Only run `collect.py` after the operator has verified the dedicated provider guardrail, completed the service's activation checks and approved the queries and sources for inference. Assemble and label the benchmark locally before collection. Use the same question file, approved source subset and hit limit for both endpoints, with relevant documents only from that subset. Keep questions, labels and output captures in owner-only storage; even result identifiers can be sensitive. Do not commit captures from a real service.

Establish a trusted loopback-only tunnel to the API. Verify the tunnel destination before entering the service bearer in the hidden terminal prompt. Use a fresh private output directory, and retain files only from successful invocations. For example, if that tunnel listens on port 18080 and the approved subset is Outline and Paperless:

```sh
python3.13 -B collect.py questions.jsonl --allow-live --port 18080 --endpoint search --sources outline paperless --limit 10 > search.jsonl
python3.13 -B collect.py questions.jsonl --allow-live --port 18080 --endpoint retrieve --sources outline paperless --limit 10 > retrieve.jsonl
python3.13 -B evaluate.py labels.jsonl search.jsonl retrieve.jsonl --k 5
```

The collector does not open a tunnel or provision a token. It sends one sequential POST per question (at most 200 per invocation), only to the selected endpoint on IPv4 loopback, without redirect following, retries or proxy discovery. `--allow-live` and a nonempty approved source selection are required. Collection caps each socket operation at 30 seconds or the time remaining in a 60-second per-question deadline, whichever is shorter. This covers connecting, sending and receiving, even if the response arrives in small pieces. Responses are capped at 256 KiB and checked before accepting a result within the deadline. Any failure closes the connection and aborts the run without printing partial rows; closing the connection does not guarantee cancellation of server-side work or charges. The collector records measured round-trip time to consume the response body. It discards scores, titles, excerpts, links and timestamps after validating the response shape. If multiple passages are from the same document, only the first occurrence counts and remaining document ranks compact; it does not fetch beyond the service's hit limit to fill those slots.

The runner validates the wire contract against synthetic loopback responses in tests. It does not validate production readiness, relevance, provider retention or live latency. To compare service latency, keep the snapshot and conditions stable and repeat with endpoint order reversed to check for cache or load effects.
