"""Backends for the storage behaviour suite: loopback fakes always, real stores only in CI.

The real backend drops the knowledge tables and the Qdrant collection before each test, so it
runs only against the disposable CI target agreed with the CI author (DISPOSABLE plus two random
per-run secrets) and only when both KNOWLEDGE_TEST_STORES=true and KNOWLEDGE_TEST_DISPOSABLE=true.
Anything else, including any inherited libpq setting (PGHOSTADDR, PGSERVICE, ...), raises before a
connection is attempted. Every PostgreSQL connection it makes, its own and every Store's, re-checks
the environment and pins the numeric address, so libpq cannot reach another host.
"""

import hashlib
import os
import re

import httpx
from storage_fakes import FakeCatalogDB, FakeQdrant

from knowledge.storage import DIMENSION, Store, catalog
from knowledge.storage.store import read_config

API_KEY = "synthetic-key"
SYNTHETIC_ENV = {
    "PGHOST": "postgres.knowledge.svc.cluster.local",
    "PGPORT": "5432",
    "PGDATABASE": "knowledge",
    "PGUSER": "knowledge",
    "PGPASSWORD": "synthetic-password",
    "QDRANT_API_KEY": API_KEY,
}

FLAGS = ("KNOWLEDGE_TEST_STORES", "KNOWLEDGE_TEST_DISPOSABLE")
DISPOSABLE = {
    "PGHOST": "127.0.0.1",
    "PGPORT": "5432",
    "PGDATABASE": "knowledge_test",
    "PGUSER": "knowledge_test",
    "QDRANT_URL": "http://127.0.0.1:6333",
}
HOSTADDR = "127.0.0.1"
SECRETS = ("PGPASSWORD", "QDRANT_API_KEY")
MIN_SECRET = 16
_SECRET = re.compile(r"[\x21-\x7e]+")
_LIBPQ_ALLOWED = {"PGHOST", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD"}
_TARGET = {"host": DISPOSABLE["PGHOST"], "port": int(DISPOSABLE["PGPORT"]), "dbname": DISPOSABLE["PGDATABASE"],
           "user": DISPOSABLE["PGUSER"]}


def real_stores_requested(env=os.environ) -> bool:
    """Either flag set asks for real stores; RealBackend then insists on the whole contract."""
    return any(env.get(flag) for flag in FLAGS)


def check_disposable_target(env=os.environ) -> None:
    """Raise unless `env` names exactly the disposable CI target. Never connects; never echoes values."""
    if any(env.get(flag) != "true" for flag in FLAGS):
        raise RuntimeError("real store tests need KNOWLEDGE_TEST_STORES=true and KNOWLEDGE_TEST_DISPOSABLE=true")
    for key, value in DISPOSABLE.items():
        if env.get(key) != value:
            raise RuntimeError(f"real store tests need the disposable CI target: {key}")
    for key in SECRETS:
        value = env.get(key, "")
        if len(value) < MIN_SECRET or not _SECRET.fullmatch(value):
            raise RuntimeError(f"real store tests need a random disposable {key}")
    inherited = sorted(key for key in env if key.startswith("PG") and key not in _LIBPQ_ALLOWED)
    if inherited:
        raise RuntimeError("real store tests refuse inherited libpq settings: " + ", ".join(inherited))


def embed_text(text: str) -> list[float]:
    """Deterministic stand-in for the embedding model: hashed bag of words, never all zero."""
    vector = [0.0] * DIMENSION
    for word in re.findall(r"\w+", text.casefold()):
        vector[int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], "big") % (DIMENSION - 1)] += 1.0
    vector[-1] = 0.01
    return vector


class Embedder:
    """Provider.embed stand-in that enforces the provider bounds and records every call."""

    def __init__(self, fail_on_call=None):
        self.calls = []
        self.fail_on_call = fail_on_call

    def __call__(self, texts):
        assert isinstance(texts, list) and 1 <= len(texts) <= 16
        assert all(len(t) <= 2048 and len(t.encode("utf-8")) <= 8000 for t in texts)
        self.calls.append(list(texts))
        if self.fail_on_call == len(self.calls):
            raise RuntimeError("synthetic provider failure")
        return [embed_text(t) for t in texts]

    @property
    def texts(self):
        return [text for call in self.calls for text in call]


class _Backend:
    http: httpx.Client

    def store(self):
        return Store()

    def qdrant(self, method, path, body=None):
        response = self.http.request(method, f"/collections/knowledge{path}", json=body)
        response.raise_for_status()
        return response.json()["result"]

    def count(self, source, generation=None):
        must = [{"key": "source", "match": {"value": source}}]
        if generation is not None:
            must.append({"key": "gen", "match": {"value": generation}})
        return self.qdrant("POST", "/points/count", {"filter": {"must": must}, "exact": True})["count"]

    def generations(self, source, upto=8):
        """{generation: points} for the source's first `upto` generation numbers."""
        return {g: n for g in range(1, upto + 1) if (n := self.count(source, g))}


class FakeBackend(_Backend):
    def __init__(self, monkeypatch):
        self.qdrant_server = FakeQdrant(API_KEY)
        self.qdrant_server.start()
        self.db = FakeCatalogDB()
        for key, value in SYNTHETIC_ENV.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setenv("QDRANT_URL", self.qdrant_server.url)
        monkeypatch.setattr(Store, "_connect", staticmethod(self.db.connect))
        self.http = httpx.Client(base_url=self.qdrant_server.url, headers={"api-key": API_KEY}, trust_env=False)

    def points(self):
        return self.qdrant_server.points()

    def set_model(self, model):
        self.db.meta = (model, self.db.meta[1])

    def disconnect(self, store):
        """Lose the store's database session: its locks go, its later catalog calls fail."""
        store._catalog.close()

    def reset(self):
        self.qdrant_server.collections.clear()
        self.db.__init__()

    def close(self):
        self.http.close()
        self.qdrant_server.stop()


class RealBackend(_Backend):
    def __init__(self, monkeypatch):
        check_disposable_target()
        import psycopg

        self.psycopg = psycopg
        pg, (url, key) = read_config(os.environ)
        self.pg = self._pinned(pg)
        monkeypatch.setattr(Store, "_connect", staticmethod(self._connect))
        self.http = httpx.Client(base_url=url, headers={"api-key": key}, trust_env=False, timeout=30)

    @staticmethod
    def _pinned(config):
        if {k: config.get(k) for k in _TARGET} != _TARGET:
            raise RuntimeError("real store tests need the disposable CI target: PGHOST")
        return {**config, "hostaddr": HOSTADDR}

    def _connect(self, config):
        check_disposable_target()
        return catalog.connect(self._pinned(config))

    def sql(self, query, params=()):
        check_disposable_target()
        with self.psycopg.connect(**self.pg, autocommit=True) as conn:
            cursor = conn.execute(query, params)
            return cursor.fetchall() if cursor.description else None

    def set_model(self, model):
        self.sql("UPDATE knowledge_meta SET model = %s", (model,))

    def disconnect(self, store):
        """Terminate the store's server session and wait until its advisory locks are released."""
        pid = store._catalog._conn.info.backend_pid
        if self.sql("SELECT pg_terminate_backend(%s, 10000)", (pid,)) != [(True,)]:
            raise RuntimeError("could not terminate the test session")

    def reset(self):
        self.sql("DROP TABLE IF EXISTS knowledge_passages, knowledge_documents, knowledge_sources, knowledge_meta")
        if self.http.delete("/collections/knowledge").status_code not in (200, 404):
            raise RuntimeError("could not reset the test collection")

    def close(self):
        self.http.close()


# --- helpers shared by the storage test modules -------------------------------------------------

def ids(hits):
    return [hit["id"] for hit in hits]


def doc(source, doc_id, chunks, title=None, updated_at="2026-12-01T10:00:00Z"):
    return {"source": source, "id": doc_id, "title": f"Title {doc_id}" if title is None else title,
            "text": " ".join(chunks), "url": f"/doc/{doc_id}", "updated_at": updated_at, "chunks": list(chunks)}


def replace(backend, source, docs, embed=None):
    embed = embed or Embedder()
    with backend.store() as store:
        store.replace(source, docs, embed)
    return embed


def search(backend, sources, query, limit=10):
    with backend.store() as store:
        return store.search(sources, query, embed_text(query), limit)


def status(backend, sources):
    with backend.store() as store:
        return store.status(sources)


OUTLINE = [
    doc("outline", "boiler", ["Bleed the radiators before winter.", "Boiler pressure should read 1.5 bar."]),
    doc("outline", "router", ["The router firmware is updated monthly."]),
]
