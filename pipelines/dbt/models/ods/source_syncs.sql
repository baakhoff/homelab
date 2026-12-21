{{ config(materialized='table', order_by='(source, account, run_id, try_number)') }}

-- One row per try of an ingest job, from the sync receipts the jobs write
-- beside their records (pipelines/dags/sync_receipts.py, endpoint `sync`):
-- which account, which try of which run, how it ended (`ok`, `partial` -
-- stopped on purpose with work left for the next run - or `failed`), how
-- many records it delivered, and for a failure a kind from a fixed list.
-- Receipts carry no error text and no content. pipelines/freshness.md.
--
-- Rebuilt every run from the receipts that arrived in the last 35 days: the
-- Kafka key (`sync:<run>/<account>/<try>`) is read before any JSON is
-- parsed, and the time range is the raw tables' own sort order.
--
-- A receipt counts only if all of it agrees: the topic and the body name
-- the same source, the key is `sync:` and the id, the id is the run, the
-- account (`-` for none) and the try, the account is one that source has
-- (Telegram's are named, Garmin's is ''), and every field is there with
-- its type as the job sent it - a missing count or try is not read as 0,
-- a count is a whole number of at most 64 bits, kept whole, and
-- `error_kind` is there on every receipt: a string on a failure (one off
-- the fixed list counts as `other`), null on any other. Anything else is
-- left out rather than guessed at. Copies of one try that agree are one
-- row (`copies`); copies that disagree are one row with status `conflict`,
-- which is never taken for a success.
--
-- Times: `finished_at` is the job's clock, `arrived_at` the warehouse's
-- (the first copy's), and `ended_at` the earlier of the two - a try cannot
-- have ended after its receipt arrived, so a job clock running ahead never
-- makes a try look newer than it is. `clock_ahead_s` is by how much the
-- job's clock was ahead (negative is the normal delivery delay).
-- `kafka_partition` and `kafka_offset` are where the first copy sits in the
-- topic: the order the receipts really arrived in, whatever the clocks say.
{% set receipt_sources = [('telegram', '^[a-z0-9._-]{1,64}$'), ('garmin', '^$')] %}
with receipts as (
  {% for s, account_pattern in receipt_sources %}
  select
    '{{ s }}' as source,
    key,
    partition,
    offset,
    toTimeZone(ingested_at, 'UTC') as arrived_at,
    payload,
    JSONExtractRaw(payload, 'record') as record
  from {{ source('raw', s) }}
  prewhere kafka_ts >= now64(3, 'UTC') - interval 35 day and startsWith(key, 'sync:')
  where JSONExtractString(payload, 'endpoint') = 'sync'
    and JSONExtractString(payload, 'source') = '{{ s }}'
    and match(JSONExtractString(payload, 'record', 'account'), '{{ account_pattern }}')
  {% if not loop.last %}union all{% endif %}
  {% endfor %}
),
typed as (
  select
    source,
    partition,
    offset,
    arrived_at,
    JSONExtractString(payload, 'run_id') as run_id,
    JSONExtractString(payload, 'id') as attempt_key,
    JSONExtractString(record, 'account') as account,
    toUInt32(JSONExtractUInt(record, 'try')) as try_number,
    JSONExtractString(record, 'status') as status,
    if(status = 'failed', JSONExtractString(record, 'error_kind'), '') as kind,
    parseDateTime64BestEffortOrNull(JSONExtractString(record, 'started_at'), 3, 'UTC') as started_at,
    parseDateTime64BestEffortOrNull(JSONExtractString(record, 'finished_at'), 3, 'UTC') as finished_at,
    JSONExtractUInt(record, 'records') as records
  from receipts
  -- Types are read from the body as sent: `record` above is re-written,
  -- and that turns 1.0 into 1.
  where JSONType(payload, 'run_id') = 'String' and run_id != ''
    and JSONType(payload, 'id') = 'String'
    and key = concat('sync:', attempt_key)
    and JSONType(payload, 'record', 'receipt') in ('Int64', 'UInt64') and JSONExtractInt(record, 'receipt') = 1
    and JSONType(payload, 'record', 'account') = 'String'
    and JSONType(payload, 'record', 'try') in ('Int64', 'UInt64')
    and JSONExtractInt(record, 'try') between 0 and 4294967295
    and attempt_key = concat(run_id, '/', if(account = '', '-', account), '/', toString(try_number))
    and JSONType(payload, 'record', 'status') = 'String' and status in ('ok', 'partial', 'failed')
    and JSONHas(payload, 'record', 'error_kind')
    and ((status = 'failed' and JSONType(payload, 'record', 'error_kind') = 'String')
         or (status != 'failed' and JSONType(payload, 'record', 'error_kind') = 'Null'))
    and (JSONType(payload, 'record', 'records') = 'UInt64'
         or (JSONType(payload, 'record', 'records') = 'Int64' and JSONExtractInt(record, 'records') >= 0))
    and JSONType(payload, 'record', 'started_at') = 'String' and started_at is not null
    and JSONType(payload, 'record', 'finished_at') = 'String' and finished_at is not null
    and started_at <= finished_at
),
copies as (
  select
    source,
    account,
    run_id,
    try_number,
    any(attempt_key) as any_key,
    uniqExact(status, kind, started_at, finished_at, records) > 1 as conflicting,
    any(status) as any_status,
    any(kind) as any_kind,
    min(started_at) as first_start,
    max(finished_at) as last_finish,
    any(records) as any_records,
    min(arrived_at) as first_arrival,
    min((partition, offset)) as first_copy,
    count() as copy_count
  from typed
  group by source, account, run_id, try_number
)
select
  source,
  account,
  any_key as attempt_key,
  run_id,
  try_number,
  if(conflicting, 'conflict', any_status) as status,
  CAST(if(conflicting or any_status != 'failed', NULL,
          if(any_kind in ('auth', 'rate_limited', 'timeout', 'network', 'delivery', 'other'), any_kind, 'other'))
       AS Nullable(String)) as error_kind,
  assumeNotNull(first_start) as started_at,
  assumeNotNull(last_finish) as finished_at,
  CAST(if(conflicting, NULL, any_records) AS Nullable(UInt64)) as records,
  first_arrival as arrived_at,
  least(assumeNotNull(last_finish), first_arrival) as ended_at,
  dateDiff('second', first_arrival, assumeNotNull(last_finish)) as clock_ahead_s,
  first_copy.1 as kafka_partition,
  first_copy.2 as kafka_offset,
  copy_count as copies
from copies
