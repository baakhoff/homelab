"""Store: the published per-source snapshot in PostgreSQL plus its vectors in Qdrant."""

import hashlib
import json
import math
import os
import re
import urllib.parse
import uuid
from typing import NamedTuple

from knowledge.storage import catalog, sparse
from knowledge.storage.common import DIMENSION, EMBEDDING_MODEL, FIELDS, StoreError, StoreInvalid
from knowledge.storage.vectors import Vectors

MAX_TEXT_BYTES = 16 * 1024 * 1024  # `text` is only hashed; the bound keeps hashing finite
MAX_CHUNK = 1600
MAX_URL = 2048
_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_URL = re.compile(r"/[A-Za-z0-9/._~-]*")
_ISO = re.compile(r"\d{4}-\d\d-\d\d(?:[T ]\d\d:\d\d(?::\d\d(?:\.\d{1,9})?)?)?(?:Z|[+-]\d\d:?\d\d)?", re.ASCII)
_PORT = re.compile(r"[0-9]{1,5}")
_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,252})")
_NAME = re.compile(r"[A-Za-z0-9_]{1,63}")
_KEY = re.compile(r"[\x21-\x7e]+")
_SOURCE = re.compile(r"[a-z][a-z0-9_]{0,31}")
MAX_SOURCES = 32
MAX_QUERY = 512
EMBED_BATCH = 16
BATCH_POINTS = 128
BATCH_DOCUMENTS = 64


def fingerprint(doc: dict) -> str:
    """SHA-256 over the six adapter fields (never the chunks)."""
    if not isinstance(doc, dict) or not all(isinstance(doc.get(k), str) for k in FIELDS):
        raise StoreInvalid("invalid document")
    return hashlib.sha256(json.dumps([doc[k] for k in FIELDS]).encode("ascii")).hexdigest()


def point_id(model: str, source: str, doc_id: str, title: str, chunk: str) -> uuid.UUID:
    """Content address of one embedded passage: same inputs, same vector, same point."""
    key = json.dumps([model, source, doc_id, title, chunk]).encode("ascii")
    return uuid.UUID(bytes=hashlib.sha256(key).digest()[:16])


def embed_input(title: str, chunk: str) -> str:
    return f"{title}\n\n{chunk}" if title else chunk


class Prepared(NamedTuple):
    row: tuple  # (id, title, url, updated_at, fingerprint)
    title: str
    points: list  # [(point UUID, chunk)], distinct, in first-seen order


def _utf8(value: str) -> int:
    """UTF-8 length; lone surrogates cannot be stored or embedded, so they are invalid."""
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise StoreInvalid("invalid document") from None


def _safe_url(url: str) -> bool:
    return url == "" or (len(url) <= MAX_URL and bool(_URL.fullmatch(url)) and not url.startswith("//")
                         and not {".", ".."} & set(url.split("/")))


def prepare(source: str, doc: dict) -> Prepared | None:
    """Validate one adapter document plus `chunks`; None when it has no chunks to index."""
    if not isinstance(doc, dict) or set(doc) != {*FIELDS, "chunks"} or doc["source"] != source:
        raise StoreInvalid("invalid document")
    fp = fingerprint(doc)
    doc_id, title, url, updated_at, chunks = doc["id"], doc["title"], doc["url"], doc["updated_at"], doc["chunks"]
    _utf8(title)
    if (not _ID.fullmatch(doc_id) or len(title) > 256 or not _safe_url(url)
            or not (updated_at == "" or len(updated_at) <= 40 and _ISO.fullmatch(updated_at))
            or _utf8(doc["text"]) > MAX_TEXT_BYTES or not isinstance(chunks, list)):
        raise StoreInvalid("invalid document")
    points = {}
    for chunk in chunks:
        if not isinstance(chunk, str) or not chunk.strip() or len(chunk) > MAX_CHUNK:
            raise StoreInvalid("invalid document")
        _utf8(chunk)
        points.setdefault(point_id(EMBEDDING_MODEL, source, doc_id, title, chunk), chunk)
    if not points:
        return None
    return Prepared((doc_id, title, url, updated_at, fp), title, list(points.items()))


def read_config(env) -> tuple[dict, tuple[str, str]]:
    """PostgreSQL connection arguments and (Qdrant base URL, API key) from the environment."""
    def need(key, pattern=None):
        value = env.get(key, "")
        if not value or (pattern and not pattern.fullmatch(value)):
            raise StoreError(f"invalid store configuration: {key}")
        return value

    port = env.get("PGPORT") or "5432"
    if not _PORT.fullmatch(port) or not 0 < int(port) < 65536:
        raise StoreError("invalid store configuration: PGPORT")
    pg = {"host": need("PGHOST", _HOST), "port": int(port), "dbname": need("PGDATABASE", _NAME),
          "user": need("PGUSER", _NAME), "password": need("PGPASSWORD")}
    raw = need("QDRANT_URL")
    try:
        url = urllib.parse.urlsplit(raw)
        url_port = url.port
    except ValueError:
        raise StoreError("invalid store configuration: QDRANT_URL") from None
    if (url.scheme not in ("http", "https") or not url.hostname or not _HOST.fullmatch(url.hostname)
            or url.username or url.password or url.path not in ("", "/") or url.query or url.fragment
            or "?" in raw or "#" in raw):
        raise StoreError("invalid store configuration: QDRANT_URL")
    base = f"{url.scheme}://{url.hostname}" + (f":{url_port}" if url_port else "")
    return pg, (base, need("QDRANT_API_KEY", _KEY))


class Store:
    """Context manager over one PostgreSQL connection and one Qdrant HTTP client. Not thread-safe.

    setup() creates both stores idempotently; replace() publishes a complete per-source snapshot;
    search() and status() read only the published snapshots. Failures raise StoreError (StoreBusy,
    StoreInvalid); exceptions from the documents iterable or `embed` propagate unchanged. Either way
    the previously published snapshot stays in place.
    """

    _connect = staticmethod(catalog.connect)

    def __init__(self):
        self._pg, self._qdrant = read_config(os.environ)
        self._catalog = self._vectors = None
        self._checked = False

    def __enter__(self):
        if self._catalog is not None:
            raise StoreError("store is already open")
        self._catalog = self._connect(self._pg)
        self._vectors = Vectors(*self._qdrant)
        self._checked = False
        return self

    def __exit__(self, *exc):
        db, vectors = self._catalog, self._vectors
        self._catalog = self._vectors = None
        if vectors is not None:
            vectors.close()
        if db is not None:
            db.close()
        return False

    def _open(self, check=True):
        if self._catalog is None:
            raise StoreError("store is not open")
        if check and not self._checked:
            self._catalog.check(EMBEDDING_MODEL, DIMENSION)
            self._vectors.check()
            self._checked = True
        return self._catalog, self._vectors

    def setup(self) -> None:
        db, vectors = self._open(check=False)
        db.setup(EMBEDDING_MODEL, DIMENSION)
        vectors.setup()
        self._checked = True

    def replace(self, source: str, documents, embed) -> None:
        """Publish `documents` as the complete snapshot of `source`, embedding only new passages."""
        _check_sources([source])
        if not callable(embed):
            raise StoreInvalid("invalid embed function")
        db, vectors = self._open()
        with db.writer(source):
            generation, active = db.begin(source)
            batch, size, expected = [], 0, 0
            for doc in documents:
                item = prepare(source, doc)
                if item is None:
                    continue
                batch.append(item)
                size += len(item.points)
                expected += len(item.points)
                if size >= BATCH_POINTS or len(batch) >= BATCH_DOCUMENTS:
                    self._write(source, generation, active, batch, embed)
                    batch, size = [], 0
            if batch:
                self._write(source, generation, active, batch, embed)
            if vectors.count(source, generation) != expected:
                raise StoreError("vector store is incomplete")
            db.publish(source, generation)
            vectors.delete_stale(source, generation)

    def _write(self, source, generation, active, batch, embed):
        db, vectors = self._catalog, self._vectors
        db.add(source, generation, [item.row for item in batch],
               [(point, item.row[0]) for item in batch for point, _ in item.points])
        wanted = {point: (item.row[0], chunk) for item in batch for point, chunk in item.points}
        titles = {point: item.title for item in batch for point, _ in item.points}
        published = set(db.lookup({source: active}, list(wanted))) if active else set()
        reusable = vectors.existing(source, wanted)

        def generations(point):
            return sorted({generation, active} if point in published else {generation})

        missing = [point for point in wanted if point not in reusable]
        for start in range(0, len(missing), EMBED_BATCH):
            part = missing[start:start + EMBED_BATCH]
            texts = [embed_input(titles[p], wanted[p][1]) for p in part]
            dense = _embeddings(embed(texts), len(part))
            vectors.upsert([(p, d, sparse.encode(t), {"source": source, "doc": wanted[p][0], "text": wanted[p][1],
                                                     "gens": generations(p)})
                            for p, d, t in zip(part, dense, texts, strict=True)])
        vectors.set_generations([p for p in reusable if p in published], sorted({generation, active}))
        vectors.set_generations([p for p in reusable if p not in published], [generation])

    def search(self, sources: list, query: str, vector: list, limit: int) -> list:
        sources = _check_sources(sources)
        if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY:
            raise StoreInvalid("invalid query")
        dense = _vector(vector, StoreInvalid("invalid query vector"))
        if type(limit) is not int or not 1 <= limit <= 60:
            raise StoreInvalid("invalid limit")
        db, vectors = self._open()
        with db.snapshot():
            active = db.active(sources)
            if not active:
                return []
            found = vectors.query(active, dense, sparse.encode(query, query=True), limit)
            rows = db.lookup(active, [point for point, _, _ in found])
        hits = []
        for point, score, payload in found:
            row = rows.get(point)
            text = payload.get("text")
            if row is None or not isinstance(text, str) or not text.strip() or len(text) > MAX_CHUNK:
                continue
            src, doc_id, title, url, updated_at, fp = row
            if (payload.get("source"), payload.get("doc")) != (src, doc_id) or src not in active or \
                    point_id(EMBEDDING_MODEL, src, doc_id, title, text) != point:
                continue
            hits.append({"source": src, "id": doc_id, "title": title, "text": text, "url": url,
                         "updated_at": updated_at, "score": score, "fingerprint": fp})
        hits.sort(key=lambda hit: -hit["score"])
        return hits

    def status(self, sources: list) -> list:
        sources = _check_sources(sources)
        db, _ = self._open()
        rows = db.status(sources)
        result = []
        for source in sources:
            documents, passages, synced_at = rows.get(source, (0, 0, None))
            result.append({"source": source, "documents": int(documents), "passages": int(passages),
                           "synced_at": catalog.iso(synced_at)})
        return result


def _check_sources(sources) -> list:
    if (not isinstance(sources, list) or not 1 <= len(sources) <= MAX_SOURCES
            or not all(isinstance(s, str) and _SOURCE.fullmatch(s) for s in sources)
            or len(set(sources)) != len(sources)):
        raise StoreInvalid("invalid sources")
    return list(sources)


def _vector(value, error) -> list:
    if (not isinstance(value, (list, tuple)) or len(value) != DIMENSION
            or not all(type(x) in (int, float) and math.isfinite(x) for x in value)):
        raise error
    return [float(x) for x in value]


def _embeddings(result, count) -> list:
    if not isinstance(result, list) or len(result) != count:
        raise StoreError("invalid embedding")
    return [_vector(v, StoreError("invalid embedding")) for v in result]
