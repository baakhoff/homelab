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
            in_latest_run=1, last_success_at="2026-12-21 15:25:00.000", last_success_records=12,
            failures_since_success=0, attempts_7d=168, failures_7d=0, clock_ahead_s=0,
            data_extracted_at="2026-12-21 15:20:01.000", data_event_at="2026-12-21 15:19:00.000",
            future_events=0, listed_at="2026-12-21 15:20:01.000",
            raw_arrived_at="2026-12-21 15:25:00.000"),
        ("garmin", ""): row(
            "garmin", last_attempt_at="2026-12-21 12:50:00.000", last_status="ok", in_latest_run=1,
            last_success_at="2026-12-21 12:50:00.000", last_success_records=80,
            failures_since_success=0, attempts_7d=28, failures_7d=0, clock_ahead_s=0,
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
    assert "last success 2026-12-21 15:25:00Z (35m ago)" in main
    assert "newest event 2026-12-21 15:19:00Z (41m ago)" in main
    assert "newest extraction 2026-12-21 15:20:01Z (39m ago)" in main
    garmin = block(text, "garmin")
    assert garmin.startswith("garmin: sync OK, warehouse OK")
    assert "every 6 hours at :35 (job ingest_garmin)" in garmin
    ha = block(text, "homeassistant")
    assert ha.startswith("homeassistant: arrival OK, warehouse OK")
    assert "no sync receipts: a stream" in ha
    assert "UNKNOWN" not in text and "warning" not in text


def test_a_stale_failing_account_shows_when_it_last_worked_and_why_it_fails():
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(
        last_attempt_at="2026-12-21 15:21:00.000", last_status="failed", last_error_kind="auth",
        last_success_at="2026-12-18 09:31:00.000", failures_since_success=78, attempts_7d=168,
        failures_7d=78, data_extracted_at="2026-12-18 09:20:00.000",
        data_event_at="2026-12-18 09:15:00.000")})))
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync STALE, warehouse OK")
    assert "last success 2026-12-18 09:31:00Z (3d 6h 29m ago)" in main
    assert "last try 2026-12-21 15:21:00Z failed (auth)" in main
    assert "78 failed tries since the last success" in main
    assert "last 7 days: 168 tries, 78 failed" in main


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


def test_a_partial_try_is_progress_with_work_left():
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(last_status="partial")})))
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync OK")
    assert "partial: work left for the next run" in main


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
        last_attempt_at=None, last_status=None, in_latest_run=None, last_success_at=None,
        last_success_records=None, failures_since_success=None, attempts_7d=None, failures_7d=None,
        clock_ahead_s=None)})))
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync UNKNOWN, warehouse OK")
    assert "no sync receipts in the last 35 days" in main
    assert "chats last listed 2026-12-21 15:20:01Z" in main and "not proof" in main


def test_tries_without_any_success_are_failing():
    text, _ = run(reply(*healthy_rows({("garmin", ""): dict(
        last_status="failed", last_error_kind="rate_limited", last_success_at=None,
        last_success_records=None, failures_since_success=4)})))
    assert block(text, "garmin").startswith("garmin: sync FAILING, warehouse OK")
    assert "no success in the last 35 days" in block(text, "garmin")


def test_sources_missing_from_the_build_are_unknown():
    text, _ = run(reply(row("warehouse")))
    assert "warehouse: OK" in text
    for source in ("telegram", "garmin", "homeassistant"):
        assert f"{source}: UNKNOWN - nothing about it in the newest build" in text
    assert "sync OK" not in text and "arrival OK" not in text


@pytest.mark.parametrize("error", [
    ToolError("ClickHouse refused the query: Code: 60. DB::Exception: Unknown table "
              "expression identifier 'ods.source_freshness'.\nmore"),
    ToolError("the warehouse has no password set on the server yet, so it cannot be used."),
    RuntimeError("connection reset"),
])
def test_a_failed_query_is_unknown_never_ok(error):
    text, _ = run(error=error)
    assert "OK" not in text
    for name in ("warehouse", "telegram", "garmin", "homeassistant"):
        assert f"{name}: UNKNOWN" in text
    reason = text.splitlines()[1]
    assert len(reason) <= 240 and "\n" not in reason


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


def test_a_malformed_value_makes_that_row_unknown_not_fresh():
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(last_success_at="soon")})))
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync UNKNOWN")
    assert "malformed" in main
    assert block(text, "garmin").startswith("garmin: sync OK")


def test_conflicting_rows_for_one_account_are_unknown():
    rows = healthy_rows()
    text, _ = run(reply(*rows, rows[1]))
    assert block(text, "telegram/main").startswith("telegram/main: sync UNKNOWN")


def test_order_of_rows_does_not_matter():
    rows = healthy_rows()
    assert run(reply(*rows))[0] == run(reply(*reversed(rows)))[0]


def test_clock_skew_and_future_events_are_warnings():
    text, _ = run(reply(*healthy_rows({("garmin", ""): dict(clock_ahead_s=3900, future_events=2)})))
    garmin = block(text, "garmin")
    assert "warning" in garmin
    assert "job's clock was ahead of the warehouse's by up to 1h 5m" in garmin
    assert "2 events dated in the future" in garmin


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


def test_an_account_missing_from_the_newest_run_and_an_idle_one():
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(
        in_latest_run=0, data_event_at="2026-12-11 08:00:00.000")})))
    main = block(text, "telegram/main")
    assert "not in the newest run" in main
    assert "idle" in main and "not a stale sync" in main


def test_a_filter_keeps_the_warehouse_line():
    text, _ = run(source="garmin")
    assert "warehouse: OK" in text and "garmin: sync OK" in text
    assert "telegram/" not in text and "homeassistant" not in text


def test_homeassistant_quiet_stream_is_flagged_with_a_stated_guess():
    text, _ = run(reply(*healthy_rows({("homeassistant", ""): dict(raw_arrived_at="2026-12-21 11:00:00.000")})),
                  source="homeassistant")
    ha = block(text, "homeassistant")
    assert ha.startswith("homeassistant: arrival STALE")
    assert "a guess, not a schedule" in ha


def test_counts_arrive_as_strings_too():
    # JSONCompact quotes 64-bit integers by default.
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(
        failures_since_success="3", attempts_7d="168", failures_7d="3", last_status="failed",
        last_error_kind="timeout")})))
    assert "3 failed tries since the last success" in block(text, "telegram/main")


def test_error_text_never_appears_even_if_a_row_carried_it():
    text, _ = run(reply(*healthy_rows({("telegram", "main"): dict(
        last_status="failed", last_error_kind=SECRET_TEXT)})))
    assert SECRET_TEXT not in text
    assert "failed (other)" in block(text, "telegram/main")
