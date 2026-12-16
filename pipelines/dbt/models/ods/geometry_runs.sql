{{ config(materialized='incremental', incremental_strategy='append', full_refresh=false, order_by='(ts, run_id)', partition_by='toYYYYMM(ts)') }}

-- The lab-mcp geometry call log contract (images/lab-mcp/README.md).
-- A call is not a worker job: polling and result reads each have their own run_id.
{% set operations = [
  'geometry_inspect', 'geometry_measure', 'geometry_clearance', 'geometry_collision',
  'geometry_assembly', 'geometry_thickness', 'geometry_printability', 'geometry_compare',
  'geometry_reference', 'cad_evaluate', 'cad_import', 'cad_inspect', 'cad_parameters',
  'cad_section', 'cad_export', 'blender_build', 'blender_inspect', 'blender_render',
  'blender_multiview', 'blender_turntable', 'blender_export'
] %}
{% set tools = operations + ['geometry_submit', 'geometry_status', 'geometry_result', 'geometry_cancel'] %}
{% set counters = [
  ('params_bytes', 'params_bytes'), ('input_files', 'input_files'), ('input_bytes', 'input_bytes'),
  ('request_bytes', 'request_bytes'), ('requests', 'worker_requests'), ('report_bytes', 'report_bytes'),
  ('output_files', 'output_files'), ('output_bytes', 'output_bytes'),
  ('saved_files', 'saved_files'), ('reused_files', 'reused_files')
] %}
{# Nineteen decimal digits always fit UInt64. Never coerce strings, booleans or floats. #}
{% macro uint64(raw) -%}
  case when match({{ raw }}, '^[0-9]{1,19}$') then toUInt64OrNull({{ raw }}) end
{%- endmacro %}
with candidates as (
  select ts, ingested_at, body
  from {{ ref('logs') }}
  prewhere namespace = 'lab-mcp'
    and container = 'lab-mcp'
    {% if is_incremental() %}
    -- Inclusive and anchored to the target, not wall time. An empty target has no cutoff.
    and ingested_at >= coalesce(
      (select subtractHours(maxOrNull(ingested_at), 48) from {{ this }}), ingested_at
    )
    {% endif %}
    -- core.log emits the event first with json.dumps's default separators.
    and startsWith(body, '{"event": "lab-mcp",')
), lines as (
  select
    ts,
    ingested_at,
    JSONExtractString(body, 'tool') as tool,
    JSONExtractRaw(body, 'ok') as ok_json,
    JSONExtractRaw(body, 'ms') as ms_json,
    JSONExtractRaw(body, 'run') as run
  from candidates
  where JSONExtractString(body, 'event') = 'lab-mcp'
    and JSONExtractString(body, 'tool') in ('{{ tools | join("', '") }}')
), fields as (
  select
    ts,
    ingested_at,
    tool,
    ok_json,
    {{ uint64('ms_json') }} as duration_ms,
    JSONExtractString(run, 'run_id') as run_id,
    JSONExtractString(run, 'job_ref') as raw_job_ref,
    JSONExtractString(run, 'operation') as raw_operation,
    JSONExtractString(run, 'state') as raw_state,
    JSONExtractString(run, 'failure_kind') as raw_failure_kind,
    JSONExtractString(run, 'worker_error') as raw_worker_error,
    JSONExtractRaw(run, 'worker_status') as raw_worker_status
    {%- for key, column in counters %},
    {{ uint64("JSONExtractRaw(run, '" ~ key ~ "')") }} as {{ column }}
    {%- endfor %}
  from lines
), ranked as (
  select *, row_number() over (partition by run_id order by ingested_at desc, ts desc) as delivery_rank
  from fields
  where length(run_id) = 16 and match(run_id, '^[0-9a-f]{16}$')
    and ok_json in ('true', 'false')
    and duration_ms is not null
    {% if is_incremental() %}
    -- Replay of an old ID can arrive inside the lookback. Check the entire archive.
    and run_id not in (select run_id from {{ this }})
    {% endif %}
)
select
  run_id,
  ts,
  tool,
  cast(ok_json = 'true' as Bool) as ok,
  coalesce(duration_ms, cast(0 as UInt64)) as duration_ms,
  case when raw_operation in ('{{ operations | join("', '") }}') then raw_operation end as operation,
  case when length(raw_job_ref) = 16 and match(raw_job_ref, '^[0-9a-f]{16}$') then raw_job_ref end as job_ref,
  case when raw_state in ('running', 'succeeded', 'failed', 'timed_out', 'cancelled') then raw_state end as state,
  case when raw_failure_kind in (
    'disabled', 'invalid_input', 'too_large', 'busy', 'admission', 'not_found', 'rejected',
    'timeout', 'unreachable', 'worker_error', 'bad_answer', 'exists', 'workspace_error', 'tool_error'
  ) then raw_failure_kind end as failure_kind,
  case when match(raw_worker_status, '^[1-5][0-9]{2}$') then toUInt16OrNull(raw_worker_status) end as worker_status,
  -- The client's short-code pattern also accepts a private slug or basename.
  -- Match geometry.py's WORKER_ERRORS. Unknown codes are intentionally discarded.
  case when raw_worker_error in (
    'invalid_json', 'invalid_request', 'length_required', 'unknown_operation', 'invalid_params', 'invalid_file_name',
    'invalid_base64', 'not_found', 'method_not_allowed', 'busy', 'request_too_large', 'params_too_large',
    'too_many_files', 'files_too_large', 'result_unavailable', 'insufficient_memory', 'memory_unknown',
    'start_failed', 'shutting_down',
    'invalid_input', 'engine_error', 'engine_unavailable', 'engine_crashed', 'killed', 'memory_limit',
    'invalid_report', 'invalid_output', 'output_too_large', 'internal_error', 'timeout', 'cancelled'
  ) then raw_worker_error end as worker_error,
  {% for key, column in counters -%}
  {{ column }},
  {% endfor -%}
  ingested_at
from ranked
where delivery_rank = 1
