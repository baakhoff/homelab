{{ config(materialized='table', order_by='(source, account)') }}
{% set order_tolerance_minutes = 30 %}

-- How fresh each source is, one row per source and account, with each kind
-- of evidence in columns of its own - what lab-mcp's freshness report reads
-- (pipelines/freshness.md):
--
-- - sync: the jobs' own receipts (source_syncs). Tries are put in order by
--   run, then by try number within a run - never by a job's clock alone,
--   which can run slow. A run's place is when its last try ended, over all
--   the source's accounts (`ended_at`: capped at arrival, so a clock
--   running ahead cannot move it forward). One task try reads every
--   account, so the source's newest observed try is the newest run's
--   highest try with any receipt; `in_latest_run` is 1 when the account
--   has a receipt from that very try, and 0 when not - even if an earlier
--   try or run succeeded. The account's newest try says how it stands
--   (`last_status`, `conflict` when its copies disagree), and is that
--   very try whenever `in_latest_run` is 1; `last_success_at` is when the
--   last complete success ended, a separate thing. Only tries with a
--   receipt are seen: a try that sent none at all cannot be told from one
--   that never ran. `order_uncertain` is 1 when the newest run by the
--   clocks is in doubt: another run ended at most
--   {{ order_tolerance_minutes }} minutes (to the millisecond) before it,
--   and its receipts cannot be shown to have arrived before the newest's.
--   Offsets order receipts only within one partition, so receipts in
--   different partitions are never put in order by them. This is judged
--   for the whole source, so it holds for every account, and again for
--   each account's own runs. A receipt delivered long after its run ended
--   is put by its run's time, so it cannot pass for the newest.
-- - data: the newest extraction, the newest event (a message sent, a state
--   changed; anything dated more than 5 minutes ahead of the build is
--   counted in `future_events` and left out), and for Telegram when each
--   account's chats were last listed - all from what arrived in the last
--   7 days, so an account whose newest message is older has no event here.
-- - arrival, for Home Assistant, a stream with no runs: when its newest
--   state reached raw (`raw_arrived_at`), and when the newest state that
--   ods.ha_states took in had reached raw (`model_ingested_at`) - read
--   among states that changed in the last 7 days, the table's own order: a
--   state dated earlier that arrived later is not seen.
-- - build: `built_at` and `build_id` (dbt's invocation id) on every row,
--   and a `warehouse` row of its own. It proves this model was rebuilt
--   then, from what its inputs held; not that those, or any other models,
--   were rebuilt in the same run.
--
-- Every read is bounded by time on its table's own order: receipts by
-- source_syncs' 35 days, the raw topics by 7 days of arrival (Telegram and
-- Garmin read by key before any JSON is parsed), Home Assistant's states by
-- 7 days of change. The work grows with a week's arrivals, never with the
-- history kept. Absent evidence is NULL, never a zero or an old date.
{% set no_time = "CAST(NULL AS Nullable(DateTime64(3, 'UTC')))" %}
{% set no_count = "CAST(NULL AS Nullable(UInt32))" %}
{% set no_records = "CAST(NULL AS Nullable(UInt64))" %}
{% set no_text = "CAST(NULL AS Nullable(String))" %}
{% set no_flag = "CAST(NULL AS Nullable(UInt8))" %}
{% set no_seconds = "CAST(NULL AS Nullable(Int64))" %}
{% set no_sync = no_time ~ ", " ~ no_text ~ ", " ~ no_text ~ ", " ~ no_flag ~ ", " ~ no_flag ~ ", " ~ no_time
   ~ ", " ~ no_records ~ ", " ~ no_count ~ ", " ~ no_count ~ ", " ~ no_count ~ ", " ~ no_count ~ ", " ~ no_seconds %}
with tries as (
  select source, account, run_id, try_number, status, ifNull(error_kind, '') as error_kind,
         ended_at, records, clock_ahead_s, kafka_partition, kafka_offset
  from {{ ref('source_syncs') }}
),
-- Each run's place, for the whole source (scope '*', never an account's
-- name) and for each account on its own: when its last try ended, its
-- highest try, and where its receipts sit in the topic.
runs as (
  select
    source,
    scope,
    run_id,
    max(ended_at) as run_ended_at,
    max(try_number) as run_last_try,
    min(kafka_partition) as low_partition,
    max(kafka_partition) as high_partition,
    max(kafka_offset) as last_offset
  from tries
  array join [account, '*'] as scope
  group by source, scope, run_id
),
newest as (
  select
    source,
    scope,
    n.1 as newest_run,
    n.2 as newest_ended_at,
    n.3 as newest_try,
    n.4 as newest_low,
    n.5 as newest_high,
    n.6 as newest_offset
  from (
    select source, scope,
           argMax((run_id, run_ended_at, run_last_try, low_partition, high_partition, last_offset),
                  (run_ended_at, run_id)) as n
    from runs
    group by source, scope
  )
),
disputes as (
  select
    runs.source as source,
    runs.scope as scope,
    max(runs.run_id != newest.newest_run
        and dateDiff('millisecond', runs.run_ended_at, newest.newest_ended_at)
            <= {{ order_tolerance_minutes }} * 60 * 1000
        and not (runs.low_partition = runs.high_partition and newest.newest_low = newest.newest_high
                 and runs.low_partition = newest.newest_low and runs.last_offset < newest.newest_offset))
      as disputed
  from runs
  inner join newest on newest.source = runs.source and newest.scope = runs.scope
  group by runs.source, runs.scope
),
ordered as (
  select tries.*, (source_runs.run_ended_at, tries.run_id, tries.try_number) as position
  from tries
  inner join (select source, run_id, run_ended_at from runs where scope = '*') as source_runs
    on source_runs.source = tries.source and source_runs.run_id = tries.run_id
),
per_account as (
  select
    ordered.source as source,
    account,
    argMax(ended_at, position) as last_attempt_at,
    argMax(status, position) as last_status,
    argMax(error_kind, position) as last_error_kind,
    countIf(status = 'ok') > 0 as succeeded,
    argMaxIf(ended_at, position, status = 'ok') as success_ended_at,
    argMaxIf(records, position, status = 'ok') as success_records,
    argMaxIf(position, position, status = 'ok') as success_position,
    groupArray((position, status)) as tried,
    max(run_id = source_newest.newest_run and try_number = source_newest.newest_try) as in_latest_run,
    countIf(ended_at >= now64(3, 'UTC') - interval 7 day) as attempts_7d,
    countIf(status = 'failed' and ended_at >= now64(3, 'UTC') - interval 7 day) as failures_7d,
    countIf(status = 'conflict' and ended_at >= now64(3, 'UTC') - interval 7 day) as conflicts_7d,
    greatest(0, maxIf(clock_ahead_s, ended_at >= now64(3, 'UTC') - interval 7 day)) as clock_ahead_s
  from ordered
  inner join (select source, newest_run, newest_try from newest where scope = '*') as source_newest
    on source_newest.source = ordered.source
  group by ordered.source, account
),
evidence as (
  select
    per_account.source as source,
    per_account.account as account,
    CAST(last_attempt_at AS Nullable(DateTime64(3, 'UTC'))) as last_attempt_at,
    CAST(last_status AS Nullable(String)) as last_status,
    CAST(if(last_status = 'failed', last_error_kind, NULL) AS Nullable(String)) as last_error_kind,
    CAST(in_latest_run AS Nullable(UInt8)) as in_latest_run,
    CAST(source_order.disputed or account_order.disputed AS Nullable(UInt8)) as order_uncertain,
    CAST(if(succeeded, success_ended_at, NULL) AS Nullable(DateTime64(3, 'UTC'))) as last_success_at,
    CAST(if(succeeded, success_records, NULL) AS Nullable(UInt64)) as last_success_records,
    CAST(arrayCount(t -> t.2 = 'failed' and (not succeeded or t.1 > success_position), tried)
         AS Nullable(UInt32)) as failures_since_success,
    CAST(attempts_7d AS Nullable(UInt32)) as attempts_7d,
    CAST(failures_7d AS Nullable(UInt32)) as failures_7d,
    CAST(conflicts_7d AS Nullable(UInt32)) as conflicts_7d,
    CAST(clock_ahead_s AS Nullable(Int64)) as clock_ahead_s,
    {{ no_time }} as data_extracted_at,
    {{ no_time }} as data_event_at,
    {{ no_count }} as future_events,
    {{ no_time }} as listed_at,
    {{ no_time }} as raw_arrived_at,
    {{ no_time }} as model_ingested_at
  from per_account
  inner join (select source, disputed from disputes where scope = '*') as source_order
    on source_order.source = per_account.source
  inner join disputes as account_order
    on account_order.source = per_account.source and account_order.scope = per_account.account

  union all

  -- Telegram, per account: messages sent (the event) and read (the
  -- extraction), and the chat listing every run makes - partial evidence
  -- of a run, not of the messages being read.
  select
    'telegram', account, {{ no_sync }},
    CAST(maxOrNull(extracted_at) AS Nullable(DateTime64(3, 'UTC'))),
    CAST(maxIfOrNull(sent_at, endpoint = 'messages' and sent_at <= now64(3, 'UTC') + interval 5 minute)
         AS Nullable(DateTime64(3, 'UTC'))),
    CAST(uniqExactIf(key, endpoint = 'messages' and sent_at > now64(3, 'UTC') + interval 5 minute)
         AS Nullable(UInt32)),
    CAST(maxIfOrNull(extracted_at, endpoint = 'chats') AS Nullable(DateTime64(3, 'UTC'))),
    {{ no_time }}, {{ no_time }}
  from (
    select
      key,
      JSONExtractString(payload, 'endpoint') as endpoint,
      coalesce(nullIf(JSONExtractString(payload, 'record', 'account'), ''), 'main') as account,
      parseDateTime64BestEffortOrNull(JSONExtractString(payload, 'extracted_at'), 3, 'UTC') as extracted_at,
      {{ ts("JSONExtractString(payload, 'record', 'date')") }} as sent_at
    from {{ source('raw', 'telegram') }}
    prewhere kafka_ts >= now64(3, 'UTC') - interval 7 day
      and (startsWith(key, 'messages:') or startsWith(key, 'chats:'))
    where endpoint in ('messages', 'chats') and JSONExtractString(payload, 'source') = 'telegram'
  )
  group by account

  union all

  -- Garmin's records: the extraction only. Their own times are days and
  -- snapshots, not events with an age worth judging. The FIT files'
  -- second-by-second records and the receipts are not read.
  select
    'garmin', '', {{ no_sync }},
    CAST(maxOrNull(parseDateTime64BestEffortOrNull(JSONExtractString(payload, 'extracted_at'), 3, 'UTC'))
         AS Nullable(DateTime64(3, 'UTC'))),
    {{ no_time }}, {{ no_count }}, {{ no_time }}, {{ no_time }}, {{ no_time }}
  from {{ source('raw', 'garmin') }}
  prewhere kafka_ts >= now64(3, 'UTC') - interval 7 day
    and not startsWith(key, 'sync:') and not startsWith(key, 'fit/record:')
  where JSONExtractString(payload, 'endpoint') not in ('fit/record', 'sync')
  having count() > 0

  union all

  -- Home Assistant into raw, by the warehouse's clock.
  select
    'homeassistant', '', {{ no_sync }},
    {{ no_time }}, {{ no_time }}, {{ no_count }}, {{ no_time }},
    CAST(maxOrNull(toTimeZone(ingested_at, 'UTC')) AS Nullable(DateTime64(3, 'UTC'))),
    {{ no_time }}
  from {{ source('raw', 'homeassistant') }}
  prewhere kafka_ts >= now64(3, 'UTC') - interval 7 day
  having count() > 0

  union all

  -- Home Assistant as ods.ha_states has it: changed, and taken in.
  select
    'homeassistant', '', {{ no_sync }},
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
    'warehouse', '', {{ no_sync }},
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
  max(order_uncertain) as order_uncertain,
  max(last_success_at) as last_success_at,
  max(last_success_records) as last_success_records,
  max(failures_since_success) as failures_since_success,
  max(attempts_7d) as attempts_7d,
  max(failures_7d) as failures_7d,
  max(conflicts_7d) as conflicts_7d,
  max(clock_ahead_s) as clock_ahead_s,
  max(data_extracted_at) as data_extracted_at,
  max(data_event_at) as data_event_at,
  max(future_events) as future_events,
  max(listed_at) as listed_at,
  max(raw_arrived_at) as raw_arrived_at,
  max(model_ingested_at) as model_ingested_at
from evidence
group by source, account
