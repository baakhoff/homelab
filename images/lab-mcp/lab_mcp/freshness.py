"""Freshness: whether each source synced, and whether the warehouse rebuilt.

Reads ods.source_freshness (pipelines/dbt/models/ods/source_freshness.sql),
which keeps each kind of evidence apart: the ingest jobs' own sync receipts,
the newest data (event and extraction), Home Assistant's arrivals in raw and
in ods, and the build that made the table. pipelines/freshness.md explains
them.

The judgement is made here, against the warehouse's own clock, from fixed
queries only: the caller picks a source from a fixed list, never SQL.
Anything not proved is UNKNOWN - a failed or odd reply, a missing row, a
malformed value, a time ahead of the clock, receipts that disagree or whose
order is in doubt, an account with no receipt from the source's newest
observed try - and never OK. Only tries with a receipt are observed: a try
that sent none at all is not seen. The newest observed try leads each line;
when the last observed complete success was, and how old that is for the
job's cadence, is a line of its own. The
newest row alone decides nothing: a quiet chat is idle, not stale, and a
job that stopped is stale however recent its last data. No text from the
warehouse's replies is shown: only fixed reasons.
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
# The sources whose records carry an event time worth judging.
EVENTS = ("telegram", "homeassistant")
# A try may take up to an hour (Telegram's 40-minute budget, Garmin's
# 55-minute limit), so a try may be up to one interval plus this old.
RUN_ALLOWANCE = 3600
CLOCK_TOLERANCE = 300
CLOCK_WARNING = 120
RECEIPT_DAYS = 35
ARRIVAL_DAYS = 7
ROW_LIMIT = 200
# `conflict`: copies of one try's receipt that disagree (source_syncs.sql).
STATUSES = ("ok", "partial", "failed", "conflict")
ERROR_KINDS = ("auth", "rate_limited", "timeout", "network", "delivery", "other")
COLUMNS = (
    "source", "account", "built_at", "build_id", "last_attempt_at", "last_status", "last_error_kind",
    "in_latest_run", "order_uncertain", "last_success_at", "last_success_records", "failures_since_success",
    "attempts_7d", "failures_7d", "conflicts_7d", "clock_ahead_s", "data_extracted_at", "data_event_at",
    "future_events", "listed_at", "raw_arrived_at", "model_ingested_at",
)
NOW_QUERY = "SELECT toString(now64(3, 'UTC'))"
QUERY = (
    "SELECT source, account, built_at, build_id, last_attempt_at, last_status, last_error_kind, "
    "in_latest_run, order_uncertain, last_success_at, last_success_records, failures_since_success, "
    "attempts_7d, failures_7d, conflicts_7d, clock_ahead_s, data_extracted_at, data_event_at, "
    "future_events, listed_at, raw_arrived_at, model_ingested_at "
    "FROM ods.source_freshness "
    "WHERE source IN ('telegram', 'garmin', 'homeassistant', 'warehouse') "
    "ORDER BY source, account LIMIT 200"
)

_TIMES = ("built_at", "last_attempt_at", "last_success_at", "data_extracted_at", "data_event_at",
          "listed_at", "raw_arrived_at", "model_ingested_at")
_COUNTS = ("in_latest_run", "order_uncertain", "last_success_records", "failures_since_success",
           "attempts_7d", "failures_7d", "conflicts_7d", "clock_ahead_s", "future_events")
# What a row with receipts must also say, or its newest try cannot be told.
_WITH_RECEIPTS = ("in_latest_run", "order_uncertain")
_TIME = re.compile(r"(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})(?:\.\d{1,9})?")
# Counts are never negative, and at most UInt64's: ClickHouse sends 64-bit
# numbers as strings, and a wider one is malformed rather than cut down.
_COUNT = re.compile(r"\d{1,20}")
_COUNT_MAX = 2**64 - 1
_ACCOUNT = re.compile(r"[a-z0-9._-]{0,64}")
_BUILD_ID = re.compile(r"[0-9a-f-]{8,64}")
# lab-mcp's own words in _clickhouse (tools.py): matched, never passed on.
_NO_PASSWORD = "the warehouse has no password set on the server yet, so it cannot be used"
_REFUSED = "ClickHouse refused the query"
_FOOTER = ("Sync health comes from the jobs' receipts, never from the newest row; "
           "a try that sent no receipt at all is not seen, so every try named here is an observed one; "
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
    if isinstance(value, str) and _COUNT.fullmatch(value):
        value = int(value)
    if isinstance(value, int) and 0 <= value <= _COUNT_MAX:
        return value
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


def _quiet(age: float, ok_within: int, late_within: int) -> str:
    return "OK" if age <= ok_within else "LATE" if age <= late_within else "STALE"


class _Report:
    def __init__(self, now: datetime):
        self.now = now

    def age(self, moment: datetime) -> float:
        return (self.now - moment).total_seconds()

    def ago(self, moment: datetime) -> str:
        return f"{_stamp(moment)} ({_span(self.age(moment))} ago)"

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
        if row["last_attempt_at"] is not None:
            if row["last_status"] is None:
                raise _Malformed("last_status is missing")
            for column in _WITH_RECEIPTS:
                if row[column] is None:
                    raise _Malformed(f"{column} is missing")
        if row["last_error_kind"] is not None and row["last_error_kind"] not in ERROR_KINDS:
            row["last_error_kind"] = "other"
        if not (isinstance(row["build_id"], str) and _BUILD_ID.fullmatch(row["build_id"])):
            row["build_id"] = None
        return row

    def warehouse(self, row) -> tuple[str, list[str]]:
        _, _, every, words = SCHEDULES["warehouse"]
        built = row["built_at"]
        health = _health(self.age(built), every)
        build = f", dbt invocation {row['build_id']}" if row["build_id"] else ""
        return health, [
            f"warehouse: {health}",
            f"  dbt build expected {words} (job warehouse); freshness model built {self.ago(built)}{build}",
            "  built means this model was rebuilt then; not that the models it reads, or any others, "
            "were rebuilt in the same run",
        ]

    def sync(self, name, source, row, built_health) -> list[str]:
        dag_id, _, every, words = SCHEDULES[source]
        details = [f"  expected {words} (job {dag_id})"]
        success, last, status = row["last_success_at"], row["last_attempt_at"], row["last_status"]
        if last is None:
            health = "UNKNOWN"
            details.append(f"  no sync receipts in the last {RECEIPT_DAYS} days: whether it ran is not known")
        else:
            # The newest observed evidence leads: a success before it does not make it OK.
            if row["order_uncertain"]:
                health = "UNKNOWN"
                details.append("  which try came last is not certain: the job's clock and the order "
                               "its receipts arrived in disagree")
            elif row["in_latest_run"] == 0:
                health = "UNKNOWN"
                details.append(f"  no receipt from the newest observed try of {dag_id} (the highest try "
                               "of its newest run that sent any): stopped, removed, still running or "
                               "not delivered - not known which")
            elif status == "conflict":
                health = "UNKNOWN"
            elif (late := _health(self.age(last), every)) != "OK":
                health = late  # no try for too long, whatever the last one said
            else:
                health = {"ok": "OK", "failed": "FAILING", "partial": "PARTIAL"}[status]
            if status == "failed":
                how = f"failed ({row['last_error_kind'] or 'other'})"
            elif status == "partial":
                how = "partial: work left for the next run"
            elif status == "conflict":
                how = "its receipts disagree, so it is not judged"
            else:
                how = "ok"
            details.append(f"  latest observed try {self.ago(last)}: {how}")
            if success is None:
                details.append(f"  no complete success observed in the last {RECEIPT_DAYS} days")
            else:
                records = row["last_success_records"]
                count = f", {_plural(records, 'record', 'records')}" if records is not None else ""
                details.append(f"  last observed complete success {self.ago(success)}{count}: "
                               f"{_health(self.age(success), every)}")
            if row["failures_since_success"]:
                details.append(f"  {_plural(row['failures_since_success'], 'failed try', 'failed tries')}"
                               " since the last success")
            if row["attempts_7d"] is not None:
                details.append(f"  last 7 days: {_plural(row['attempts_7d'], 'try', 'tries')}, "
                               f"{row['failures_7d'] or 0} failed")
        details += self.data(source, row, health, every)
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
        raw = row["raw_arrived_at"]
        if raw is None:
            raw_health = "STALE"
            details.append(f"  nothing arrived in raw in the {ARRIVAL_DAYS} days the build reads")
        else:
            raw_health = _quiet(self.age(raw), ok_within, late_within)
            details.append(f"  raw arrival {self.ago(raw)}")
        # ods takes raw in once per build: judged by how far it was behind that build.
        ods = row["model_ingested_at"]
        if ods is None:
            ods_health = "UNKNOWN"
            details.append(f"  ODS arrival not known: no state in ods.ha_states changed in the last "
                           f"{ARRIVAL_DAYS} days")
        else:
            behind = max(0.0, (row["built_at"] - ods).total_seconds())
            ods_health = _quiet(behind, ok_within, late_within)
            details.append(f"  ODS arrival {self.ago(ods)}, {_span(behind)} before the build that read it")
        details.append(f"  ODS arrival is read among states that changed in the last {ARRIVAL_DAYS} days: "
                       "a state dated earlier that arrived later is not seen")
        details += self.data(name, row, None, ok_within)
        details += self.warnings(row)
        if built_health != "OK":
            details.append(f"  evidence only up to the build of {_stamp(row['built_at'])}")
        return [f"{name}: raw arrival {raw_health}, ODS arrival {ods_health}, warehouse {built_health}",
                *details]

    def data(self, source, row, health, every) -> list[str]:
        lines = []
        event, extracted = row["data_event_at"], row["data_extracted_at"]
        if source in EVENTS:
            if event is not None:
                age = self.age(event)
                idle = ""
                if health == "OK" and age > max(every + RUN_ALLOWANCE, 86400):
                    idle = f": idle - no new events for {_span(age)}, not a stale sync"
                lines.append(f"  newest event {self.ago(event)}{idle}")
            elif health == "OK":
                lines.append(f"  no new event in the records of the last {ARRIVAL_DAYS} days: "
                             "idle, not a stale sync")
        if extracted is not None:
            lines.append(f"  newest extraction {self.ago(extracted)}")
        return lines

    def warnings(self, row) -> list[str]:
        lines = []
        ahead = row["clock_ahead_s"]
        if ahead is not None and ahead > CLOCK_WARNING:
            lines.append(f"  warning: the job's clock was ahead of the warehouse's by up to {_span(ahead)} "
                         "in the last 7 days; its times are capped at arrival")
        if row["conflicts_7d"]:
            lines.append(f"  warning: {_plural(row['conflicts_7d'], 'try', 'tries')} with receipts that "
                         "disagree in the last 7 days")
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
    """A fixed reason. _clickhouse puts the warehouse's reply into its
    ToolError, and a reply can say anything: none of it is shown."""
    if isinstance(error, ToolError):
        text = str(error)
        if text.startswith(_NO_PASSWORD):
            return _NO_PASSWORD
        if text.startswith(_REFUSED):
            return f"{_REFUSED} (its reply is not shown)"
        return "the warehouse refused (its reply is not shown)"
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
        return _unknown(header, f"The evidence could not be read: {_reason(e)}.", source)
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
                kind = "raw arrival UNKNOWN, ODS arrival" if name in STREAMS else "sync"
                lines.append(f"{label}: {kind} UNKNOWN, warehouse {built_health} - {problems[key]}")
            elif name in STREAMS:
                lines += build.stream(name, rows[key], built_health)
            else:
                lines += build.sync(label, name, rows[key], built_health)
    if len(data) >= ROW_LIMIT:
        lines.append(f"Only the first {ROW_LIMIT} rows were read.")
    lines.append(_FOOTER)
    return "\n".join(lines)
