"""Offline tests for the PostgreSQL catalog: statements, parameters, locking and error mapping.

A scripted stand-in replaces the psycopg connection; real PostgreSQL runs the behaviour suite in CI.
"""

import contextlib
import datetime
import uuid

import psycopg
import pytest

from knowledge.storage import StoreBusy, StoreError, StoreInvalid
from knowledge.storage import catalog as cat

MODEL = ("openai/text-embedding-3-large", 3072)


class Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class ScriptedConnection:
    def __init__(self, answers=None, fail=None):
        self.answers = {cat.META: [MODEL], cat.LOCK: [(True,)], cat.NEXT: [(4, 3)], cat.PUBLISH: [(7,)],
                        **(answers or {})}
        self.fail = fail or {}
        self.log = []
        self.closed = False

    def execute(self, query, params=None):
        self.log.append((query, params))
        if query in self.fail:
            raise self.fail[query]
        return Rows(self.answers.get(query, []))

    @contextlib.contextmanager
    def transaction(self):
        self.log.append(("BEGIN", None))
        try:
            yield
        except BaseException:
            self.log.append(("ROLLBACK", None))
            raise
        self.log.append(("COMMIT", None))

    @contextlib.contextmanager
    def cursor(self):
        yield self

    def executemany(self, query, rows):
        self.log.append((query, list(rows)))
        if query in self.fail:
            raise self.fail[query]

    def close(self):
        self.closed = True

    def queries(self):
        return [q for q, _ in self.log]


def test_every_statement_is_a_constant_with_bound_parameters():
    conn = ScriptedConnection(answers={cat.ACTIVE: [("outline", 3)], cat.STATUS: [("outline", 2, 5, None)]})
    catalog = cat.Catalog(conn)
    point = uuid.uuid4()
    catalog.setup(*MODEL)
    with catalog.writer("outline"):
        catalog.begin("outline")
        catalog.add("outline", 4, [("d", "T", "/d", "", "f" * 64)], [(point, "d")])
        catalog.publish("outline", 4)
    with catalog.snapshot():
        catalog.active(["outline"])
        catalog.lookup({"outline": 3}, [point])
    catalog.status(["outline"])
    executed = [(q, p) for q, p in conn.log if q not in ("BEGIN", "COMMIT")]
    assert executed and all(q in cat.STATEMENTS for q, _ in executed)
    assert all(p is None or isinstance(p, (tuple, dict, list)) for _, p in executed)
    assert (cat.ADD_DOCUMENT, [("outline", 4, "d", "T", "/d", "", "f" * 64)]) in conn.log
    assert (cat.ADD_PASSAGE, [("outline", 4, point, "d")]) in conn.log
    assert (cat.LOOKUP, ("outline", 3, [point])) in conn.log


def test_setup_runs_in_one_locked_transaction_then_checks_the_model():
    conn = ScriptedConnection()
    cat.Catalog(conn).setup(*MODEL)
    assert conn.queries()[:2] == ["BEGIN", cat.SETUP[0]] and conn.log[1][1] == (cat.SETUP_LOCK,)
    assert conn.queries()[conn.queries().index("COMMIT") - 1] == cat.SETUP[-1]
    assert conn.queries()[-1] == cat.META


@pytest.mark.parametrize("meta", [[], [("other/model", 3072)], [(MODEL[0], 1536)]])
def test_check_refuses_a_missing_or_different_model(meta):
    with pytest.raises(StoreError, match="another embedding model"):
        cat.Catalog(ScriptedConnection(answers={cat.META: meta})).check(*MODEL)


def test_writer_lock_is_exclusive_and_always_released():
    busy = ScriptedConnection(answers={cat.LOCK: [(False,)]})
    with pytest.raises(StoreBusy):
        with cat.Catalog(busy).writer("outline"):
            pass
    assert cat.UNLOCK not in busy.queries()
    conn = ScriptedConnection()
    with pytest.raises(RuntimeError), cat.Catalog(conn).writer("outline"):
        raise RuntimeError("synthetic")
    (lock_key,), (unlock_key,) = (p for q, p in conn.log if q in (cat.LOCK, cat.UNLOCK))
    assert lock_key == unlock_key and -2**63 <= lock_key < 2**63
    assert cat._lock_key("outline") != cat._lock_key("paperless")


def test_begin_drops_unpublished_generations_but_keeps_the_active_one():
    conn = ScriptedConnection()
    assert cat.Catalog(conn).begin("outline") == (4, 3)
    assert conn.queries() == ["BEGIN", cat.ENSURE_SOURCE, cat.NEXT, cat.DROP_OTHERS, "COMMIT"]
    assert conn.log[3][1] == ("outline", 3)


def test_publish_flips_and_drops_in_one_transaction_or_fails_when_superseded():
    conn = ScriptedConnection()
    assert cat.Catalog(conn).publish("outline", 4) == 7
    assert conn.queries() == ["BEGIN", cat.PUBLISH, cat.DROP_OTHERS, "COMMIT"]
    assert conn.log[1][1] == {"source": "outline", "generation": 4} and conn.log[2][1] == ("outline", 4)
    stale = ScriptedConnection(answers={cat.PUBLISH: []})
    with pytest.raises(StoreError, match="superseded"):
        cat.Catalog(stale).publish("outline", 4)
    assert stale.queries() == ["BEGIN", cat.PUBLISH, "ROLLBACK"]


def test_snapshot_is_one_repeatable_read_read_only_transaction():
    conn = ScriptedConnection()
    with cat.Catalog(conn).snapshot():
        pass
    assert conn.queries() == ["BEGIN", cat.READ_ONLY, "COMMIT"]


def test_database_errors_are_generic_and_unchained():
    secret = "password=synthetic-password host=postgres.knowledge.svc.cluster.local"
    conn = ScriptedConnection(fail={cat.STATUS: psycopg.OperationalError(secret)})
    with pytest.raises(StoreError) as caught:
        cat.Catalog(conn).status(["outline"])
    assert str(caught.value) == "database error" and type(caught.value) is StoreError
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    duplicate = ScriptedConnection(fail={cat.ADD_DOCUMENT: psycopg.errors.UniqueViolation("synthetic")})
    with pytest.raises(StoreInvalid, match="duplicate document"):
        cat.Catalog(duplicate).add("outline", 4, [("d", "", "", "", "f")], [])
    assert duplicate.queries()[-1] == "ROLLBACK"


def test_connect_is_bounded_and_failures_hide_connection_details(monkeypatch):
    seen = {}

    def refuse(**kwargs):
        seen.update(kwargs)
        raise psycopg.OperationalError("connection to synthetic-password failed")

    monkeypatch.setattr(cat.psycopg, "connect", refuse)
    with pytest.raises(StoreError) as caught:
        cat.connect({"host": "h", "port": 5432, "dbname": "d", "user": "u", "password": "synthetic-password"})
    assert "synthetic" not in repr(caught.value) and caught.value.__cause__ is None
    assert seen["autocommit"] is True and seen["connect_timeout"] == 10
    assert "statement_timeout" in seen["options"] and "idle_in_transaction_session_timeout" in seen["options"]


def test_status_rows_and_timestamps():
    synced = datetime.datetime(2026, 12, 17, 20, 30, 5, tzinfo=datetime.timezone(datetime.timedelta(hours=1)))
    conn = ScriptedConnection(answers={cat.STATUS: [("outline", 2, 5, synced)]})
    assert cat.Catalog(conn).status(["outline", "vikunja"]) == {"outline": (2, 5, synced)}
    assert conn.log[-1][1] == (["outline", "vikunja"],)
    assert cat.iso(synced) == "2026-12-17T19:30:05Z" and cat.iso(None) == ""
