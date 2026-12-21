# Freshness

Whether each source actually synced, and whether the warehouse actually
rebuilt - kept apart from how old the newest row is. A chat nobody wrote in
for a week is idle, not broken; a job that stopped running leaves the same
newest row as one that ran and found nothing. So the newest row decides
nothing here.

Covered: Telegram per account and Garmin (sync receipts), Home Assistant
(arrival; a stream has no runs), and the dbt build. Other sources are not
covered yet.

## The evidence

| Kind | Where it comes from | Column(s) in `ods.source_freshness` |
|---|---|---|
| sync | the job's own receipt for each try, below | `last_attempt_at`, `last_status`, `last_error_kind`, `in_latest_run`, `last_success_at`, `last_success_records`, `failures_since_success`, `attempts_7d`, `failures_7d`, `clock_ahead_s` |
| data | the source's own records | `data_extracted_at` (read), `data_event_at` (sent or changed), `future_events`, and for Telegram `listed_at` (chats listed) |
| arrival | Home Assistant into `raw`, by the warehouse's clock | `raw_arrived_at`, `model_ingested_at` |
| build | the build that made the table | `built_at`, `build_id` on every row, and a row with `source = 'warehouse'` |

### Sync receipts

`pipelines/dags/sync_receipts.py`. After each account's records are
delivered (Telegram), or however the run ends (Garmin), the job sends one
small record to its own topic with the usual envelope, endpoint `sync`, key
`sync:<run_id>/<account or ->/<try or ->`:

```json
{"receipt": 1, "account": "main", "try": 1, "status": "ok",
 "started_at": "...", "finished_at": "...", "records": 12, "error_kind": null}
```

- `status`: `ok` (finished), `partial` (Telegram's 40-minute budget ran out,
  chats left for the next run), `failed`.
- `error_kind`: from the exception's class, never its text: `auth` (the
  session or login is no longer accepted), `rate_limited`, `timeout`,
  `network`, `delivery`, `other`.
- `records`: what the try handed to Kafka. An `ok` or `partial` Telegram
  receipt goes out only after the account's records were flushed; an `ok`
  Garmin receipt only after the last flush and the saved login.
- No message text, names, chat ids, or error messages: nothing to mask, and
  the sensitive flags are set, all clear.

Telemetry never decides how a run ends: sending and flushing a receipt
cannot raise, its delivery errors are counted apart from the data's, and a
receipt that is not delivered is simply missing. Receipts go out on the
job's own producer to its one-partition topic, so one still queued when the
data is flushed means the data is stuck too. Telegram's photos task sends
none: it runs whatever the sync did, so it proves nothing about it.

`ods.source_syncs` is one row per try from the last 35 days of receipts
(the Kafka key is read before any JSON; the range follows the raw tables'
own order). A duplicate is one row; an unknown version, status or account is
left out. `ended_at` is the earlier of the job's `finished_at` and the
warehouse's `arrived_at`: a job clock running ahead cannot make a try look
newer.

### The build

`ods.source_freshness` is rebuilt by every warehouse run after the models it
reads (`source_syncs`, `telegram_messages`, `telegram_chats`,
`garmin_records`, `ha_states`). If any of them fails, `built_at` stops
moving. That proves those models were rebuilt, not that every other model
was.

## The report

lab-mcp's `freshness.py`, `report(clickhouse, source="")`: two fixed queries
(the warehouse clock, then `ods.source_freshness` with a fixed column list,
200 rows at most). `source` is `telegram`, `garmin`, `homeassistant`,
`warehouse` or empty; nothing else reaches SQL. Times are UTC, and ages count
to the warehouse's clock now.

| Health | Meaning |
|---|---|
| OK | last `ok` try within one interval plus an hour (a try may take that long) |
| LATE | within two intervals plus an hour |
| STALE | older; for Home Assistant, no arrival in 2 hours (30 minutes is OK) - a guess, not a schedule |
| FAILING | receipts, but no `ok` try in 35 days |
| UNKNOWN | not proved: no receipts in 35 days, the table or a value missing or malformed, a time ahead of the clock, conflicting rows, a query refused |

Intervals: Telegram hourly at :20, Garmin every 6 hours at :35, the warehouse
hourly at :45. `pipelines/dbt/checks/test_source_freshness.py` checks them
against the job files. Each line also gives the newest event and extraction
and says `idle` when the sync is OK but nothing new happened for a day or
more. Warnings: a job clock more than 2 minutes ahead, events dated in the
future. When the build is not OK, each line says its evidence stops at that
build.

## Limits

- No receipts before this is deployed: Telegram and Garmin show UNKNOWN until
  their first run after it, with Telegram's chat listing as partial evidence.
  Scheduler log lines are not used: they say a run was mentioned, not that it
  synced.
- A try that is killed (time limit, out of memory, a lost pod) sends no
  receipt. It shows as the last success growing old, not as a failure kind.
- `ods.garmin_records` keeps every Garmin endpoint but the FIT records, so it
  now has `sync` rows too; `source_freshness` leaves them out.
- Home Assistant arrivals and states are read 7 days back: a longer silence
  shows as no arrival in 7 days.

## Tests

```sh
# receipts, from the repository's root
uv run --offline --no-project --python 3.13 --with pytest python -B -m pytest -q -p no:cacheprovider -rs pipelines/tests
# the models on ClickHouse itself (chdb) and the report reading them
uv run --offline --no-project --python 3.11 --with chdb --with jinja2 python -B -m unittest pipelines/dbt/checks/test_source_freshness.py
```

Without chdb the engine tests are skipped and say so; chdb has no wheel for
Python 3.13 in the local cache, hence 3.11.
