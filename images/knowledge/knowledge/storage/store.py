"""Store: the published per-source snapshot in PostgreSQL plus its vectors in Qdrant."""

import datetime
import hashlib
import json
import os
import re
import urllib.parse
import uuid
from typing import NamedTuple

from knowledge.passages import clean_title
from knowledge.storage import catalog, sparse
from knowledge.storage.common import (
    DIMENSION,
    EMBEDDING_MODEL,
    FIELDS,
    StoreBusy,
    StoreError,
    StoreInvalid,
    unit_vector,
)
from knowledge.storage.vectors import Vectors

MAX_TEXT_BYTES = 1 << 20  # the adapter cap on `text` (1 MiB UTF-8), checked before hashing
MAX_CHUNK = 1600
MAX_URL = 2048
_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_URL = re.compile(r"/[A-Za-z0-9/._~-]*")
_ISO = re.compile(r"(\d{4})-(\d\d)-(\d\d)(?:[T ](\d\d):(\d\d)(?::(\d\d)(?:\.\d{1,9})?)?(?:Z|[+-](\d\d):?(\d\d))?)?",
                  re.ASCII)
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
READ_ATTEMPTS = 3


def fingerprint(doc: dict) -> str:
    """SHA-256 over the six adapter fields (never the chunks); `text` over 1 MiB is refused unhashed."""
    if not isinstance(doc, dict) or not all(isinstance(doc.get(k), str) for k in FIELDS):
        raise StoreInvalid("invalid document")
    text = doc["text"]
    if len(text) > MAX_TEXT_BYTES or len(text.encode("utf-8", "surrogatepass")) > MAX_TEXT_BYTES:
        raise StoreInvalid("invalid document")
    return hashlib.sha256(json.dumps([doc[k] for k in FIELDS]).encode("ascii")).hexdigest()


def passage_key(model: str, source: str, doc_id: str, title: str, chunk: str) -> uuid.UUID:
    """Content address of one embedded passage: same inputs, same vector. Decides reuse."""
    key = json.dumps([model, source, doc_id, title, chunk]).encode("ascii")
    return uuid.UUID(bytes=hashlib.sha256(key).digest()[:16])


def point_id(key: uuid.UUID, generation: int) -> uuid.UUID:
    """The Qdrant point holding passage `key` in one generation; no two generations share a point."""
    return uuid.UUID(bytes=hashlib.sha256(f"{key}:{generation}".encode("ascii")).digest()[:16])


def embed_input(title: str, chunk: str) -> str:
    return f"{title}\n\n{chunk}" if title else chunk


class Prepared(NamedTuple):
    row: tuple  # (id, title, url, updated_at, fingerprint)
    title: str
    points: list  # [(passage key, chunk)], distinct, in first-seen order


def _utf8(value: str) -> int:
    """UTF-8 length; lone surrogates cannot be stored or embedded, so they are invalid."""
    try:
        return len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise StoreInvalid("invalid document") from None


def _safe_url(url: str) -> bool:
    return url == "" or (len(url) <= MAX_URL and bool(_URL.fullmatch(url)) and not url.startswith("//")
                         and not {".", ".."} & set(url.split("/")))


def _timestamp(value: str) -> bool:
    """Empty, or an ISO 8601 date or timestamp that names a real moment (no 24:00, leap seconds, 0000)."""
    if value == "":
        return True
    match = _ISO.fullmatch(value) if len(value) <= 40 else None
    if match is None:
        return False
    year, month, day, hour, minute, second, zone_hours, zone_minutes = match.groups()
    try:
        datetime.date(int(year), int(month), int(day))
        if hour is not None:
            datetime.time(int(hour), int(minute), int(second or 0))
    except ValueError:
        return False
    return zone_hours is None or (int(zone_hours) < 24 and int(zone_minutes) < 60)


def prepare(source: str, doc: dict) -> Prepared | None:
    """Validate one adapter document plus `chunks`; None when it has no chunks to index."""
    if not isinstance(doc, dict) or set(doc) != {*FIELDS, "chunks"} or doc["source"] != source:
        raise StoreInvalid("invalid document")
    fp = fingerprint(doc)
    doc_id, title, url, updated_at, chunks = doc["id"], doc["title"], doc["url"], doc["updated_at"], doc["chunks"]
    _utf8(title)
    _utf8(doc["text"])
    if (not _ID.fullmatch(doc_id) or len(title) > 256 or not _safe_url(url) or not _timestamp(updated_at)
            or not isinstance(chunks, list)):
        raise StoreInvalid("invalid document")
    # Keep the fingerprint over the original adapter fields, not the display title.
    title = clean_title(title)
    points = {}
    for chunk in chunks:
        if not isinstance(chunk, str) or not chunk.strip() or len(chunk) > MAX_CHUNK:
            raise StoreInvalid("invalid document")
        _utf8(chunk)
        points.setdefault(passage_key(EMBEDDING_MODEL, source, doc_id, title, chunk), chunk)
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
    search() and status() read only the published snapshots. Store failures raise StoreError;
    exceptions from the documents iterable or `embed` propagate unchanged. A failure before
    attempting publish leaves the old snapshot in place. A publish error may leave the commit
    outcome unknown; StoreCleanupError means publish was acknowledged but cleanup failed.
    """

    _connect = staticmethod(catalog.connect)
    _DONOR_PASSAGES = 32  # at most two donor generations, fitting one 64-id retrieve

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
        """Publish `documents` as the complete snapshot of `source`, embedding only new passages.

        The attempt writes only points of its own, never reused, generation; vectors of unchanged
        passages are copied from the active generation or the previous attempt. After the flip it
        deletes only older generations, so a writer that lost its lock cannot touch a newer one.
        """
        from knowledge.storage.common import StoreCleanupError

        _check_sources([source])
        if not callable(embed):
            raise StoreInvalid("invalid embed function")
        db, vectors = self._open()
        with db.writer(source):
            generation, active = db.begin(source)
            donors = sorted({active, generation - 1} - {0})
            vectors.drop_generation(source, generation)
            rows, passages, document_count, expected = [], [], 0, 0
            for doc in documents:
                item = prepare(source, doc)
                if item is None:
                    continue
                rows.append(item.row)  # continuations use the row already written
                expected += len(item.points)
                start = 0
                while start < len(item.points):
                    stop = start + BATCH_POINTS - len(passages)
                    passages.extend((key, (item.row[0], item.title, chunk)) for key, chunk in item.points[start:stop])
                    start = stop
                    document_count += 1  # a continuation also takes a document slot
                    if len(passages) == BATCH_POINTS or document_count == BATCH_DOCUMENTS:
                        self._write(source, generation, donors, rows, dict(passages), embed)
                        rows, passages, document_count = [], [], 0
            if passages:
                self._write(source, generation, donors, rows, dict(passages), embed)
            if vectors.count(source, generation) != expected:
                raise StoreError("vector store is incomplete")
            db.publish(source, generation)
            try:
                vectors.drop_older(source, generation)
            except Exception:  # noqa: BLE001 - only this post-publish step can be classified as cleanup
                error = StoreCleanupError("snapshot published; vector cleanup failed")
            else:
                return
            # Raise outside the handler so the cleanup error does not retain upstream details.
            raise error from None

    def _write(self, source, generation, donors, rows, wanted, embed):
        self._catalog.add(source, generation, rows,
                          [(point_id(key, generation), doc_id) for key, (doc_id, _, _) in wanted.items()])
        keys = list(wanted)
        missing = []
        for start in range(0, len(keys), self._DONOR_PASSAGES):
            part = keys[start:start + self._DONOR_PASSAGES]
            reused = self._reusable(source, donors, {key: wanted[key] for key in part})
            self._upsert(source, generation, wanted, [(key, reused[key]) for key in part if key in reused])
            missing.extend(key for key in part if key not in reused)
            del reused  # release dense vectors before fetching the next donor window
        for start in range(0, len(missing), EMBED_BATCH):
            part = missing[start:start + EMBED_BATCH]
            dense = _embeddings(embed([embed_input(wanted[k][1], wanted[k][2]) for k in part]), len(part))
            self._upsert(source, generation, wanted, list(zip(part, dense, strict=True)))

    def _reusable(self, source, donors, wanted) -> dict:
        """{passage key: unit vector} for passages stored intact in a donor generation."""
        if not donors:
            return {}
        asked = {point_id(key, g): key for key in wanted for g in donors}
        reused = {}
        for point, (payload, dense) in self._vectors.fetch(list(asked)).items():
            key = asked.get(point)
            if key is None or key in reused:
                continue
            doc_id, _, chunk = wanted[key]
            vector = unit_vector(dense)
            if payload == {"source": source, "doc": doc_id, "text": chunk} and vector is not None:
                reused[key] = vector
        return reused

    def _upsert(self, source, generation, wanted, pairs):
        for start in range(0, len(pairs), EMBED_BATCH):
            self._vectors.upsert([
                (point_id(key, generation), dense, sparse.encode(embed_input(title, chunk)),
                 {"source": source, "gen": generation, "doc": doc_id, "text": chunk})
                for key, dense in pairs[start:start + EMBED_BATCH]
                for doc_id, title, chunk in (wanted[key],)])

    def search(self, sources: list, query: str, vector: list, limit: int) -> list:
        """Hits from the published snapshots. A query that crosses a publish is run again on the new
        snapshot, at most READ_ATTEMPTS times; then StoreBusy."""
        sources = _check_sources(sources)
        if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY:
            raise StoreInvalid("invalid query")
        dense = unit_vector(vector)
        if dense is None:
            raise StoreInvalid("invalid query vector")
        if type(limit) is not int or not 1 <= limit <= 60:
            raise StoreInvalid("invalid limit")
        db, vectors = self._open()
        terms = sparse.encode(query, query=True)
        for _ in range(READ_ATTEMPTS):
            active = db.active(sources)
            if not active:
                return []
            found = vectors.query(active, dense, terms, limit)
            with db.snapshot():
                if db.active(sources) != active:
                    continue  # generations only grow: unchanged numbers mean nothing was published
                rows = db.lookup(active, [point for point, _, _ in found])
            return _hits(active, found, rows)
        raise StoreBusy("search kept crossing publishes")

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


def _hits(active: dict, found: list, rows: dict) -> list:
    """Hits whose point, payload and passage text all agree with the published catalog."""
    hits = []
    for point, score, payload in found:
        row = rows.get(point)
        text = payload.get("text")
        if row is None or not isinstance(text, str) or not text.strip() or len(text) > MAX_CHUNK:
            continue
        src, doc_id, title, url, updated_at, fp = row
        if (payload.get("source"), payload.get("doc")) != (src, doc_id) or src not in active or \
                point_id(passage_key(EMBEDDING_MODEL, src, doc_id, title, text), active[src]) != point:
            continue
        hits.append({"source": src, "id": doc_id, "title": title, "text": text, "url": url,
                     "updated_at": updated_at, "score": score, "fingerprint": fp})
    hits.sort(key=lambda hit: -hit["score"])
    return hits


def _check_sources(sources) -> list:
    if (not isinstance(sources, list) or not 1 <= len(sources) <= MAX_SOURCES
            or not all(isinstance(s, str) and _SOURCE.fullmatch(s) for s in sources)
            or len(set(sources)) != len(sources)):
        raise StoreInvalid("invalid sources")
    return list(sources)


def _embeddings(result, count) -> list:
    if not isinstance(result, list) or len(result) != count:
        raise StoreError("invalid embedding")
    vectors = [unit_vector(v) for v in result]
    if any(v is None for v in vectors):
        raise StoreError("invalid embedding")
    return vectors
