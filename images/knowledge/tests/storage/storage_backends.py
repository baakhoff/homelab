"""Backends for the storage behaviour suite: loopback fakes always, real stores only in CI.

The real backend runs only with KNOWLEDGE_TEST_STORES=true, and only when PGHOST and QDRANT_URL
point at this machine (throwaway CI service containers). It drops the knowledge tables and the
Qdrant collection before each test, so it refuses any other host.
"""

import hashlib
import os
import re
import urllib.parse

import httpx
from storage_fakes import FakeCatalogDB, FakeQdrant

from knowledge.storage import DIMENSION, Store

LOOPBACK = {"127.0.0.1", "localhost", "::1"}
API_KEY = "synthetic-key"
SYNTHETIC_ENV = {
    "PGHOST": "postgres.knowledge.svc.cluster.local",
    "PGPORT": "5432",
    "PGDATABASE": "knowledge",
    "PGUSER": "knowledge",
    "PGPASSWORD": "synthetic-password",
    "QDRANT_API_KEY": API_KEY,
}


def real_stores_enabled() -> bool:
    return os.environ.get("KNOWLEDGE_TEST_STORES") == "true"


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

    def count(self, source):
        body = {"filter": {"must": [{"key": "source", "match": {"value": source}}]}, "exact": True}
        return self.qdrant("POST", "/points/count", body)["count"]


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

    def reset(self):
        self.qdrant_server.collections.clear()
        self.db.__init__()

    def close(self):
        self.http.close()
        self.qdrant_server.stop()


class RealBackend(_Backend):
    def __init__(self):
        import psycopg

        from knowledge.storage.store import read_config
        self.pg, (url, key) = read_config(os.environ)
        if self.pg["host"] not in LOOPBACK or urllib.parse.urlsplit(url).hostname not in LOOPBACK:
            raise RuntimeError("real store tests run only against loopback CI services")
        self.psycopg = psycopg
        self.http = httpx.Client(base_url=url, headers={"api-key": key}, trust_env=False, timeout=30)

    def sql(self, query, params=()):
        with self.psycopg.connect(**self.pg, autocommit=True) as conn:
            conn.execute(query, params)

    def set_model(self, model):
        self.sql("UPDATE knowledge_meta SET model = %s", (model,))

    def reset(self):
        self.sql("DROP TABLE IF EXISTS knowledge_passages, knowledge_documents, knowledge_sources, knowledge_meta")
        if self.http.delete("/collections/knowledge").status_code not in (200, 404):
            raise RuntimeError("could not reset the test collection")

    def close(self):
        self.http.close()


# --- helpers shared by the storage test modules -------------------------------------------------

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
