"""Freshness: whether each source synced, and whether the warehouse rebuilt.

Reads ods.source_freshness (pipelines/dbt/models/ods/source_freshness.sql),
which keeps each kind of evidence apart: the ingest jobs' own sync receipts,
the newest data (event and extraction), Home Assistant's arrival, and the
build that made the table. pipelines/freshness.md explains them.

The judgement is made here, against the warehouse's own clock, from fixed
queries only: the caller picks a source from a fixed list, never SQL.
Anything not proved is UNKNOWN - a failed or odd reply, a missing row, a
malformed value, a time ahead of the clock - and never OK. The newest row
alone decides nothing: a quiet chat is idle, not stale, and a job that
stopped is stale however recent its last data.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from .core import ToolError

SOURCES = ("telegram", "garmin", "homeassistant", "warehouse")
# Per job: its id, its schedule exactly as in the job's file (a check in
# pipelines/dbt/checks compares them), seconds between runs, in words.
SCHEDULES = {
    "telegram": ("ingest_telegram", "20 * * * *", 3600, "hourly at :20"),
    "garmin": ("ingest_garmin", "35 */6 * * *", 21600, "every 6 hours at :35"),
    "warehouse": ("warehouse", "45 * * * *", 3600, "hourly at :45"),
}
# A stream has no schedule: how long a silence is still normal is a guess.
STREAMS = {"homeassistant": (1800, 7200, "30m")}
# A try may take up to an hour (Telegram's 40-minute budget, Garmin's
# 55-minute limit), so a success may be up to one interval plus this old.
RUN_ALLOWANCE = 3600
CLOCK_TOLERANCE = 300
CLOCK_WARNING = 120
RECEIPT_DAYS = 35
ARRIVAL_DAYS = 7
ROW_LIMIT = 200
STATUSES = ("ok", "partial", "failed")
ERROR_KINDS = ("auth", "rate_limited", "timeout", "network", "delivery", "other")
COLUMNS = (
    "source", "account", "built_at", "build_id", "last_attempt_at", "last_status", "last_error_kind",
    "in_latest_run", "last_success_at", "last_success_records", "failures_since_success",
    "attempts_7d", "failures_7d", "clock_ahead_s", "data_extracted_at", "data_event_at",
    "future_events", "listed_at", "raw_arrived_at", "model_ingested_at",
)
NOW_QUERY = "SELECT toString(now64(3, 'UTC'))"
QUERY = (
    "SELECT source, account, built_at, build_id, last_attempt_at, last_status, last_error_kind, "
    "in_latest_run, last_success_at, last_success_records, failures_since_success, attempts_7d, "
    "failures_7d, clock_ahead_s, data_extracted_at, data_event_at, future_events, listed_at, "
    "raw_arrived_at, model_ingested_at "
    "FROM ods.source_freshness "
    "WHERE source IN ('telegram', 'garmin', 'homeassistant', 'warehouse') "
    "ORDER BY source, account LIMIT 200"
)

_TIMES = ("built_at", "last_attempt_at", "last_success_at", "data_extracted_at", "data_event_at",
          "listed_at", "raw_arrived_at", "model_ingested_at")
_COUNTS = ("in_latest_run", "last_success_records", "failures_since_success", "attempts_7d",
           "failures_7d", "clock_ahead_s", "future_events")
_TIME = re.compile(r"(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})(?:\.\d{1,9})?")
_COUNT = re.compile(r"-?\d{1,19}")
_ACCOUNT = re.compile(r"[a-z0-9._-]{0,64}")
_BUILD_ID = re.compile(r"[0-9a-f-]{8,64}")
_FOOTER = ("Sync health comes from the jobs' receipts, never from the newest row; "
           "pipelines/freshness.md says how each line is judged.")


class _Malformed(ValueError):
    pass


def _time(value):
    if value is None:
        return None
    if not isinstance(value, str) or not (m := _TIME.fullmatch(value)):
        raise _Malformed
    try:
        return datetime(*(int(g) for g in m.groups()), tzinfo=timezone.utc)
    except ValueError:
        raise _Malformed from None


def _count(value):
    if value is None:
        return None
    if isinstance(value, bool):
        raise _Malformed
    if isinstance(value, int):
        return value
    if isinstance(value, str) and _COUNT.fullmatch(value):
        return int(value)
    raise _Malformed


def _stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M:%SZ")


def _span(seconds: float) -> str:
    minutes = max(0, int(seconds // 60))
    days, rest = divmod(minutes, 1440)
    hours, minutes = divmod(rest, 60)
    parts = [f"{days}d"] if days else []
    if hours:
        parts.append(f"{hours}h")
    if minutes or not parts:
        parts.append(f"{minutes}m")
    return " ".join(parts)


def _plural(n: int, word: str, words: str) -> str:
    return f"{n} {word if n == 1 else words}"


def _health(age: float, every: int) -> str:
    if age <= every + RUN_ALLOWANCE:
        return "OK"
    if age <= 2 * every + RUN_ALLOWANCE:
        return "LATE"
    return "STALE"


class _Report:
    def __init__(self, now: datetime):
        self.now = now

    def ago(self, moment: datetime) -> str:
        return f"{_stamp(moment)} ({_span((self.now - moment).total_seconds())} ago)"

    def parse(self, values: list) -> dict:
        """One row, typed and checked; raises _Malformed naming nothing secret."""
        row = dict(zip(COLUMNS, values))
        for column in _TIMES:
            try:
                row[column] = _time(row[column])
            except _Malformed:
                raise _Malformed(f"{column} is malformed") from None
            if row[column] is not None and (row[column] - self.now).total_seconds() > CLOCK_TOLERANCE:
                raise _Malformed(f"{column} is ahead of the warehouse clock")
        for column in _COUNTS:
            try:
                row[column] = _count(row[column])
            except _Malformed:
                raise _Malformed(f"{column} is malformed") from None
        if row["built_at"] is None:
            raise _Malformed("built_at is missing")
        if row["last_status"] is not None and row["last_status"] not in STATUSES:
            raise _Malformed("last_status is malformed")
        if row["last_attempt_at"] is not None and row["last_status"] is None:
            raise _Malformed("last_status is missing")
        if row["last_error_kind"] is not None and row["last_error_kind"] not in ERROR_KINDS:
            row["last_error_kind"] = "other"
        if not (isinstance(row["build_id"], str) and _BUILD_ID.fullmatch(row["build_id"])):
            row["build_id"] = None
        return row

    def warehouse(self, row) -> tuple[str, list[str]]:
        _, _, every, words = SCHEDULES["warehouse"]
        built = row["built_at"]
        health = _health((self.now - built).total_seconds(), every)
        build = f", build {row['build_id']}" if row["build_id"] else ""
        return health, [
            f"warehouse: {health}",
            f"  dbt build expected {words} (job warehouse); freshness model built {self.ago(built)}{build}",
            "  built means this model and every model it reads were rebuilt, not that all others were",
        ]

    def sync(self, name, source, row, built_health) -> list[str]:
        dag_id, _, every, words = SCHEDULES[source]
        details = [f"  expected {words} (job {dag_id})"]
        success, last = row["last_success_at"], row["last_attempt_at"]
        if last is None:
            health = "UNKNOWN"
            details.append(f"  no sync receipts in the last {RECEIPT_DAYS} days: whether it ran is not known")
        elif success is None:
            health = "FAILING"
            details.append(f"  no success in the last {RECEIPT_DAYS} days")
        else:
            health = _health((self.now - success).total_seconds(), every)
            records = row["last_success_records"]
            count = f", {_plural(records, 'record', 'records')}" if records is not None else ""
            details.append(f"  last success {self.ago(success)}{count}")
        if last is not None:
            status = row["last_status"]
            if status == "failed":
                how = f"failed ({row['last_error_kind'] or 'other'})"
            elif status == "partial":
                how = "partial: work left for the next run"
            else:
                how = "ok"
            details.append(f"  last try {_stamp(last)} {how}")
            if row["failures_since_success"]:
                details.append(f"  {_plural(row['failures_since_success'], 'failed try', 'failed tries')}"
                               " since the last success")
            if row["attempts_7d"] is not None:
                details.append(f"  last 7 days: {_plural(row['attempts_7d'], 'try', 'tries')}, "
                               f"{row['failures_7d'] or 0} failed")
            if row["in_latest_run"] == 0:
                details.append(f"  not in the newest run of {dag_id} that sent receipts")
        details += self.data(row, health, every)
        if row["listed_at"] is not None:
            proof = (" - partial evidence of a run, not proof that messages were read"
                     if health == "UNKNOWN" else "")
            details.append(f"  chats last listed {self.ago(row['listed_at'])}{proof}")
        details += self.warnings(row)
        if built_health != "OK":
            details.append(f"  evidence only up to the build of {_stamp(row['built_at'])}")
        return [f"{name}: sync {health}, warehouse {built_health}", *details]

    def stream(self, name, row, built_health) -> list[str]:
        ok_within, late_within, words = STREAMS[name]
        details = [f"  no sync receipts: a stream, judged by its newest arrival; "
                   f"expected within {words} (a guess, not a schedule)"]
        arrived = row["raw_arrived_at"]
        if arrived is None:
            health = "STALE"
            details.append(f"  nothing arrived in the {ARRIVAL_DAYS} days the build reads")
        else:
            age = (self.now - arrived).total_seconds()
            health = "OK" if age <= ok_within else "LATE" if age <= late_within else "STALE"
            details.append(f"  newest arrival {self.ago(arrived)}")
        if row["model_ingested_at"] is not None:
            details.append(f"  newest taken into ods {self.ago(row['model_ingested_at'])}")
        details += self.data(row, health, ok_within)
        details += self.warnings(row)
        if built_health != "OK":
            details.append(f"  evidence only up to the build of {_stamp(row['built_at'])}")
        return [f"{name}: arrival {health}, warehouse {built_health}", *details]

    def data(self, row, health, every) -> list[str]:
        lines = []
        event, extracted = row["data_event_at"], row["data_extracted_at"]
        if event is not None:
            age = (self.now - event).total_seconds()
            idle = ""
            if health == "OK" and age > max(every + RUN_ALLOWANCE, 86400):
                idle = f": idle - no new events for {_span(age)}, not a stale sync"
            lines.append(f"  newest event {self.ago(event)}{idle}")
        if extracted is not None:
            lines.append(f"  newest extraction {self.ago(extracted)}")
        return lines

    def warnings(self, row) -> list[str]:
        lines = []
        ahead = row["clock_ahead_s"]
        if ahead is not None and ahead > CLOCK_WARNING:
            lines.append(f"  warning: the job's clock was ahead of the warehouse's by up to {_span(ahead)} "
                         "in the last 7 days; its times are capped at arrival")
        if row["future_events"]:
            lines.append(f"  warning: {_plural(row['future_events'], 'event', 'events')} dated in the future, "
                         "left out of the newest event")
        return lines


def _names(source: str) -> list[str]:
    return ["warehouse"] if source == "warehouse" else (
        ["warehouse", source] if source else list(("warehouse", *SOURCES[:3])))


def _unknown(header: str, reason: str, source: str) -> str:
    reason = " ".join(reason.split())[:200]
    lines = [header, reason]
    lines += [f"{name}: UNKNOWN - not judged" for name in _names(source)]
    return "\n".join([*lines, _FOOTER])


def _reason(error: BaseException) -> str:
    # lab-mcp's own refusals are safe to show; anything else could name a host.
    if isinstance(error, ToolError):
        return str(error).splitlines()[0] if str(error) else type(error).__name__
    return f"the warehouse could not be reached ({type(error).__name__})"


async def report(clickhouse, source: str = "") -> str:
    """Freshness of every source, or of one, as plain text."""
    if not isinstance(source, str) or (source and source not in SOURCES):
        raise ToolError("source must be one of telegram, garmin, homeassistant, warehouse, "
                        "or empty for all")
    try:
        reply = await clickhouse(NOW_QUERY)
        now = _time(reply["data"][0][0])
        if now is None:
            raise _Malformed
    except Exception as e:
        reason = "the reply was not a time" if isinstance(e, (_Malformed, KeyError, IndexError, TypeError)) \
            else _reason(e)
        return _unknown("Freshness: the warehouse clock could not be read, so nothing is judged.",
                        f"Why: {reason}.", source)
    header = f"Freshness as of {_stamp(now)} (warehouse clock, UTC)."
    try:
        reply = await clickhouse(QUERY)
    except Exception as e:
        return _unknown(header, f"The evidence could not be read: {_reason(e)}", source)
    try:
        names = [column["name"] for column in reply["meta"]]
        data = reply["data"]
        if names != list(COLUMNS) or not isinstance(data, list) \
                or not all(isinstance(r, list) and len(r) == len(COLUMNS) for r in data):
            raise _Malformed
    except Exception:
        return _unknown(header, "The evidence could not be read: the reply was not the expected table.",
                        source)

    build = _Report(now)
    rows, problems = {}, {}
    for values in data:
        name_source, account = values[0], values[1]
        if name_source not in SOURCES or not isinstance(account, str) or not _ACCOUNT.fullmatch(account) \
                or (account and name_source != "telegram"):
            continue
        key = (name_source, account)
        if key in rows or key in problems:
            rows.pop(key, None)
            problems[key] = "conflicting rows for it in the newest build"
            continue
        try:
            rows[key] = build.parse(values)
        except _Malformed as e:
            problems[key] = str(e)

    lines = [header]
    if ("warehouse", "") in rows:
        built_health, warehouse_lines = build.warehouse(rows[("warehouse", "")])
    else:
        built_health = "UNKNOWN"
        why = problems.get(("warehouse", ""), "no build stamp in the newest build")
        warehouse_lines = [f"warehouse: UNKNOWN - {why}"]
    lines += warehouse_lines
    for name in _names(source)[1:]:
        keys = sorted((k for k in {*rows, *problems} if k[0] == name), key=lambda k: (k[1] != "main", k[1]))
        if not keys:
            lines.append(f"{name}: UNKNOWN - nothing about it in the newest build (receipts are read "
                         f"{RECEIPT_DAYS} days back, arrivals {ARRIVAL_DAYS})")
            continue
        for key in keys:
            label = f"{name}/{key[1]}" if key[1] else name
            if key in problems:
                kind = "arrival" if name in STREAMS else "sync"
                lines.append(f"{label}: {kind} UNKNOWN, warehouse {built_health} - {problems[key]}")
            elif name in STREAMS:
                lines += build.stream(name, rows[key], built_health)
            else:
                lines += build.sync(label, name, rows[key], built_health)
    if len(data) >= ROW_LIMIT:
        lines.append(f"Only the first {ROW_LIMIT} rows were read.")
    lines.append(_FOOTER)
    return "\n".join(lines)
