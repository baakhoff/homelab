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
| sync | the job's own receipt for each try, below | `last_attempt_at`, `last_status`, `last_error_kind`, `in_latest_run`, `order_uncertain`, `last_success_at`, `last_success_records`, `failures_since_success`, `attempts_7d`, `failures_7d`, `conflicts_7d`, `clock_ahead_s` |
| data | the source's own records that arrived in the last 7 days | `data_extracted_at` (read), `data_event_at` (sent or changed), `future_events`, and for Telegram `listed_at` (chats listed) |
| arrival | Home Assistant, by the warehouse's clock | `raw_arrived_at` (into raw), `model_ingested_at` (the newest state `ods.ha_states` took in) |
| build | the build that made the table | `built_at`, `build_id` on every row, and a row with `source = 'warehouse'` |

### Sync receipts

`pipelines/dags/sync_receipts.py`. After each account's records are
delivered (Telegram), or however the run ends (Garmin), the job sends one
small record to its own topic with the usual envelope, endpoint `sync`, key
`sync:<run_id>/<account or ->/<try>`:

```json
{"receipt": 1, "account": "main", "try": 1, "status": "ok",
 "started_at": "...", "finished_at": "...", "records": 12, "error_kind": null}
```

- `status`: `ok` (finished), `partial` (Telegram's 40-minute budget ran out,
  chats left for the next run), `failed`.
- `error_kind`: from the exception's class, never its text: `auth` (the
  session or login is no longer accepted), `rate_limited`, `timeout`,
  `network`, `delivery`, `other`. A saved state that cannot be read is a
  `failed` try too, and the task still fails.
- `records`: what the try handed to Kafka. An `ok` or `partial` Telegram
  receipt goes out only after the account's records were flushed; an `ok`
  Garmin receipt only after the last flush and the saved login.
- No message text, names, chat ids, or error messages: nothing to mask, and
  the sensitive flags are set, all clear.

Telemetry never decides how a run ends: sending and flushing a receipt
cannot raise, its delivery errors are counted apart from the data's, and a
receipt that is not delivered is simply missing. Telegram gives each account
a producer of its own, so a receipt still queued never counts against the
next account's records; Garmin has one account and sends its receipt last.
Where no producer could be built, or the records were not confirmed, there
is no receipt. A try whose try number the job cannot tell sends none either:
every such try of a run would share one key. Telegram's photos task sends
none: it runs whatever the sync did, so it proves nothing about it.

`ods.source_syncs` is one row per try from the last 35 days of receipts
(the Kafka key is read before any JSON; the range follows the raw tables'
own order). A receipt counts only if all of it agrees: the topic and the
body name the same source, the key is `sync:` and the id, the id is the
run, the account and the try, the account is one that source has, and every
field is there with its type - a missing count or try is not read as 0.
Anything else is left out. Copies of one try that agree are one row; copies
that disagree are one row with status `conflict`, never a success.
`ended_at` is the earlier of the job's `finished_at` and the warehouse's
`arrived_at`: a job clock running ahead cannot make a try look newer.

### Which try is the newest

Tries are ordered by run - when the run's last try ended - then by try
number within the run, so a retry on a slow clock still comes after the try
it retried, and a receipt delivered hours late is placed by its run's time.
When the runs' clocks and the order their receipts arrived in name
different newest runs less than 30 minutes apart, `order_uncertain` is 1
and the report does not judge the account.

### The build

`ods.source_freshness` is rebuilt by every warehouse run after the models it
reads (`source_syncs`, `ha_states`). `built_at` proves this model was rebuilt
then, from what its inputs held; not that those, or any other models, were
rebuilt in the same run.

Every read is bounded by time on its table's own order: receipts 35 days
back, the raw topics 7 days of arrival (Telegram and Garmin by key before any
JSON is parsed), Home Assistant's states 7 days of change. The work grows
with a week's arrivals, not with the history kept: about a week of Telegram
messages is parsed each hourly build.

## The report

lab-mcp's `freshness.py`, `report(clickhouse, source="")`: two fixed queries
(the warehouse clock, then `ods.source_freshness` with a fixed column list,
200 rows at most). `source` is `telegram`, `garmin`, `homeassistant`,
`warehouse` or empty; nothing else reaches SQL. Times are UTC, and ages count
to the warehouse's clock now. When a query fails the reason is one of a few
fixed sentences: no text of the warehouse's reply is shown.

Each sync line leads with the newest try, then gives the last complete
success and its age on a line of its own:

| Health | Meaning |
|---|---|
| OK | the newest try was `ok`, within one interval plus an hour (a try may take that long) |
| PARTIAL | the newest try was `partial`: progress, with work left for the next run |
| FAILING | the newest try failed |
| LATE | no try within one interval plus an hour, but within two |
| STALE | no try for longer; for Home Assistant, no arrival in 2 hours (30 minutes is OK) - a guess, not a schedule |
| UNKNOWN | not proved: no receipt from the newest run (stopped, removed, still running or not delivered - not known which), receipts that disagree or whose order is in doubt, no receipts in 35 days, the table or a value missing or malformed, a time ahead of the clock, conflicting rows, a query refused |

The last complete success is judged on its own line by the same intervals
(OK, LATE, STALE). A success with no new records is a success.

Intervals: Telegram hourly at :20, Garmin every 6 hours at :35, the warehouse
hourly at :45. `pipelines/dbt/checks/test_source_freshness.py` checks them
against the job files. Each line also gives the newest event and extraction
and says `idle` when the sync is OK but nothing new happened for a day or
more, or nothing in the 7 days read. Home Assistant gets two healths: raw
arrival, and ODS arrival - how far behind the build that read it the newest
state `ods.ha_states` took in was. Warnings: a job clock more than 2 minutes
ahead, receipts that disagree, events dated in the future. When the build is
not OK, each line says its evidence stops at that build.

## Limits

- No receipts before this is deployed: Telegram and Garmin show UNKNOWN until
  their first run after it, with Telegram's chat listing as partial evidence.
  Scheduler log lines are not used: they say a run was mentioned, not that it
  synced.
- A try that is killed (time limit, out of memory, a lost pod) sends no
  receipt. It shows as no receipt from the newest run, then as the tries
  growing old - never as a failure kind.
- An account with nothing in 35 days of receipts and 7 days of data is not
  listed; the source then shows as missing from the build.
- ODS arrival is read among states that changed in the last 7 days: a state
  dated earlier that arrived later is not seen.

## Tests

```sh
# receipts, from the repository's root
uv run --offline --no-project --python 3.13 --with pytest --with requests --with pillow python -B -m pytest -q -p no:cacheprovider -rs pipelines/tests
# the models on ClickHouse itself (chdb) and the report reading them
uv run --offline --no-project --python 3.11 --with chdb --with jinja2 python -B -m unittest pipelines/dbt/checks/test_source_freshness.py
```

Without chdb the engine tests are skipped and say so; chdb has no wheel for
Python 3.13 in the local cache, hence 3.11.
