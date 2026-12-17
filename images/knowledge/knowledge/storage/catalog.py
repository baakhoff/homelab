"""PostgreSQL catalog: document metadata, per-source generations and the published snapshot.

Every statement is a constant with bound parameters. A source's snapshot is the documents and
passages of its `active_generation`; publishing flips that number and drops every other
generation in one transaction. One writer per source is enforced by a session advisory lock.
"""

import contextlib
import datetime
import hashlib

import psycopg
import psycopg.errors

from knowledge.storage.common import StoreBusy, StoreError, StoreInvalid

SETUP_LOCK = 0x6B6E6F776C656467  # "knowledg"
SETUP = (
    "SELECT pg_advisory_xact_lock(%s)",
    """CREATE TABLE IF NOT EXISTS knowledge_meta (
        singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
        model text NOT NULL,
        dimension integer NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS knowledge_sources (
        source text PRIMARY KEY,
        active_generation bigint NOT NULL DEFAULT 0,
        next_generation bigint NOT NULL DEFAULT 0,
        documents integer NOT NULL DEFAULT 0,
        passages integer NOT NULL DEFAULT 0,
        synced_at timestamptz)""",
    """CREATE TABLE IF NOT EXISTS knowledge_documents (
        source text NOT NULL,
        generation bigint NOT NULL,
        id text NOT NULL,
        title text NOT NULL,
        url text NOT NULL,
        updated_at text NOT NULL,
        fingerprint text NOT NULL,
        PRIMARY KEY (source, generation, id))""",
    """CREATE TABLE IF NOT EXISTS knowledge_passages (
        source text NOT NULL,
        generation bigint NOT NULL,
        point uuid NOT NULL,
        id text NOT NULL,
        PRIMARY KEY (source, generation, point),
        FOREIGN KEY (source, generation, id) REFERENCES knowledge_documents ON DELETE CASCADE)""",
    "CREATE INDEX IF NOT EXISTS knowledge_passages_document ON knowledge_passages (source, generation, id)",
    "INSERT INTO knowledge_meta (model, dimension) VALUES (%s, %s) ON CONFLICT (singleton) DO NOTHING",
)
META = "SELECT model, dimension FROM knowledge_meta"
LOCK = "SELECT pg_try_advisory_lock(%s)"
UNLOCK = "SELECT pg_advisory_unlock(%s)"
ENSURE_SOURCE = "INSERT INTO knowledge_sources (source) VALUES (%s) ON CONFLICT (source) DO NOTHING"
NEXT = """UPDATE knowledge_sources SET next_generation = next_generation + 1 WHERE source = %s
    RETURNING next_generation, active_generation"""
DROP_OTHERS = "DELETE FROM knowledge_documents WHERE source = %s AND generation <> %s"
ADD_DOCUMENT = """INSERT INTO knowledge_documents (source, generation, id, title, url, updated_at, fingerprint)
    VALUES (%s, %s, %s, %s, %s, %s, %s)"""
ADD_PASSAGE = """INSERT INTO knowledge_passages (source, generation, point, id) VALUES (%s, %s, %s, %s)
    ON CONFLICT DO NOTHING"""
PUBLISH = """UPDATE knowledge_sources SET active_generation = %(generation)s, synced_at = now(),
    documents = (SELECT count(*) FROM knowledge_documents WHERE source = %(source)s AND generation = %(generation)s),
    passages = (SELECT count(*) FROM knowledge_passages WHERE source = %(source)s AND generation = %(generation)s)
    WHERE source = %(source)s AND next_generation = %(generation)s RETURNING passages"""
READ_ONLY = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
ACTIVE = """SELECT source, active_generation FROM knowledge_sources
    WHERE source = ANY(%s) AND active_generation > 0"""
LOOKUP = """SELECT p.point, d.source, d.id, d.title, d.url, d.updated_at, d.fingerprint
    FROM knowledge_passages p JOIN knowledge_documents d USING (source, generation, id)
    WHERE p.source = %s AND p.generation = %s AND p.point = ANY(%s)"""
STATUS = """SELECT source, documents, passages, synced_at FROM knowledge_sources
    WHERE source = ANY(%s) AND active_generation > 0"""
STATEMENTS = frozenset((*SETUP, META, LOCK, UNLOCK, ENSURE_SOURCE, NEXT, DROP_OTHERS, ADD_DOCUMENT, ADD_PASSAGE,
                        PUBLISH, READ_ONLY, ACTIVE, LOOKUP, STATUS))


def _lock_key(source: str) -> int:
    return int.from_bytes(hashlib.sha256(b"knowledge-writer\0" + source.encode()).digest()[:8], "big", signed=True)


@contextlib.contextmanager
def _errors():
    try:
        yield
    except StoreError:
        raise
    except psycopg.errors.UniqueViolation:
        raise StoreInvalid("duplicate document") from None
    except psycopg.Error:
        raise StoreError("database error") from None


def connect(config: dict) -> "Catalog":
    with _errors():
        conn = psycopg.connect(**config, autocommit=True, connect_timeout=10, application_name="knowledge",
                               options="-c statement_timeout=300000 -c idle_in_transaction_session_timeout=300000")
    return Catalog(conn)


class Catalog:
    def __init__(self, conn):
        self._conn = conn

    def close(self):
        with contextlib.suppress(Exception):
            self._conn.close()

    def setup(self, model: str, dimension: int) -> None:
        with _errors(), self._conn.transaction():
            self._conn.execute(SETUP[0], (SETUP_LOCK,))
            for statement in SETUP[1:-1]:
                self._conn.execute(statement)
            self._conn.execute(SETUP[-1], (model, dimension))
        self.check(model, dimension)

    def check(self, model: str, dimension: int) -> None:
        with _errors():
            row = self._conn.execute(META).fetchone()
        if row is None or tuple(row) != (model, dimension):
            raise StoreError("catalog was built for another embedding model")

    @contextlib.contextmanager
    def writer(self, source: str):
        key = _lock_key(source)
        with _errors():
            (locked,) = self._conn.execute(LOCK, (key,)).fetchone()
        if not locked:
            raise StoreBusy("source is being written")
        try:
            yield
        finally:
            with contextlib.suppress(Exception):
                self._conn.execute(UNLOCK, (key,))

    def begin(self, source: str) -> tuple[int, int]:
        """Allocate a fresh generation and drop unpublished leftovers; returns (new, active)."""
        with _errors(), self._conn.transaction():
            self._conn.execute(ENSURE_SOURCE, (source,))
            generation, active = self._conn.execute(NEXT, (source,)).fetchone()
            self._conn.execute(DROP_OTHERS, (source, active))
        return generation, active

    def add(self, source: str, generation: int, documents: list, passages: list) -> None:
        with _errors(), self._conn.transaction(), self._conn.cursor() as cur:
            if documents:
                cur.executemany(ADD_DOCUMENT, [(source, generation, *row) for row in documents])
            if passages:
                cur.executemany(ADD_PASSAGE, [(source, generation, point, doc_id) for point, doc_id in passages])

    def publish(self, source: str, generation: int) -> int:
        """Make `generation` the source's snapshot and drop all others; returns its passage count."""
        with _errors(), self._conn.transaction():
            row = self._conn.execute(PUBLISH, {"source": source, "generation": generation}).fetchone()
            if row is None:
                raise StoreError("snapshot was superseded")
            self._conn.execute(DROP_OTHERS, (source, generation))
        return row[0]

    @contextlib.contextmanager
    def snapshot(self):
        """One consistent read-only view for the active generations and the hits' metadata."""
        with _errors(), self._conn.transaction():
            self._conn.execute(READ_ONLY)
            yield

    def active(self, sources: list) -> dict:
        with _errors():
            return dict(self._conn.execute(ACTIVE, (list(sources),)).fetchall())

    def lookup(self, active: dict, points: list) -> dict:
        found = {}
        with _errors():
            for source, generation in active.items():
                for row in self._conn.execute(LOOKUP, (source, generation, list(points))).fetchall():
                    found[row[0]] = tuple(row[1:])
        return found

    def status(self, sources: list) -> dict:
        with _errors():
            rows = self._conn.execute(STATUS, (list(sources),)).fetchall()
        return {source: (documents, passages, synced_at) for source, documents, passages, synced_at in rows}


def iso(moment) -> str:
    if not isinstance(moment, datetime.datetime):
        return ""
    return moment.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
