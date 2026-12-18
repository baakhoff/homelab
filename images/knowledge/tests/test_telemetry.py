"""Telemetry carries fixed words and counters only, never content."""
import json
import logging

import pytest

from knowledge import telemetry


def lines(caplog):
    return [json.loads(r.getMessage()) for r in caplog.records if r.name == "knowledge"]


def test_an_event_is_one_json_line_of_fixed_words_and_counts(caplog):
    caplog.set_level(logging.INFO, logger="knowledge")
    telemetry.emit("api", route="search", outcome="ok", hits=3, ms=12)
    assert lines(caplog) == [{"event": "api", "route": "search", "outcome": "ok", "hits": 3, "ms": 12}]


def test_a_cleanup_failure_after_publish_is_a_fixed_stage(caplog):
    caplog.set_level(logging.INFO, logger="knowledge")
    telemetry.emit("sync_source", source="outline", outcome="failed", stage="cleanup", documents=2)
    assert lines(caplog) == [{"event": "sync_source", "source": "outline", "outcome": "failed", "stage": "cleanup",
                              "documents": 2}]


@pytest.mark.parametrize(("event", "fields"), [
    ("query", {}),
    ("api", {"query": 1}),
    ("api", {"route": "free text"}),
    ("api", {"outcome": "search"}),
    ("api", {"source": "telegram"}),
    ("api", {"hits": -1}),
    ("api", {"hits": True}),
    ("api", {"hits": 1.5}),
    ("api", {"hits": "3"}),
])
def test_anything_outside_the_vocabulary_is_refused(event, fields, caplog):
    caplog.set_level(logging.INFO, logger="knowledge")
    with pytest.raises(ValueError):
        telemetry.emit(event, **fields)
    assert lines(caplog) == []
