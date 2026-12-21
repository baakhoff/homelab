"""The freshness report, read from replies shaped like ClickHouse's JSONCompact."""

import asyncio

import pytest

from lab_mcp import freshness
from lab_mcp.core import ToolError

AS_OF = "2026-12-21 16:00:00.000"
BUILT = "2026-12-21 15:47:12.000"
SECRET_TEXT = "synthetic-private-text-4242"


def row(source, account="", **values):
    base = dict.fromkeys(freshness.COLUMNS)
    base.update(built_at=BUILT, build_id="00000000-0000-4000-8000-000000000000")
    base.update(values)
    base.update(source=source, account=account)
    return [base[c] for c in freshness.COLUMNS]


def changed(values, **changes):
    base = dict(zip(freshness.COLUMNS, values))
    base.update(changes)
    return [base[c] for c in freshness.COLUMNS]


def reply(*rows, columns=None):
    names = list(columns or freshness.COLUMNS)
    return {"meta": [{"name": n, "type": "String"} for n in names], "data": [list(r) for r in rows],
            "rows": len(rows)}


def healthy_rows(overrides=None):
    rows = {
        ("warehouse", ""): row("warehouse"),
        ("telegram", "main"): row(
            "telegram", "main", last_attempt_at="2026-12-21 15:25:00.000", last_status="ok",
            in_latest_run=1, order_uncertain=0, last_success_at="2026-12-21 15:25:00.000",
            last_success_records=12, failures_since_success=0, attempts_7d=168, failures_7d=0,
            conflicts_7d=0, clock_ahead_s=0,
            data_extracted_at="2026-12-21 15:20:01.000", data_event_at="2026-12-21 15:19:00.000",
            future_events=0, listed_at="2026-12-21 15:20:01.000",
            raw_arrived_at="2026-12-21 15:25:00.000"),
        ("garmin", ""): row(
            "garmin", last_attempt_at="2026-12-21 12:50:00.000", last_status="ok", in_latest_run=1,
            order_uncertain=0, last_success_at="2026-12-21 12:50:00.000", last_success_records=80,
            failures_since_success=0, attempts_7d=28, failures_7d=0, conflicts_7d=0, clock_ahead_s=0,
            data_extracted_at="2026-12-21 12:35:01.000", data_event_at="2026-12-21 00:00:00.000",
            future_events=0, raw_arrived_at="2026-12-21 12:50:00.000"),
        ("homeassistant", ""): row(
            "homeassistant", raw_arrived_at="2026-12-21 15:58:00.000",
            model_ingested_at="2026-12-21 15:46:00.000", data_event_at="2026-12-21 15:57:59.000",
            future_events=0),
    }
    for key, values in (overrides or {}).items():
        if values is None:
            rows.pop(key)
        else:
            rows[key] = changed(rows[key], **values)
    return list(rows.values())


def run(table=None, source="", now=None, error=None):
    seen = []

    async def clickhouse(sql):
        seen.append(sql)
        if sql == freshness.NOW_QUERY:
            return now if now is not None else reply([AS_OF], columns=["toString(now64(3, 'UTC'))"])
        if error is not None:
            raise error
        return table if table is not None else reply(*healthy_rows())

    return asyncio.run(freshness.report(clickhouse, source)), seen


def block(text, name):
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith(f"{name}:")), None)
    assert start is not None, f"no line for {name} in:\n{text}"
    end = next((i for i in range(start + 1, len(lines)) if not lines[i].startswith(" ")), len(lines))
    return "\n".join(lines[start:end])


def test_fixed_queries_only_and_the_source_never_reaches_sql():
    _, seen = run(source="telegram")
    assert seen == [freshness.NOW_QUERY, freshness.QUERY]
    assert "telegram'" not in freshness.QUERY.split("WHERE", 1)[1].split("IN", 1)[0]


@pytest.mark.parametrize("source", ["raw.telegram", "telegram' OR 1=1 --", "TELEGRAM", "logs", None, 3])
def test_an_unknown_source_is_refused_before_any_query(source):
    seen = []

    async def clickhouse(sql):
        seen.append(sql)
        return reply()

    with pytest.raises(ToolError, match="telegram, garmin, homeassistant, warehouse"):
        asyncio.run(freshness.report(clickhouse, source))
    assert seen == []


def test_healthy_sources_report_cadence_age_and_both_kinds_of_success():
    text, _ = run()
    assert text.startswith("Freshness as of 2026-12-21 16:00:00Z (warehouse clock, UTC).")
    assert "warehouse: OK" in text
    assert "hourly at :45" in block(text, "warehouse") and "12m ago" in block(text, "warehouse")
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync OK, warehouse OK")
    assert "expected hourly at :20 (job ingest_telegram)" in main
    assert "latest observed try 2026-12-21 15:25:00Z (35m ago): ok" in main
    assert "last observed complete success 2026-12-21 15:25:00Z (35m ago), 12 records: OK" in main
    assert "newest event 2026-12-21 15:19:00Z (41m ago)" in main
    assert "newest extraction 2026-12-21 15:20:01Z (39m ago)" in main
    garmin = block(text, "garmin")
    assert garmin.startswith("garmin: sync OK, warehouse OK")
    assert "every 6 hours at :35 (job ingest_garmin)" in garmin
    ha = block(text, "homeassistant")
    assert ha.startswith("homeassistant: raw arrival OK, ODS arrival OK, warehouse OK")
    assert "no sync receipts: a stream" in ha
    assert "raw arrival 2026-12-21 15:58:00Z (2m ago)" in ha
    assert "ODS arrival 2026-12-21 15:46:00Z (14m ago)" in ha
    assert "UNKNOWN" not in text and "warning" not in text


def test_a_failing_account_leads_with_the_failure_and_ages_its_last_success_apart():
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(
        last_attempt_at="2026-12-21 15:21:00.000", last_status="failed", last_error_kind="auth",
        last_success_at="2026-12-18 09:31:00.000", failures_since_success=78, attempts_7d=168,
        failures_7d=78, data_extracted_at="2026-12-18 09:20:00.000",
        data_event_at="2026-12-18 09:15:00.000")})))
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync FAILING, warehouse OK")
    assert "last observed complete success 2026-12-18 09:31:00Z (3d 6h 29m ago), 12 records: STALE" in main
    assert "latest observed try 2026-12-21 15:21:00Z (39m ago): failed (auth)" in main
    assert "78 failed tries since the last success" in main
    assert "last 7 days: 168 tries, 78 failed" in main
    assert "idle" not in main


@pytest.mark.parametrize("success, health", [
    ("2026-12-21 14:00:00.000", "OK"),      # 2h: one slot plus the task's own hour
    ("2026-12-21 13:30:00.000", "LATE"),
    ("2026-12-21 13:00:00.000", "LATE"),
    ("2026-12-21 12:59:00.000", "STALE"),
])
def test_thresholds_follow_the_cadence(success, health):
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(
        last_attempt_at=success, last_success_at=success)})))
    assert block(text, "telegram/main").startswith(f"telegram/main: sync {health},")


def test_no_try_for_too_long_is_stale_whatever_the_last_one_said():
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(
        last_attempt_at="2026-12-18 09:31:00.000", last_status="failed", last_error_kind="timeout",
        last_success_at="2026-12-18 09:20:00.000")})))
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync STALE")
    assert "latest observed try 2026-12-18 09:31:00Z (3d 6h 29m ago): failed (timeout)" in main


def test_a_partial_try_is_progress_with_work_left():
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(last_status="partial")})))
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync PARTIAL")
    assert "partial: work left for the next run" in main


# A success 73 minutes ago, then what the newest try said: the headline is
# the newest evidence, and the success's age is a line of its own.
@pytest.mark.parametrize("newest, health, says", [
    (dict(last_status="ok"), "OK", "latest observed try 2026-12-21 15:40:00Z (20m ago): ok"),
    (dict(last_status="failed", last_error_kind="network"), "FAILING", "failed (network)"),
    (dict(last_status="partial"), "PARTIAL", "partial: work left for the next run"),
    (dict(last_status="conflict"), "UNKNOWN", "its receipts disagree"),
    (dict(last_status="ok", in_latest_run=0), "UNKNOWN",
     "no receipt from the newest observed try of ingest_telegram"),
    (dict(last_status="ok", order_uncertain=1), "UNKNOWN", "which try came last is not certain"),
])
def test_the_newest_try_leads_and_the_last_success_is_aged_apart(newest, health, says):
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(
        last_attempt_at="2026-12-21 15:40:00.000", last_success_at="2026-12-21 14:47:00.000", **newest)})))
    main = block(text, "telegram/main")
    assert main.startswith(f"telegram/main: sync {health}, warehouse OK")
    assert says in main
    assert "last observed complete success 2026-12-21 14:47:00Z (1h 13m ago), 12 records: OK" in main


def test_a_missing_receipt_names_no_cause():
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(in_latest_run=0)})))
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync UNKNOWN")
    assert "stopped, removed, still running or not delivered - not known which" in main
    assert "FAILING" not in main


def test_a_first_partial_try_is_partial_not_failing():
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(
        last_status="partial", last_success_at=None, last_success_records=None)})))
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync PARTIAL")
    assert "no complete success observed in the last 35 days" in main


def test_a_success_with_no_new_records_is_ok():
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(last_success_records=0)})))
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync OK")
    assert "(35m ago), 0 records: OK" in main


@pytest.mark.parametrize("column", ["order_uncertain", "in_latest_run"])
def test_receipts_without_their_order_flags_are_not_judged(column):
    text, _ = run(reply(*healthy_rows({("telegram", "main"): {column: None}})))
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync UNKNOWN") and f"{column} is missing" in main


def test_a_stale_build_limits_what_can_be_seen_and_ages_count_to_now():
    old = "2026-12-21 11:00:00.000"
    rows = [changed(r, built_at=old) for r in healthy_rows(
        {("telegram", "main"): dict(last_attempt_at="2026-12-21 10:25:00.000",
                                    last_success_at="2026-12-21 10:25:00.000")})]
    text, _ = run(reply(*rows))
    assert block(text, "warehouse").startswith("warehouse: STALE")
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync STALE, warehouse STALE")
    assert "evidence only up to the build of 2026-12-21 11:00:00Z" in main


def test_no_receipts_is_unknown_with_the_listing_as_partial_evidence():
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(
        last_attempt_at=None, last_status=None, in_latest_run=None, order_uncertain=None,
        last_success_at=None, last_success_records=None, failures_since_success=None, attempts_7d=None,
        failures_7d=None, conflicts_7d=None, clock_ahead_s=None)})))
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync UNKNOWN, warehouse OK")
    assert "no sync receipts in the last 35 days" in main
    assert "chats last listed 2026-12-21 15:20:01Z" in main and "not proof" in main


def test_tries_without_any_success_are_failing():
    text, _ = run(reply(*healthy_rows({("garmin", ""): dict(
        last_status="failed", last_error_kind="rate_limited", last_success_at=None,
        last_success_records=None, failures_since_success=4)})))
    assert block(text, "garmin").startswith("garmin: sync FAILING, warehouse OK")
    assert "no complete success observed in the last 35 days" in block(text, "garmin")


def test_sources_missing_from_the_build_are_unknown():
    text, _ = run(reply(row("warehouse")))
    assert "warehouse: OK" in text
    for source in ("telegram", "garmin", "homeassistant"):
        assert f"{source}: UNKNOWN - nothing about it in the newest build" in text
    assert "sync OK" not in text and "arrival OK" not in text


@pytest.mark.parametrize("error, reason", [
    (ToolError(f"ClickHouse refused the query: {SECRET_TEXT} Code: 60. DB::Exception: Unknown table "
               "expression identifier 'ods.source_freshness'.\nmore"),
     "The evidence could not be read: ClickHouse refused the query (its reply is not shown)."),
    (ToolError("the warehouse has no password set on the server yet, so it cannot be used."),
     "The evidence could not be read: the warehouse has no password set on the server yet, "
     "so it cannot be used."),
    (ToolError(SECRET_TEXT), "The evidence could not be read: the warehouse refused (its reply is not shown)."),
    (RuntimeError(SECRET_TEXT),
     "The evidence could not be read: the warehouse could not be reached (RuntimeError)."),
])
def test_a_failed_query_is_unknown_never_ok_and_shows_no_reply_text(error, reason):
    text, _ = run(error=error)
    assert "OK" not in text
    for name in ("warehouse", "telegram", "garmin", "homeassistant"):
        assert f"{name}: UNKNOWN" in text
    assert text.splitlines()[1] == reason
    assert SECRET_TEXT not in text and "Code: 60" not in text and "Unknown table" not in text


def test_without_the_warehouse_clock_nothing_is_judged():
    text, seen = run(now={"meta": [{"name": "result"}], "data": [["not a time"]], "rows": 1})
    assert "OK" not in text and "UNKNOWN" in text
    assert seen == [freshness.NOW_QUERY]


@pytest.mark.parametrize("table", [
    reply(*healthy_rows(), columns=[*freshness.COLUMNS[:-1], "other"]),
    {"meta": [{"name": "result"}], "data": [["<html>"]], "rows": 1},  # _clickhouse's non-JSON fallback
    {"data": []},
    reply([1, 2, 3]),
])
def test_a_malformed_reply_is_unknown(table):
    text, _ = run(table)
    assert "OK" not in text and "UNKNOWN" in text
    assert "<html>" not in text


def test_a_malformed_value_makes_that_row_unknown_not_fresh():
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(last_success_at="soon")})))
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync UNKNOWN")
    assert "malformed" in main
    assert block(text, "garmin").startswith("garmin: sync OK")


def test_an_unknown_status_is_unknown_not_fresh():
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(last_status="done")})))
    assert block(text, "telegram/main").startswith("telegram/main: sync UNKNOWN")


def test_conflicting_rows_for_one_account_are_unknown():
    rows = healthy_rows()
    text, _ = run(reply(*rows, rows[1]))
    assert block(text, "telegram/main").startswith("telegram/main: sync UNKNOWN")


def test_order_of_rows_does_not_matter():
    rows = healthy_rows()
    assert run(reply(*rows))[0] == run(reply(*reversed(rows)))[0]


def test_clock_skew_disagreeing_receipts_and_future_events_are_warnings():
    text, _ = run(reply(*healthy_rows({("garmin", ""): dict(clock_ahead_s=3900, future_events=2,
                                                            conflicts_7d=1)})))
    garmin = block(text, "garmin")
    assert "warning" in garmin
    assert "job's clock was ahead of the warehouse's by up to 1h 5m" in garmin
    assert "2 events dated in the future" in garmin
    assert "1 try with receipts that disagree in the last 7 days" in garmin


def test_timestamps_ahead_of_the_warehouse_clock_are_not_trusted():
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(last_success_at="2026-12-21 18:00:00.000")})))
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync UNKNOWN")
    assert "ahead of the warehouse clock" in main


def test_a_build_ahead_of_the_clock_is_unknown():
    rows = [changed(r, built_at="2026-12-21 17:00:00.000") for r in healthy_rows()]
    text, _ = run(reply(*rows))
    assert block(text, "warehouse").startswith("warehouse: UNKNOWN")
    assert "sync OK" not in text


def test_an_account_missing_from_the_newest_run_is_unknown():
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(in_latest_run=0)})))
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync UNKNOWN")
    assert "no receipt from the newest observed try" in main
    # A try that sent no receipt at all is not seen: nothing promises it is.
    assert "a try that sent no receipt at all is not seen" in text


@pytest.mark.parametrize("event, says", [
    ("2026-12-18 08:00:00.000", "idle - no new events for 3d 8h, not a stale sync"),
    (None, "no new event in the records of the last 7 days: idle, not a stale sync"),
])
def test_an_idle_account_with_a_fresh_sync_is_idle_not_stale(event, says):
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(data_event_at=event)})))
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync OK") and says in main


def test_the_build_stamp_proves_only_this_models_build():
    text, _ = run()
    assert "not that the models it reads, or any others, were rebuilt in the same run" in block(text, "warehouse")


def test_a_filter_keeps_the_warehouse_line():
    text, _ = run(source="garmin")
    assert "warehouse: OK" in text and "garmin: sync OK" in text
    assert "telegram/" not in text and "homeassistant" not in text


def test_homeassistant_quiet_stream_is_flagged_with_a_stated_guess():
    text, _ = run(reply(*healthy_rows({("homeassistant", ""): dict(raw_arrived_at="2026-12-21 11:00:00.000")})),
                  source="homeassistant")
    ha = block(text, "homeassistant")
    assert ha.startswith("homeassistant: raw arrival STALE, ODS arrival OK")
    assert "a guess, not a schedule" in ha


@pytest.mark.parametrize("ods, health", [
    (None, "UNKNOWN"), ("2026-12-21 13:00:00.000", "STALE"), ("2026-12-21 15:00:00.000", "LATE")])
def test_homeassistant_ods_arrival_is_judged_apart_from_raw(ods, health):
    text, _ = run(reply(*healthy_rows({("homeassistant", ""): dict(model_ingested_at=ods)})),
                  source="homeassistant")
    ha = block(text, "homeassistant")
    assert ha.startswith(f"homeassistant: raw arrival OK, ODS arrival {health}, warehouse OK")
    assert "among states that changed in the last 7 days" in ha


def test_counts_arrive_as_strings_too():
    # JSONCompact quotes 64-bit integers by default.
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(
        failures_since_success="3", attempts_7d="168", failures_7d="3", last_status="failed",
        last_error_kind="timeout")})))
    assert "3 failed tries since the last success" in block(text, "telegram/main")


@pytest.mark.parametrize("records, says", [
    ("0", "0 records: OK"),
    ("4294967296", "4294967296 records: OK"),
    ("18446744073709551615", "18446744073709551615 records: OK"),
])
def test_record_counts_keep_their_full_width(records, says):
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(last_success_records=records)})))
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync OK") and says in main


@pytest.mark.parametrize("records", ["18446744073709551616", "-1", "1.5", True, 1.5])
def test_a_count_outside_its_width_is_malformed_not_cut(records):
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(last_success_records=records)})))
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync UNKNOWN") and "malformed" in main


def test_error_text_never_appears_even_if_a_row_carried_it():
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(
        last_status="failed", last_error_kind=SECRET_TEXT)})))
    assert SECRET_TEXT not in text
    assert "failed (other)" in block(text, "telegram/main")
