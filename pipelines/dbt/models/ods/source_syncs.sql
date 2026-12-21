{{ config(materialized='table', order_by='(source, account, attempt_key)') }}

-- One row per try of an ingest job, from the sync receipts the jobs write
-- beside their records (pipelines/dags/sync_receipts.py, endpoint `sync`):
-- which account, which try of which run, how it ended (`ok`, `partial` -
-- stopped on purpose with work left for the next run - or `failed`), how
-- many records it delivered, and for a failure a kind from a fixed list.
-- Receipts carry no error text and no content. pipelines/freshness.md.
--
-- Rebuilt every run from the receipts that arrived in the last 35 days: the
-- Kafka key (`sync:<run>/<account>/<try>`) is read before any JSON is
-- parsed, and the time range is the raw tables' own sort order, so this
-- stays cheap however large the sources grow. A receipt delivered twice is
-- one row; one of another version, or with a status or account this does
-- not know, is left out rather than guessed at.
--
-- Times: `finished_at` is the job's clock, `arrived_at` the warehouse's,
-- and `ended_at` the earlier of the two - a try cannot have ended after its
-- receipt arrived, so a job clock running ahead never makes a try look
-- newer than it is. `clock_ahead_s` is by how much the job's clock was
-- ahead (negative is the normal delivery delay).
{% set receipt_sources = ['telegram', 'garmin'] %}
with receipts as (
  {% for s in receipt_sources %}
  select
    '{{ s }}' as source,
    JSONExtractString(payload, 'id') as attempt_key,
    JSONExtractString(payload, 'run_id') as run_id,
    JSONExtractRaw(payload, 'record') as record,
    toTimeZone(ingested_at, 'UTC') as arrived_at
  from {{ source('raw', s) }}
  prewhere kafka_ts >= now64(3, 'UTC') - interval 35 day and startsWith(key, 'sync:')
  where JSONExtractString(payload, 'endpoint') = 'sync'
  {% if not loop.last %}union all{% endif %}
  {% endfor %}
),
typed as (
  select
    source,
    attempt_key,
    run_id,
    JSONExtractString(record, 'account') as account,
    JSONExtract(record, 'try', 'Nullable(UInt32)') as try_number,
    JSONExtractString(record, 'status') as status,
    JSONExtractString(record, 'error_kind') as kind,
    parseDateTime64BestEffortOrNull(JSONExtractString(record, 'started_at'), 3, 'UTC') as started_at,
    parseDateTime64BestEffortOrNull(JSONExtractString(record, 'finished_at'), 3, 'UTC') as finished_at,
    JSONExtractUInt(record, 'records') as records,
    arrived_at
  from receipts
  where JSONExtractInt(record, 'receipt') = 1
    and attempt_key != ''
    and status in ('ok', 'partial', 'failed')
    and match(account, '^[a-z0-9._-]{0,64}$')
    and finished_at is not null
  order by arrived_at, attempt_key
  limit 1 by source, attempt_key
)
select
  source,
  account,
  attempt_key,
  run_id,
  try_number,
  status,
  multiIf(
    status != 'failed', NULL,
    kind in ('auth', 'rate_limited', 'timeout', 'network', 'delivery', 'other'), kind,
    'other'
  ) :: Nullable(String) as error_kind,
  started_at,
  assumeNotNull(finished_at) as finished_at,
  records,
  arrived_at,
  least(assumeNotNull(finished_at), arrived_at) as ended_at,
  dateDiff('second', arrived_at, assumeNotNull(finished_at)) as clock_ahead_s
from typed
