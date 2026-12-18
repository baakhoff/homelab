"""Telemetry: one JSON line per event, made of fixed words and counters.

Nothing a caller or a source supplies can reach a log line: an event name,
a field name and every word value come from the sets below, and the other
values are non-negative integers. A call outside them raises instead of
logging, so a test catches it.
"""
from __future__ import annotations

import json
import logging
import sys

from knowledge.config import SOURCES

EVENTS = frozenset({"api", "start", "sync", "sync_source"})
WORDS = {
    "route": frozenset({"status", "search", "retrieve"}),
    "outcome": frozenset({
        "ok", "bad_request", "unauthorized", "too_large", "unsupported", "rate_limited", "busy",
        "disabled", "unavailable", "internal", "failed", "blocked",
    }),
    "stage": frozenset({"embed", "store", "source", "rerank", "setup", "scan", "index", "cleanup"}),
    "source": frozenset(SOURCES),
}
COUNTS = frozenset({
    "ms", "hits", "candidates", "checked", "dropped", "documents", "passages", "chars", "bytes",
    "batches", "revoked", "excluded_secret", "excluded_empty", "excluded_too_many_passages",
})

_log = logging.getLogger("knowledge")


def configure() -> None:
    """At standalone startup, write only fixed-field telemetry to stderr."""
    handler = logging.StreamHandler(sys.stderr)
    # Filter on the handler: ancestor logger levels do not filter propagated records.
    handler.addFilter(lambda record: record.name == _log.name)
    logging.basicConfig(level=logging.WARNING, format="%(message)s", handlers=[handler])
    _log.setLevel(logging.INFO)


def emit(event: str, **fields: object) -> None:
    if event not in EVENTS:
        raise ValueError("unknown telemetry event")
    for name, value in fields.items():
        if name in WORDS:
            if value not in WORDS[name]:
                raise ValueError("telemetry word outside its vocabulary")
        elif name not in COUNTS or type(value) is not int or value < 0:
            raise ValueError("telemetry field is not a known counter")
    _log.info(json.dumps({"event": event, **fields}, separators=(",", ":")))
