"""The real-store harness: it accepts only the disposable CI target and refuses before connecting.

Nothing here connects anywhere: psycopg.connect and the HTTP transport are replaced by recorders
that raise, so every test proves where a connection would have gone, or that none was attempted.
"""

import os
import sys

import httpx
import psycopg
import pytest

from knowledge.storage import Store

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "storage"))
from storage_backends import DISPOSABLE, RealBackend, check_disposable_target, real_stores_requested

TARGET = {
    "KNOWLEDGE_TEST_STORES": "true",
    "KNOWLEDGE_TEST_DISPOSABLE": "true",
    **DISPOSABLE,
    "PGPASSWORD": "synthetic-disposable-0123456789",
    "QDRANT_API_KEY": "synthetic-disposable-9876543210",
}


class Blocked(Exception):
    pass


@pytest.fixture
def isolated(monkeypatch):
    """Only TARGET in the environment; record and block every connection attempt."""
    for key in list(os.environ):
        if key.startswith(("PG", "QDRANT_", "KNOWLEDGE_TEST_")):
            monkeypatch.delenv(key)
    for key, value in TARGET.items():
        monkeypatch.setenv(key, value)
    attempts = []

    def connect(*args, **kwargs):
        attempts.append(kwargs)
        raise Blocked

    def send(client, request, **kwargs):
        attempts.append({"url": str(request.url)})
        raise Blocked

    monkeypatch.setattr(psycopg, "connect", connect)
    monkeypatch.setattr(httpx.Client, "send", send)
    return attempts


def test_the_disposable_target_is_accepted_and_every_connection_pins_the_numeric_address(isolated, monkeypatch):
    backend = RealBackend(monkeypatch)
    try:
        with pytest.raises(Blocked):
            backend.reset()
        with pytest.raises(Blocked):
            Store().__enter__()
    finally:
        backend.close()
    assert len(isolated) == 2
    for kwargs in isolated:
        assert {k: kwargs[k] for k in ("host", "hostaddr", "port", "dbname", "user")} == {
            "host": "127.0.0.1", "hostaddr": "127.0.0.1", "port": 5432, "dbname": "knowledge_test",
            "user": "knowledge_test"}
        assert kwargs["password"] == TARGET["PGPASSWORD"]


AMBIGUOUS = [
    {"KNOWLEDGE_TEST_DISPOSABLE": None}, {"KNOWLEDGE_TEST_STORES": None}, {"KNOWLEDGE_TEST_STORES": "1"},
    {"KNOWLEDGE_TEST_DISPOSABLE": "True"}, {"KNOWLEDGE_TEST_DISPOSABLE": "yes"},
    {"PGHOST": "localhost"}, {"PGHOST": "postgres.knowledge.svc.cluster.local"}, {"PGHOST": "127.0.0.1,127.0.0.2"},
    {"PGHOST": None}, {"PGPORT": "5433"}, {"PGPORT": None}, {"PGDATABASE": "knowledge"}, {"PGUSER": "postgres"},
    {"QDRANT_URL": "http://localhost:6333"}, {"QDRANT_URL": "http://127.0.0.1:6333/"},
    {"QDRANT_URL": "https://127.0.0.1:6333"}, {"QDRANT_URL": "http://qdrant.knowledge.svc.cluster.local:6333"},
    {"PGHOSTADDR": "192.0.2.1"}, {"PGHOSTADDR": "127.0.0.1"}, {"PGSERVICE": "knowledge"},
    {"PGSERVICEFILE": "/tmp/pg_service.conf"}, {"PGSYSCONFDIR": "/tmp"}, {"PGPASSFILE": "/tmp/pgpass"},
    {"PGOPTIONS": "-c search_path=other"}, {"PGSSLMODE": "disable"}, {"PGTARGETSESSIONATTRS": "any"},
    {"PGPASSWORD": None}, {"PGPASSWORD": "short"}, {"PGPASSWORD": "synthetic disposable 0123456789"},
    {"QDRANT_API_KEY": None}, {"QDRANT_API_KEY": "short"},
]


@pytest.mark.parametrize("change", AMBIGUOUS)
def test_anything_but_the_disposable_target_is_refused_before_any_connection(isolated, monkeypatch, change):
    for key, value in change.items():
        if value is None:
            monkeypatch.delenv(key)
        else:
            monkeypatch.setenv(key, value)
    with pytest.raises(RuntimeError) as caught:
        RealBackend(monkeypatch)
    assert isolated == []
    assert all(v not in str(caught.value) for v in change.values() if v and v not in ("true", "True", "1"))


def test_a_target_changed_after_construction_is_refused_before_connecting(isolated, monkeypatch):
    backend = RealBackend(monkeypatch)
    try:
        monkeypatch.setenv("PGHOSTADDR", "192.0.2.1")
        with pytest.raises(RuntimeError):
            backend.reset()
        with pytest.raises(RuntimeError):
            Store().__enter__()
        monkeypatch.delenv("PGHOSTADDR")
        monkeypatch.setenv("KNOWLEDGE_TEST_DISPOSABLE", "false")
        with pytest.raises(RuntimeError):
            backend.sql("SELECT 1")
    finally:
        backend.close()
    assert isolated == []


def test_either_flag_requests_real_stores_so_a_half_configured_run_fails_instead_of_skipping():
    assert not real_stores_requested({})
    assert real_stores_requested({"KNOWLEDGE_TEST_STORES": "true"})
    assert real_stores_requested({"KNOWLEDGE_TEST_DISPOSABLE": "true"})
    with pytest.raises(RuntimeError):
        check_disposable_target({"KNOWLEDGE_TEST_STORES": "true"})
    check_disposable_target(TARGET)


def test_production_configuration_is_unchanged_by_the_harness():
    from knowledge.storage.store import read_config

    pg, (url, _) = read_config({**TARGET, "PGHOST": "postgres.knowledge.svc.cluster.local", "PGDATABASE": "knowledge",
                                "PGUSER": "knowledge", "QDRANT_URL": "http://qdrant.knowledge.svc.cluster.local:6333"})
    assert "hostaddr" not in pg and pg["host"] == "postgres.knowledge.svc.cluster.local"
    assert url == "http://qdrant.knowledge.svc.cluster.local:6333"
