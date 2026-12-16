"""Structured logs: one JSON object per line, UTC timestamps, metadata only.

Callers pass only metadata (ids, operation names, states, error codes,
counts, sizes, durations). Never a file name, a parameter, file content or
an exception message: the logger has no way to tell them apart, so the rule
is kept at each call site and checked by the tests.
"""

from __future__ import annotations

import datetime
import json
import sys
import threading
from typing import Callable, TextIO

Logger = Callable[..., None]


def utc_now() -> str:
    now = datetime.datetime.now(datetime.timezone.utc)
    return now.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def make_logger(stream: TextIO | None = None) -> Logger:
    lock = threading.Lock()

    def log(event: str, **fields: object) -> None:
        record: dict[str, object] = {"ts": utc_now(), "event": event}
        for key, value in fields.items():
            if value is None or isinstance(value, (bool, int, float, str)):
                record[key] = value
        line = json.dumps(record, separators=(",", ":"), allow_nan=False)
        target = stream or sys.stdout
        with lock:
            target.write(line + "\n")
            target.flush()

    return log


def discard(event: str, **fields: object) -> None:
    """A logger that drops everything."""
