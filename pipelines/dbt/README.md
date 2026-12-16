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

The worker can return any string matching its short-code pattern. A short string can still be a private name, so the projection retains only literal recognized worker codes; all others become null. It does not retain log bodies, arguments, reports, file content or names, raw job IDs, artifact hashes, project identifiers, or error text. Lines missing a valid call ID, outcome, or duration are not projected.

The normal warehouse DAG appends the newest delivery per unseen call ID (by ingestion time, then event time). Already stored calls are not changed on replay. It reads the available `ods.logs` window rather than relying on an ingestion watermark, so an unseen call can be picked up at the same or an older timestamp. Run this model regularly: source logs expire after 90 days, while this table has no TTL. Full refresh is disabled. The replay guarantee assumes sequential runs, not overlapping writers; entirely expired input cannot be recovered from `ods.logs`.

From the repository root, run the synthetic projection checks without a database:

```sh
PYTHONDONTWRITEBYTECODE=1 uv run --offline --no-project --python 3.13 --with jinja2 python -m unittest discover -s pipelines/dbt/checks -v
```

The checks render the model and run it in in-memory SQLite with shims for ClickHouse scalar functions. `dbt parse` with the project's pinned ClickHouse adapter validates dbt/Jinja registration offline; neither check executes ClickHouse materialization or verifies its native types. Use a loopback-only dummy profile for offline parsing, not the project's default lab profile.

### Unreleased

- Added `ods.geometry_runs`, an append-only operational projection for the geometry MCP tools. No dbt package version bump or migration of an existing table.
