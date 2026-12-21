{{ config(materialized='table', order_by='(source, account)') }}

-- How fresh each source is, one row per source and account, with each kind
-- of evidence in columns of its own - what lab-mcp's freshness report reads
-- (pipelines/freshness.md):
--
-- - sync: the jobs' own receipts (source_syncs) - when a try last ended,
--   how, and when one last finished (`ok`). Only this says a job ran: the
--   newest row cannot tell a quiet chat from a sync that stopped.
-- - data: the newest extraction, the newest event (a message sent, a state
--   changed; anything dated more than 5 minutes ahead of the build is
--   counted in `future_events` and left out), and for Telegram when each
--   account's chats were last listed.
-- - arrival, for Home Assistant, a stream with no runs: when its newest
--   state reached raw and the newest that ods.ha_states has taken in.
-- - build: `built_at` and `build_id` (dbt's invocation id) on every row,
--   and a `warehouse` row of its own. Being rebuilt is the proof the
--   warehouse ran: this model comes after every model it reads, so if one
--   of those fails, `built_at` stops moving. It says nothing of models it
--   does not read.
--
-- Every scan is bounded: receipts by source_syncs' 35 days, arrivals and
-- Home Assistant's states by 7 days on their tables' own order; the
-- Telegram and Garmin models are read a few small columns at a time.
-- Absent evidence is NULL, never a zero or an old date.
{% set no_time = "CAST(NULL AS Nullable(DateTime64(3, 'UTC')))" %}
{% set no_count = "CAST(NULL AS Nullable(UInt32))" %}
{% set no_text = "CAST(NULL AS Nullable(String))" %}
{% set no_flag = "CAST(NULL AS Nullable(UInt8))" %}
{% set no_seconds = "CAST(NULL AS Nullable(Int64))" %}
with tries as (
  select source, account, attempt_key, run_id, status, ifNull(error_kind, '') as error_kind,
         ended_at, records, clock_ahead_s
  from {{ ref('source_syncs') }}
),
newest_runs as (
  select source, argMax(run_id, (ended_at, attempt_key)) as run_id
  from tries
  group by source
),
per_account as (
  select
    source,
    account,
    max(ended_at) as last_attempt_at,
    argMax(status, (ended_at, attempt_key)) as last_status,
    argMax(error_kind, (ended_at, attempt_key)) as last_error_kind,
    max((source, run_id) in (select source, run_id from newest_runs)) as in_latest_run,
    maxIfOrNull(ended_at, status = 'ok') as last_success_at,
    argMaxIf(records, (ended_at, attempt_key), status = 'ok') as success_records,
    groupArray((ended_at, status)) as tried,
    countIf(ended_at >= now64(3, 'UTC') - interval 7 day) as attempts_7d,
    countIf(status = 'failed' and ended_at >= now64(3, 'UTC') - interval 7 day) as failures_7d,
    greatest(0, maxIf(clock_ahead_s, ended_at >= now64(3, 'UTC') - interval 7 day)) as clock_ahead_s
  from tries
  group by source, account
),
evidence as (
  select
    source,
    account,
    CAST(last_attempt_at AS Nullable(DateTime64(3, 'UTC'))) as last_attempt_at,
    CAST(last_status AS Nullable(String)) as last_status,
    CAST(if(last_status = 'failed', last_error_kind, NULL) AS Nullable(String)) as last_error_kind,
    CAST(in_latest_run AS Nullable(UInt8)) as in_latest_run,
    CAST(last_success_at AS Nullable(DateTime64(3, 'UTC'))) as last_success_at,
    CAST(if(last_success_at is null, NULL, success_records) AS Nullable(UInt32)) as last_success_records,
    CAST(arrayCount(t -> t.2 = 'failed' and t.1 > ifNull(last_success_at, toDateTime64(0, 3, 'UTC')), tried)
         AS Nullable(UInt32)) as failures_since_success,
    CAST(attempts_7d AS Nullable(UInt32)) as attempts_7d,
    CAST(failures_7d AS Nullable(UInt32)) as failures_7d,
    CAST(clock_ahead_s AS Nullable(Int64)) as clock_ahead_s,
    {{ no_time }} as data_extracted_at,
    {{ no_time }} as data_event_at,
    {{ no_count }} as future_events,
    {{ no_time }} as listed_at,
    {{ no_time }} as raw_arrived_at,
    {{ no_time }} as model_ingested_at
  from per_account

  union all

  -- Telegram's messages, per account: sent (the event) and read (the extraction).
  select
    'telegram', account,
    {{ no_time }}, {{ no_text }}, {{ no_text }}, {{ no_flag }}, {{ no_time }}, {{ no_count }},
    {{ no_count }}, {{ no_count }}, {{ no_count }}, {{ no_seconds }},
    CAST(maxOrNull(extracted_at) AS Nullable(DateTime64(3, 'UTC'))),
    CAST(maxIfOrNull(sent_at, sent_at <= now64(3, 'UTC') + interval 5 minute) AS Nullable(DateTime64(3, 'UTC'))),
    CAST(countIf(sent_at > now64(3, 'UTC') + interval 5 minute) AS Nullable(UInt32)),
    {{ no_time }}, {{ no_time }}, {{ no_time }}
  from {{ ref('telegram_messages') }}
  group by account

  union all

  -- Telegram's chats are listed every run: partial evidence of a run, not
  -- of the messages being read.
  select
    'telegram', account,
    {{ no_time }}, {{ no_text }}, {{ no_text }}, {{ no_flag }}, {{ no_time }}, {{ no_count }},
    {{ no_count }}, {{ no_count }}, {{ no_count }}, {{ no_seconds }},
    CAST(maxOrNull(extracted_at) AS Nullable(DateTime64(3, 'UTC'))),
    {{ no_time }}, {{ no_count }},
    CAST(maxOrNull(extracted_at) AS Nullable(DateTime64(3, 'UTC'))),
    {{ no_time }}, {{ no_time }}
  from {{ ref('telegram_chats') }}
  group by account

  union all

  -- Garmin's records: the extraction only. Their own times are days and
  -- snapshots, not events with an age worth judging. garmin_records takes
  -- every endpoint but the FIT records, so the receipts are left out here.
  select
    'garmin', '',
    {{ no_time }}, {{ no_text }}, {{ no_text }}, {{ no_flag }}, {{ no_time }}, {{ no_count }},
    {{ no_count }}, {{ no_count }}, {{ no_count }}, {{ no_seconds }},
    CAST(maxOrNull(extracted_at) AS Nullable(DateTime64(3, 'UTC'))),
    {{ no_time }}, {{ no_count }}, {{ no_time }}, {{ no_time }}, {{ no_time }}
  from {{ ref('garmin_records') }}
  where endpoint != 'sync'
  having count() > 0

  union all

  -- Home Assistant into raw, by the warehouse's clock.
  select
    'homeassistant', '',
    {{ no_time }}, {{ no_text }}, {{ no_text }}, {{ no_flag }}, {{ no_time }}, {{ no_count }},
    {{ no_count }}, {{ no_count }}, {{ no_count }}, {{ no_seconds }},
    {{ no_time }}, {{ no_time }}, {{ no_count }}, {{ no_time }},
    CAST(maxOrNull(toTimeZone(ingested_at, 'UTC')) AS Nullable(DateTime64(3, 'UTC'))),
    {{ no_time }}
  from {{ source('raw', 'homeassistant') }}
  prewhere kafka_ts >= now64(3, 'UTC') - interval 7 day
  having count() > 0

  union all

  -- Home Assistant as ods.ha_states has it: taken in, and changed.
  select
    'homeassistant', '',
    {{ no_time }}, {{ no_text }}, {{ no_text }}, {{ no_flag }}, {{ no_time }}, {{ no_count }},
    {{ no_count }}, {{ no_count }}, {{ no_count }}, {{ no_seconds }},
    {{ no_time }},
    CAST(maxIfOrNull(toTimeZone(last_updated, 'UTC'), last_updated <= now64(3, 'UTC') + interval 5 minute)
         AS Nullable(DateTime64(3, 'UTC'))),
    CAST(countIf(last_updated > now64(3, 'UTC') + interval 5 minute) AS Nullable(UInt32)),
    {{ no_time }}, {{ no_time }},
    CAST(maxOrNull(toTimeZone(ingested_at, 'UTC')) AS Nullable(DateTime64(3, 'UTC')))
  from {{ ref('ha_states') }}
  where last_updated >= now64(3, 'UTC') - interval 7 day
  having count() > 0

  union all

  -- The build itself.
  select
    'warehouse', '',
    {{ no_time }}, {{ no_text }}, {{ no_text }}, {{ no_flag }}, {{ no_time }}, {{ no_count }},
    {{ no_count }}, {{ no_count }}, {{ no_count }}, {{ no_seconds }},
    {{ no_time }}, {{ no_time }}, {{ no_count }}, {{ no_time }}, {{ no_time }}, {{ no_time }}
)
select
  source,
  account,
  now64(3, 'UTC') as built_at,
  '{{ invocation_id }}' as build_id,
  max(last_attempt_at) as last_attempt_at,
  max(last_status) as last_status,
  max(last_error_kind) as last_error_kind,
  max(in_latest_run) as in_latest_run,
  max(last_success_at) as last_success_at,
  max(last_success_records) as last_success_records,
  max(failures_since_success) as failures_since_success,
  max(attempts_7d) as attempts_7d,
  max(failures_7d) as failures_7d,
  max(clock_ahead_s) as clock_ahead_s,
  max(data_extracted_at) as data_extracted_at,
  max(data_event_at) as data_event_at,
  max(future_events) as future_events,
  max(listed_at) as listed_at,
  max(raw_arrived_at) as raw_arrived_at,
  max(model_ingested_at) as model_ingested_at
from evidence
group by source, account
