"""In-memory stand-ins for the provider, storage and source contracts.

Test code only: they follow the written contracts (knowledge.provider,
knowledge.storage, knowledge.sources) closely enough to drive the service
end to end, and record what they were asked so tests can assert on it.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from contextlib import contextmanager

from knowledge.passages import prepare

KEYS = ("source", "id", "title", "text", "url", "updated_at")
DIMENSION = 3072


def fingerprint(doc: dict) -> str:
    return hashlib.sha256(json.dumps([doc[k] for k in KEYS]).encode()).hexdigest()


def document(source="outline", id="doc-1", title="Synthetic note", text="Body text.", url=None, updated_at="2026-12-01T10:00:00Z"):
    return {"source": source, "id": id, "title": title, "text": text,
            "url": f"/doc/{id}" if url is None else url, "updated_at": updated_at}


def terms(text: str) -> set[str]:
    return set(re.findall(r"\w+", text.lower()))


class Source:
    """One adapter: scan() lists every document, get() re-reads one."""

    def __init__(self, name, docs=()):
        self.name = name
        self.docs = {d["id"]: dict(d) for d in docs}
        self.gets: list[str] = []
        self.fail_get = self.fail_scan = None
        self.replace_on_get: dict[str, dict | None] = {}

    def scan(self):
        for n, doc in enumerate(list(self.docs.values())):
            if self.fail_scan is not None and n == self.fail_scan:
                raise RuntimeError("scan failed: canary-scan-content")
            yield dict(doc)

    def get(self, id):
        self.gets.append(id)
        if self.fail_get:
            raise RuntimeError("source unavailable: canary-source-content")
        if id in self.replace_on_get:
            return self.replace_on_get[id]
        doc = self.docs.get(id)
        return dict(doc) if doc else None


class Sources:
    """knowledge.sources.sources(names): adapters for the requested names only."""

    def __init__(self, *adapters):
        self.adapters = {a.name: a for a in adapters}
        self.calls: list[list[str]] = []

    def __call__(self, names):
        self.calls.append(list(names))
        return {n: self.adapters[n] for n in names}


class Provider:
    """knowledge.provider.Provider: deterministic vectors and lexical rerank scores."""

    def __init__(self):
        self.embedded: list[list[str]] = []
        self.reranked: list[tuple[str, list[str], int]] = []
        self.fail = None
        self.rerank_result = None

    def __call__(self):
        return self

    def embed(self, texts):
        if self.fail == "embed":
            raise RuntimeError("provider failed: canary-provider-content")
        assert 1 <= len(texts) <= 16
        self.embedded.append(list(texts))
        out = []
        for t in texts:
            seed = hashlib.sha256(t.encode()).digest()
            out.append([(seed[i % 32] + 1) / 256 for i in range(DIMENSION)])
        return out

    def rerank(self, query, texts, limit):
        if self.fail == "rerank":
            raise RuntimeError("provider failed: canary-provider-content")
        assert 1 <= len(texts) <= 60 and 1 <= limit <= min(10, len(texts))
        self.reranked.append((query, list(texts), limit))
        if self.rerank_result is not None:
            return self.rerank_result
        q = terms(query)
        scored = [(i, len(q & terms(t)) / (1 + len(terms(t)))) for i, t in enumerate(texts)]
        return sorted(scored, key=lambda p: -p[1])[:limit]


class Store:
    """knowledge.storage.Store over a dict shared by every instance of one test."""

    def __init__(self):
        self.index: dict[str, list[dict]] = {}
        self.synced: dict[str, str] = {}
        self.searches: list[tuple[list[str], str, int]] = []
        self.fail = None
        self.override = None
        self.setups = 0

    def __call__(self):
        return self._open()

    @contextmanager
    def _open(self):
        if self.fail == "open":
            raise RuntimeError("store down: canary-store-content")
        yield self

    def setup(self):
        self.setups += 1

    def replace(self, source, documents, embed):
        rows = []
        for doc in documents:
            assert set(doc) == set(KEYS) | {"chunks"} and doc["chunks"]
            assert all(len(c) <= 1600 for c in doc["chunks"])
            for start in range(0, len(doc["chunks"]), 16):
                vectors = embed(doc["chunks"][start:start + 16])
                assert len(vectors) == len(doc["chunks"][start:start + 16])
            stored = {k: doc[k] for k in KEYS}
            rows += [{**stored, "chunk": c, "fingerprint": fingerprint(stored)} for c in doc["chunks"]]
        self.index[source] = rows
        self.synced[source] = "2026-12-17T03:00:00+00:00"

    def search(self, sources, query, vector, limit):
        if self.fail == "search":
            raise RuntimeError("store failed: canary-store-content")
        assert len(vector) == DIMENSION and all(math.isfinite(v) for v in vector)
        assert 1 <= limit <= 60
        self.searches.append((list(sources), query, limit))
        if self.override is not None:
            return self.override
        q = terms(query)
        hits = []
        for source in sources:
            for row in self.index.get(source, []):
                score = len(q & terms(row["chunk"]))
                if score:
                    hits.append({k: row[k] for k in KEYS if k != "text"} | {
                        "text": row["chunk"], "score": float(score), "fingerprint": row["fingerprint"]})
        return sorted(hits, key=lambda h: -h["score"])[:limit]

    def status(self, sources):
        if self.fail == "status":
            raise RuntimeError("store failed: canary-store-content")
        if self.override is not None:
            return self.override
        out = []
        for s in sources:
            rows = self.index.get(s, [])
            out.append({"source": s, "documents": len({r["id"] for r in rows}), "passages": len(rows),
                        "synced_at": self.synced.get(s, "")})
        return out


def indexed(store, *adapters):
    """Index adapters' documents the way sync does: prepare(), then replace()."""
    for adapter in adapters:
        docs = []
        for doc in adapter.docs.values():
            prepared = prepare(doc)
            if prepared.passages:
                docs.append({**doc, "chunks": prepared.passages})
        store.replace(adapter.name, docs, Provider().embed)
