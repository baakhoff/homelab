{{ config(materialized='incremental', incremental_strategy='append', full_refresh=false, order_by='(ts, run_id)', partition_by='toYYYYMM(ts)') }}

-- Every call to a Sculta tool in lab-mcp, and every models_save, which runs
-- Sculta to make the revision it stores: one row per call. lab-mcp logs one
-- JSON line per tool call (images/lab-mcp/lab_mcp/app.py), the collectors
-- carry it to raw.logs, and ods.logs keeps it 90 days. This keeps the runs
-- past that TTL. Run it regularly so log expiry doesn't leave a gap; a full
-- refresh is disabled because older rows can't be rebuilt from the source.
--
-- The line of these tools holds no code, no part, model or file names and
-- no error text: arguments as their lengths, and under "run" the facts of
-- the work (clusters/lab/lab-mcp/README.md, "What goes to the warehouse").
-- So a row says how a call went, never what was modelled.
--
-- run_id is drawn by lab-mcp for each call. A line that reached raw.logs
-- twice is kept once, here and against the rows already in the table.
-- Disabled saves also have a run and are recorded as failures. Earlier
-- lines without a run ID are not recoverable from this projection.
--
-- Sizes, volume and area are in the row's unit (mm unless the call asked
-- for another): compare rows of different units only after converting.
-- They are those of the one part a call exported, previewed, saved or
-- measured; a sculta_eval or sculta_inspect that reported several parts
-- has parts > 1 and no geometry. sculta_process
-- reports only verts, faces, watertight and non_manifold_edges, from the
-- worker's check of the file it wrote.
--
-- failure_kind is the kind of failure lab-mcp named: invalid_input,
-- rejected, script_error, unit_changed, ambiguous_part, not_printable,
-- too_large, timeout, busy, unreachable, worker_error, bad_answer,
-- exists, disabled or tool_error.
with lines as (
  select
    ts,
    JSONExtractString(body, 'tool') as tool,
    JSONExtractBool(body, 'ok') = 1 as ok,
    JSONExtractUInt(body, 'ms') as duration_ms,
    JSONExtractRaw(body, 'run') as run,
    JSONExtractString(run, 'run_id') as run_id,
    sensitive,
    ingested_at
  from {{ ref('logs') }}
  where namespace = 'lab-mcp'
    and container = 'lab-mcp'
    and startsWith(body, '{"event": "lab-mcp"')
    and JSONExtractString(body, 'tool') in (
      'sculta_eval', 'sculta_inspect', 'sculta_preview', 'sculta_export', 'sculta_process', 'sculta_spec',
      'models_save'
    )
  {% if is_incremental() -%}
    and ingested_at > (select max(ingested_at) from {{ this }})
  {%- endif %}
)
select
  run_id,
  ts,
  tool,
  ok,
  duration_ms,
  nullIf(JSONExtractString(run, 'failure_kind'), '') as failure_kind,
  nullIf(JSONExtractString(run, 'unit'), '') as unit,
  nullIf(JSONExtractString(run, 'format'), '') as format,
  nullIf(JSONExtractString(run, 'input_format'), '') as input_format,
  JSONExtractUInt(run, 'code_chars') as code_chars,
  JSONExtractUInt(run, 'input_bytes') as input_bytes,
  JSONExtractUInt(run, 'output_bytes') as output_bytes,
  -- Requests to the worker, its last HTTP status and its own time for all.
  JSONExtractUInt(run, 'requests') as worker_requests,
  if(JSONHas(run, 'worker_status'), JSONExtractUInt(run, 'worker_status'), null) as worker_status,
  JSONExtractFloat(run, 'worker_ms') as worker_ms,
  -- The worker's report on the code: parts, inst() copies, warnings, and
  -- whether every part passed its checks.
  if(JSONHas(run, 'parts'), JSONExtractUInt(run, 'parts'), null) as parts,
  if(JSONHas(run, 'instances'), JSONExtractUInt(run, 'instances'), null) as instances,
  if(JSONHas(run, 'warnings'), JSONExtractUInt(run, 'warnings'), null) as warnings,
  if(JSONHas(run, 'checks_ok'), JSONExtractBool(run, 'checks_ok') = 1, null) as checks_ok,
  if(JSONHas(run, 'verts'), JSONExtractUInt(run, 'verts'), null) as verts,
  if(JSONHas(run, 'faces'), JSONExtractUInt(run, 'faces'), null) as faces,
  if(JSONHas(run, 'watertight'), JSONExtractBool(run, 'watertight') = 1, null) as watertight,
  if(JSONHas(run, 'non_manifold_edges'), JSONExtractUInt(run, 'non_manifold_edges'), null) as non_manifold_edges,
  if(JSONHas(run, 'components'), JSONExtractUInt(run, 'components'), null) as components,
  if(JSONHas(run, 'size_x'), JSONExtractFloat(run, 'size_x'), null) as size_x,
  if(JSONHas(run, 'size_y'), JSONExtractFloat(run, 'size_y'), null) as size_y,
  if(JSONHas(run, 'size_z'), JSONExtractFloat(run, 'size_z'), null) as size_z,
  if(JSONHas(run, 'volume'), JSONExtractFloat(run, 'volume'), null) as volume,
  if(JSONHas(run, 'surface_area'), JSONExtractFloat(run, 'surface_area'), null) as surface_area,
  sensitive,
  ingested_at
from lines
where run_id != ''
{% if is_incremental() -%}
  and run_id not in (select run_id from {{ this }})
{%- endif %}
order by ingested_at desc
limit 1 by run_id
