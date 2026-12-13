"""Bounded, compact Prometheus query results."""

from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

from . import core, services
from .core import ToolError

_DEFAULT_LABELS = ("__name__", "job", "instance", "namespace", "pod", "container", "node", "service")
_LABEL = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_SECONDS = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")
_RFC3339 = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
                      r"(?:\.([0-9]{1,9}))?(Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")
_UNITS_MS = {"y": 31_536_000_000, "w": 604_800_000, "d": 86_400_000, "h": 3_600_000,
             "m": 60_000, "s": 1000, "ms": 1}
_DURATION = re.compile("".join(rf"(?:([0-9]+){unit})?" for unit in _UNITS_MS))
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_SERIES_LIMIT = 100
_ROW_CHARS = 5200
_NUMBER = re.compile(r"(?:NaN|[+-]Inf|[+-]?[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)")
_BAD_REPLY = "Prometheus returned a malformed query response; try a narrower query."


def _timestamp_ns(text: str, field: str) -> int:
    try:
        if len(text) <= 40 and _SECONDS.fullmatch(text):
            ms = int((Decimal(text) * 1000).to_integral_value(rounding=ROUND_HALF_UP))
            datetime.fromtimestamp(ms / 1000, UTC)  # Check supported date range.
            return ms * 1_000_000
        if match := _RFC3339.fullmatch(text):
            date, fraction, offset = match.groups()
            delta = datetime.fromisoformat(date + offset) - _EPOCH
            return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + int((fraction or "").ljust(9, "0"))
    except (ValueError, OverflowError, OSError):
        pass
    raise ToolError(f"{field} must be an RFC3339 timestamp with a timezone or Unix seconds")


def _step_ms(text: str) -> int:
    if len(text) <= 32:
        if _SECONDS.fullmatch(text):
            ms = Decimal(text) * 1000
            if ms != ms.to_integral_value():
                raise ToolError("step must be a whole millisecond interval")
            if 0 < ms <= _UNITS_MS["y"]:
                return int(ms)
        elif match := _DURATION.fullmatch(text):
            ms = sum(int(count or 0) * unit for count, unit in zip(match.groups(), _UNITS_MS.values()))
            if 0 < ms <= _UNITS_MS["y"]:
                return ms
    raise ToolError("step must be positive and at most 1 year, in seconds or a duration such as 1m30s")


def _request(query: str, at: str, start: str, end: str, step: str) -> tuple[str, dict[str, str]]:
    if (not isinstance(query, str) or not query.strip() or len(query) > 2048
            or len(query.encode("utf-8", errors="surrogatepass")) > 2048
            or re.search(r"[\0\ud800-\udfff]", query)):
        raise ToolError("query must be nonempty PromQL, at most 2,048 UTF-8 bytes")
    if not all(isinstance(value, str) for value in (at, start, end, step)):
        raise ToolError("time, start, end and step must be strings")
    params = {"query": query, "timeout": "10s", "limit": str(_SERIES_LIMIT)}
    if start or end or step:
        if at:
            raise ToolError("time cannot be combined with start, end or step")
        if not (start and end and step):
            raise ToolError("range queries require start, end and step together")
        span = _timestamp_ns(end, "end") - _timestamp_ns(start, "start")
        interval = _step_ms(step) * 1_000_000
        if span < 0:
            raise ToolError("end must be at or after start")
        if span > 7 * _UNITS_MS["d"] * 1_000_000:
            raise ToolError("the query range cannot exceed 7 days")
        if span // interval + 1 > 1000:
            raise ToolError("the range would evaluate more than 1,000 points per series; increase step")
        return "/query_range", {**params, "start": start, "end": end, "step": step}
    if at:
        _timestamp_ns(at, "time")
        params["time"] = at
    return "/query", params


def _selected(labels: list[str] | str | None) -> tuple[str, ...]:
    if labels is None:
        return _DEFAULT_LABELS
    if isinstance(labels, str):
        if len(labels) > 1024:
            raise ToolError("labels text must be at most 1,024 characters")
        labels = [part.strip() for part in labels.split(",")]
    if not isinstance(labels, list):
        raise ToolError("labels must be a list or comma-separated text")
    if len(labels) > 12:
        raise ToolError("labels accepts at most 12 names")
    if not all(isinstance(label, str) and _LABEL.fullmatch(label) for label in labels):
        raise ToolError("labels contains an invalid or empty label name; use 1–64 ASCII letters, digits, or underscores, "
                        "starting with a letter or underscore")
    if len(set(labels)) != len(labels):
        raise ToolError("labels contains duplicate label names; list each name once")
    return tuple(labels)


def _quoted(text: str, cap: int) -> str:
    prefix = text[:cap]
    escaped = json.dumps(prefix, ensure_ascii=True)
    if len(text) <= cap and len(escaped) <= cap:
        return escaped
    marker = " [truncated]"
    while len(escaped) + len(marker) > cap:
        prefix = prefix[:-(max(1, (len(escaped) + len(marker) - cap) // 6))]
        escaped = json.dumps(prefix, ensure_ascii=True)
    return escaped + marker


async def _query(path: str, params: dict[str, str]) -> dict[str, Any]:
    service = services.get("metrics")
    try:
        async with asyncio.timeout(15):
            # A mislabeled response must not fall into core's binary file download path.
            reply = await core.send("GET", service.url + path, params=params, save_binary=False,
                                    headers={**service.headers(), "Accept": "application/json"}, timeout=15)
    except (TimeoutError, ToolError):
        raise ToolError("Prometheus did not complete the request; check availability or narrow the query.") from None
    raw = reply.text or ""
    if len(raw.encode()) > core.MAX_TEXT_BYTES:
        raise ToolError("Prometheus response exceeded the byte limit; narrow the query.")
    try:
        answer = json.loads(raw)
    except (ValueError, RecursionError):
        answer = None
    if isinstance(answer, dict) and answer.get("status") == "error":
        kind, detail = answer.get("errorType"), answer.get("error")
        kind = _quoted(kind, 60) if isinstance(kind, str) else "query error"
        detail = _quoted(detail, 300) if isinstance(detail, str) else "no error details supplied"
        raise ToolError(f"Prometheus {kind} (HTTP {reply.status}): {detail}")
    if reply.status != 200:
        raise ToolError(f"Prometheus returned HTTP {reply.status}; no complete query result.")
    if not isinstance(answer, dict) or answer.get("status") != "success":
        raise ToolError(_BAD_REPLY)
    return answer


def _notices(answer: dict[str, Any]) -> list[str]:
    lines = []
    for key, title in (("warnings", "Warning"), ("infos", "Info")):
        if key not in answer:
            continue
        values = answer[key]
        if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
            raise ToolError(_BAD_REPLY)
        lines.extend(f"{title}: {_quoted(value, 180)}" for value in values[:5])
        if len(values) > 5:
            lines.append(f"{len(values) - 5} more {key} omitted.")
    return lines


def _point(sample: Any) -> tuple[int, Any]:
    if not isinstance(sample, list) or len(sample) != 2 or type(sample[0]) not in (float, int):
        raise ToolError(_BAD_REPLY)
    try:
        stamp = round(sample[0] * 1000)
        _EPOCH + timedelta(milliseconds=stamp)  # Validate even points not printed.
    except (ValueError, OverflowError):
        raise ToolError(_BAD_REPLY) from None
    return stamp, sample[1]


def _number(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 64 or not _NUMBER.fullmatch(value):
        raise ToolError(_BAD_REPLY)
    return value


def _utc(timestamp: int) -> str:
    return (_EPOCH + timedelta(milliseconds=timestamp)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _series_points(series: dict[str, Any], kind: str) -> tuple[list[tuple[int, str]], int]:
    if kind == "vector":
        if ("value" in series) == ("histogram" in series):
            raise ToolError(_BAD_REPLY)
        values = [series["value"]] if "value" in series else []
        histograms = [series["histogram"]] if "histogram" in series else []
    else:
        values, histograms = series.get("values", []), series.get("histograms", [])
        if not isinstance(values, list) or not isinstance(histograms, list) or not (values or histograms):
            raise ToolError(_BAD_REPLY)
    points = []
    for point in values:
        stamp, value = _point(point)
        points.append((stamp, _number(value)))
    for point in histograms:
        _, histogram = _point(point)
        if not isinstance(histogram, dict) or not {"count", "sum"} <= histogram.keys():
            raise ToolError(_BAD_REPLY)
    return sorted(points), len(histograms)


def _project(metric: dict[str, str], names: tuple[str, ...]) -> str:
    parts = []
    length = 0
    for name in names:
        if name in metric:
            part = f"{name}={_quoted(metric[name], 96)}"
            length += len(part) + 2
            if length > 360:
                parts.append("[additional labels omitted]")
                break
            parts.append(part)
    return "{" + ", ".join(parts) + "}"


def _rows(data: Any, names: tuple[str, ...], limit: int) -> list[str]:
    if not isinstance(data, dict) or "result" not in data:
        raise ToolError(_BAD_REPLY)
    kind, result = data.get("resultType"), data["result"]
    if kind in ("scalar", "string"):
        stamp, value = _point(result)
        if not isinstance(value, str):
            raise ToolError(_BAD_REPLY)
        return [f"{kind}  {_utc(stamp)}  {_quoted(value, 360) if kind == 'string' else _number(value)}"]
    if kind not in ("vector", "matrix") or not isinstance(result, list):
        raise ToolError(_BAD_REPLY)
    if not result:
        return ["No samples matched."]
    if len(result) > _SERIES_LIMIT:
        raise ToolError(f"Prometheus returned more than the {_SERIES_LIMIT}-series limit; narrow the query.")

    entries = []
    projections: Counter[str] = Counter()
    keys = set()
    for series in result:
        metric = series.get("metric") if isinstance(series, dict) else None
        if not isinstance(metric, dict) or not all(isinstance(value, str) for value in metric.values()):
            raise ToolError(_BAD_REPLY)
        key = tuple(sorted(metric.items()))
        if key in keys:
            raise ToolError(_BAD_REPLY)
        keys.add(key)
        projection = _project(metric, names)
        entries.append((key, projection, series))
        projections[projection] += 1

    by_labels = sorted(entries)
    series_numbers = {key: index for index, (key, _, _) in enumerate(by_labels, 1)}
    lines = []
    printed_chars = total = unsupported = shown_series = 0
    limited_chars = False
    for key, projection, series in entries if kind == "vector" else by_labels:
        points, histograms = _series_points(series, kind)
        total += len(points)
        unsupported += histograms
        label = f"{projection} [series {series_numbers[key]}]" if projections[projection] > 1 else projection
        before = len(lines)
        for stamp, value in points:
            if len(lines) >= limit or limited_chars:
                break
            row = f"{label}  {_utc(stamp)}  {value}"
            if printed_chars + len(row) + 1 > _ROW_CHARS:
                limited_chars = True
                break
            lines.append(row)
            printed_chars += len(row) + 1
        if len(lines) > before:
            shown_series += 1

    shown = len(lines)
    if unsupported:
        lines.append(f"{unsupported} native histogram sample(s) unsupported and not shown.")
    if shown < total:
        reason = f"{_ROW_CHARS:,} row characters" if limited_chars else f"limit={limit} rows"
        lines.append(f"{total - shown} numeric/string sample(s) omitted ({reason}); narrow the query or range.")
        lines.append(f"Rows shown for {shown_series} of {len(result)} returned series ({shown} rows).")
    if len(result) == _SERIES_LIMIT:
        lines.append(f"Reached the {_SERIES_LIMIT}-series limit; additional series may have been omitted upstream.")
    if any(count > 1 for count in projections.values()):
        lines.append("Equal displayed labels use distinct result-local series numbers; add labels to identify them.")
    return lines


async def metrics_query(
    query: str, labels: list[str] | str | None = None, time: str = "",
    start: str = "", end: str = "", step: str = "", limit: int = 30,
) -> str:
    """Query Prometheus now, at time, or with start/end/step (up to 7 days).

    Use RFC3339 or Unix seconds; step accepts seconds or a duration like 1m.
    Instant vectors keep Prometheus order; matrices sort by full labels then time.
    Select labels and a row limit (1–100); truncation reports omitted samples and series coverage.
    """
    names = _selected(labels)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ToolError("limit must be an integer from 1 to 100")
    path, params = _request(query, time, start, end, step)
    answer = await _query(path, params)
    return "\n".join([*_rows(answer.get("data"), names, limit), *_notices(answer)])
