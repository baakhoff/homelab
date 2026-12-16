# dbt warehouse models

## Geometry tool telemetry: `ods.geometry_runs`

One row per geometry, CAD, or Blender **tool call** from the lab-mcp container, including submit, status, result, and cancel. `run_id` is the random 16-hex call ID. `job_ref`, when present, is the 16-hex digest prefix computed by lab-mcp to correlate several calls for the same worker job; it is not the worker's job ID. `ok` describes the MCP call, while `state` describes the worker job. A successful status call can report a failed job.

The model depends on `ods.logs` and the structured log emitted by `images/lab-mcp/lab_mcp/app.py` and `geometry.py` (see [the logging contract](../../images/lab-mcp/README.md#what-a-geometry-call-logs)). It keeps these fields only:

| Fields | Type and meaning |
| --- | --- |
| `ts`, `ingested_at` | Source event and ingestion timestamps, with the types used by `ods.logs` |
| `run_id`, `tool` | `String`; validated call ID and allowlisted tool name |
| `ok`, `duration_ms` | `Bool`, `UInt64`; call outcome and elapsed milliseconds |
| `job_ref`, `operation`, `state`, `failure_kind`, `worker_error` | `Nullable(String)`; validated digest or fixed vocabulary |
| `worker_status` | `Nullable(UInt16)`; HTTP status from 100 to 599 |
| `params_bytes`, `input_files`, `input_bytes`, `request_bytes`, `worker_requests`, `report_bytes`, `output_files`, `output_bytes`, `saved_files`, `reused_files` | `Nullable(UInt64)`; counts and byte sizes. A missing or invalid value is null, not zero. |

The worker can return any string matching its short-code pattern. A short string can still be a private name, so **unknown worker error codes are intentionally discarded** (stored as null), even if they match the pattern. The projection retains only the protocol codes in `geometry.py`'s `WORKER_ERRORS`, the same literal allowlist used when lab-mcp emits a log line. The projection does not retain log bodies, arguments, reports, file content or names, raw job IDs, artifact hashes, project identifiers, or error text. Lines missing a valid call ID, outcome, or duration are not projected.

`PREWHERE` checks the namespace, container, and `core.log`'s `{"event": "lab-mcp",` prefix before JSON projection. For a nonempty target, an incremental run considers source rows with `ingested_at >= max(target.ingested_at) - 48 hours`. The lower bound is inclusive, so a newly visible row at the watermark or on the lookback boundary is eligible. This is an ingestion-time filter, not an event-time partition boundary. During an outage the target watermark does not advance; the next run can catch up from there as long as the source rows are still retained. A missing or empty target starts from all retained source rows. An unseen row older than the cutoff is skipped in normal runs, even if still retained; recovering one requires a targeted backfill that uses the same allowlist and ID deduplication.

Each run appends the newest delivery per unseen call ID (by ingestion time, then event time). It checks IDs against the entire archive, not just the lookback: replay of an old call with a fresh ingestion timestamp does not create a row or change the original. This assumes sequential runs, not overlapping writers. Source logs expire after 90 days, while this table has no TTL. Full refresh is disabled to preserve history.

### Schema evolution

This is an append-only table: changing the model's select list or types does not migrate an existing ClickHouse table. For a future column change, coordinate the table migration and model rollout so no warehouse run sees mismatched schemas. Inspect and back up the archive, then use a reviewed in-place migration where possible. Prefer new nullable columns for facts old rows do not have; historical rows do not acquire new measurements automatically. For incompatible changes, migrate existing typed rows to a replacement table and verify its counts and unique IDs before switching. Do not drop or full-refresh the archive to apply a schema change: expired source rows cannot be rebuilt from `ods.logs`. The current model addition needs no migration of existing tables.

### Offline checks

From the repository root, run the synthetic projection checks without a database:

```sh
PYTHONDONTWRITEBYTECODE=1 uv run --offline --no-project --python 3.13 --with jinja2 python -m unittest discover -s pipelines/dbt/checks -v
```

The checks render the model and run it in in-memory SQLite with shims for ClickHouse functions and `PREWHERE`. They compare its allowlists with the Python emitter declarations without importing lab-mcp. `dbt parse` with the project's pinned ClickHouse adapter validates dbt/Jinja registration offline; neither check executes ClickHouse materialization or verifies its native types. Use a loopback-only dummy profile for offline parsing, not the project's default lab profile.

### Unreleased

- Added `ods.geometry_runs`, an append-only operational projection for the geometry MCP tools. No dbt package version bump or migration of an existing table.
