# pipelines

The data warehouse's code: Airflow DAGs and the dbt project they run.
Airflow (`clusters/lab/airflow/`) pulls this directory from `main` once a
minute, so a merged change is live a minute later.

    dags/
      ingest.py      one DAG per service: snapshot its API into Kafka
      telegram.py    Telegram accounts' private chats, logged in as each
      proton.py      a Proton Mail export, loaded by hand from a packed file
      vk.py          the VK data archive, loaded by hand from a packed file
      google.py      the Google account, four DAGs (google.md)
      garmin.py      the Garmin Connect account, and Garmin's data export (garmin.md)
      steam.py       the Steam account: library, playtime, achievements, friends (steam.md)
      bambu.py       the Bambu Lab account: every print and its filament, the printers (bambu.md)
      immich_sort.py Immich's photos described and given a type by Claude, the useless set aside
      sensitive.py   masks secrets and identity numbers in every record first
      warehouse.py   the dbt project as one DAG, a task per model (Cosmos)
    tools/
      telegram_login.py  the one-time Telegram login, into the Secret
      telegram_media.py  the photos and videos in Telegram chats, for Immich
      proton_pack.py     a Proton Mail export packed into one file for the DAG
      vk_pack.py         the VK data archive packed into one file for the DAG
      vk_media.py        the VK archive's photos and videos that still answer, for Immich
      google_auth.py     the Google consent, run once on the workstation
      google_takeout_pack.py  a Google Takeout export packed into one file for the DAG
      google_takeout_load.sh  the newest Takeout export packed, loaded and cleaned up, in one go
      garmin_login.py    the one-time Garmin login, its tokens into the Secret
      garmin_pack.py     a Garmin data export, FIT files included, packed into one file for the DAG
      steam_key.py       the Steam Web API key and account, checked, into the Secret
      bambu_login.py     the Bambu Lab login, its token into the Secret, every three months
    telegram.md      what Telegram sends, its setup and renewal
    proton.md        loading a Proton Mail export, and cleaning up after
    vk.md            loading the VK data archive
    google.md        what Google sends, its consent and renewal
    garmin.md        what Garmin sends, its login and renewal, loading its export
    steam.md         what Steam sends, its key and the privacy setting it needs
    bambu.md         what Bambu Lab sends, its login and renewal
    sensitive.md     what is masked before data reaches the warehouse, and how
    tests/           pipeline tests; see Testing below
    .airflowignore   keeps Airflow's search for DAG files to dags/
    dbt/
      README.md      geometry telemetry contract, retention and offline checks
      models/ods/    raw parsed into typed tables, one system at a time
      models/ads/    joins and aggregates across systems
      models/dm/     the tables questions and dashboards read
      macros/        the snapshot, timestamp and OTLP helpers the models share
    google.md        Google: what is copied, setup, renewing

## Testing

Run from the repository root. To include the loopback Immich test (`requests`)
and the image test (`Pillow`), use the full offline gate with cached dependencies:

```sh
uv run --offline --no-project --python 3.13 --with pytest --with requests --with pillow \
  python -B -m pytest -q -p no:cacheprovider -rs pipelines/tests
```

With `--with pytest` alone, the suite skips those two optional tests. The
other Telegram deadline tests still run without `requests`.

## The flow

    service API --ingest_<source>--> Kafka raw.<source> --> ClickHouse raw.<source>
    Home Assistant, Alloy ---------> Kafka raw.<source> --> ClickHouse raw.<source>
                                                                  |
                                                     warehouse:  ods -> ads -> dm

`raw` is the record of what arrived: the payload exactly as produced, never
edited. dbt transforms it into the layers above. Some incremental models
retain history beyond their immediate source's TTL and cannot be rebuilt
from that source alone.

## The models

| Layer | Models |
|---|---|
| `ods` | `firefly_accounts`, `firefly_transactions` (one row per split), `firefly_budgets`, `firefly_categories`, `vikunja_tasks`, `vikunja_projects`, `mealie_recipes`, `mealie_mealplans`, `mealie_shopping_items`, `paperless_documents`, `paperless_tags`, `paperless_correspondents`, `paperless_document_types`, `sparkyfitness_food_entries`, `sparkyfitness_exercise`, `sparkyfitness_measurements`, `sparkyfitness_water`, `sparkyfitness_sleep`, `dawarich_points`, `dawarich_visits`, `dawarich_places`, `outline_documents`, `outline_collections`, `immich_usage`, `immich_users`, `immich_photos`, `immich_assets`, `immich_sort_runs`, `plex_libraries`, `plex_plays`, `telegram_chats`, `telegram_messages`, `proton_messages`, `proton_attachments`, `vk_messages`, `vk_conversations`, `vk_audio`, `vk_items`, `google_gmail_messages`, `google_gmail_bodies`, `google_fit_daily`, `google_fit_sessions`, `google_keep_notes`, `google_chat_messages`, `google_pay_transactions`, `google_maps_places`, `google_saved_items`, `google_takeout_records`, `google_calendars`, `google_calendar_events`, `google_contacts`, `google_contact_groups`, `google_tasks`, `google_drive_files`, `google_activity`, `google_chrome_history`, `garmin_daily`, `garmin_sleep`, `garmin_activities`, `garmin_weigh_ins`, `garmin_fit_sessions`, `garmin_fit_records`, `garmin_records`, `garmin_firmware_history`, `steam_games`, `steam_playtime_daily`, `steam_achievements`, `steam_friends`, `steam_records`, `bambu_prints`, `bambu_print_filaments`, `bambu_printers`, `karakeep_bookmarks`, `karakeep_highlights`, `karakeep_tags`, `bmm_profiles`, `bmm_accounts`, `bmm_post_targets`, `bmm_audit`, `bmm_tokens`, `forgejo_repos`, `forgejo_commits`, `searxng_searches`, `sculta_runs`, `geometry_runs`, `ha_states`, `logs`, `k8s_events`, `manyfold_models`, `manyfold_model_files`, `manyfold_creators`, `manyfold_collections` |
| `ads` | `finance_daily`, `ha_numeric_hourly`, `ha_activity_daily`, `logs_hourly`, `k8s_events_daily`, `tasks_daily`, `documents_daily`, `meals_daily`, `nutrition_daily`, `location_daily`, `telegram_daily`, `google_daily`, `people`, `chat_media` |
| `dm` | `finance_monthly`, `home_sensors_daily`, `cluster_daily`, `household_daily` |

Seven patterns cover the sources:

- **API snapshots** (Firefly, Vikunja, Mealie, Paperless, SparkyFitness,
  Dawarich's visits and places, Outline's documents, Immich's counts per
  account, Plex's libraries and plays, Manyfold's models, Forgejo's repositories and commits, Steam's library and friends, Bambu Lab's printers, Google's Calendar,
  Contacts, Tasks and Drive) - `snapshot_records()` returns the newest
  run's records, so a record deleted at the source disappears from `ods`
  too. These models are tables, rebuilt every run.
- **API windows** (Dawarich's points) - each run sends only the last week,
  because the whole history is millions of points. `ods.dawarich_points` is
  incremental and keeps each point as first seen, so a point deleted at
  the source stays.
- **Messages sent once** (Telegram, Proton Mail) - each message is sent
  when it is new and again when edited (Telegram) or exported again (Proton
  Mail), and `ods.telegram_messages` and `ods.proton_messages` keep every
  message's newest copy across all runs. Rebuilt every run; a message deleted at the
  source stays.
- **Changes** (Gmail, Google's activity exports) - the DAG sends only what
  is new or changed, and a tombstone for what was deleted, because a full
  snapshot would be far too large. `accumulated_records()` returns the newest
  version of every record ever sent, minus the deleted ones. Tables, rebuilt
  every run.
- **Whole lists, kept** (Bambu Lab's prints) - each run sends
  the whole list, and `accumulated_records()` keeps every record's newest
  copy across runs, so a print deleted in the app stays.
- **Days** (Garmin) - each run sends the last few days again, and the
  history once, a day's record under the day. `accumulated_records()`
  keeps each day's newest copy. The FIT recordings from Garmin's export are
  millions of rows, so `ods.garmin_fit_records` is incremental, like the
  points.
- **Streams** (Home Assistant, logs, Kubernetes events) - incremental: each
  run appends what arrived since the last. `ods.searxng_searches` and
  `ods.sculta_runs` read their lines out of `ods.logs` and keep them past
  its 90 days. `ods.sculta_runs` keeps one row per Sculta tool call or
  `models_save`, including a disabled save, deduplicated by `run_id`. It
  stores units, formats, sizes and checks, never the code or any name
  (`clusters/lab/lab-mcp/README.md`). Its `full_refresh: false` keeps dbt
  from replacing the archive on `--full-refresh`. If the table is lost or
  dropped, runs that have expired from `ods.logs` cannot be rebuilt from
  it; recover them from a warehouse backup that contains the archive.
  [`ods.geometry_runs`](dbt/README.md#geometry-tool-telemetry-odsgeometry_runs)
  also keeps one row per call, with operational metadata only. Its incremental
  source window starts 48 hours before its stored ingestion watermark; it
  deduplicates against the entire archive. See the model guide for backfills,
  schema changes, and offline checks.

Money stays in its own currency everywhere: nothing sums dinars and euros
into one number (`dm.household_daily` carries a currency -> amount map).

## Working on it locally

dbt runs against any ClickHouse; the profile takes everything from the
environment:

```bash
cd pipelines/dbt
python -m venv .venv && .venv/bin/pip install dbt-core==1.12.5 dbt-clickhouse==1.10.3
CLICKHOUSE_HOST=localhost CLICKHOUSE_USER=default CLICKHOUSE_PASSWORD= \
  DBT_PROFILES_DIR=. .venv/bin/dbt build
```

Against the lab's ClickHouse, port-forward it first
(`kubectl -n data port-forward svc/clickhouse 8123`) and use the `dbt`
user's password.

The rendered documentation - lineage, SQL, columns - is at
<https://dbt.lab.baakhoff.com>, regenerated from `main` hourly
(`clusters/lab/airflow/dbt-docs.yaml`). A model's `description` and its
columns' descriptions in a `schema.yml` are what fill it in.

## Adding things

- **A model**: a `.sql` file in the right layer. It is a task in the
  `warehouse` DAG on the next parse.
- **An API endpoint**: one entry in its source's `endpoints` in
  `dags/ingest.py`, and an `ods` model reading it with
  `snapshot_records('<source>', '<endpoint>')`.
- **A source**: a block in `SOURCES` in `dags/ingest.py`, its word in
  `SOURCES` in `clusters/lab/data/clickhouse-schema.yaml`, a table in
  `dbt/models/sources.yml`, and NetworkPolicy doors on both sides
  (`clusters/lab/airflow/README.md`).
- **A source kept private**: the same, from the private Flux source
  (`clusters/lab/private/README.md`). Its `sources.json` and its models are
  mounted at `/opt/airflow/extra`, where `dags/ingest.py` and dbt read them;
  its sources are declared under a dbt source of their own, which
  `snapshot_records(table, endpoint, source_name)` takes as its third
  argument. dbt reaches them through `dbt/extra`, a link to the mount; the
  warehouse DAG fingerprints them, so a changed model there renews Cosmos's
  cached task list like a change here. Airflow's own search for DAG files
  skips `dbt/` (`.airflowignore`): through the link it would meet the
  mount's hidden folder twice, take it for a loop and parse nothing.
