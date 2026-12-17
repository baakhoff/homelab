"""Search and retrieve: hybrid candidates from the store, verified against the live source.

A stored passage leaves the service, or reaches the reranker, only when its
document still exists in the source, has the fingerprint the index holds,
still passes the exclusion rules, and still yields that exact passage. The
id, title, link and timestamp come from the live record. Every dependency
answer is checked against its contract; anything else is Unavailable, whose
message is fixed and which carries no cause, so no content can reach a log.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from knowledge.deps import Deps
from knowledge.passages import ContractError, check_document, prepare, valid_timestamp

DIMENSION = 3072
MAX_CANDIDATES = 60
MAX_RECHECKS = 30          # distinct documents re-read from their sources per request
SEARCH_FACTOR, RETRIEVE_FACTOR = 3, 6   # candidates fetched per requested hit
_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")


class Unavailable(Exception):
    """A dependency failed or answered outside its contract."""

    def __init__(self, stage: str):
        super().__init__(f"{stage} unavailable")
        self.stage = stage


@dataclass
class Result:
    hits: list[dict] = field(default_factory=list)
    candidates: int = 0
    checked: int = 0
    dropped: int = 0


@dataclass
class _Live:
    title: str
    url: str
    updated_at: str
    fingerprint: str
    matching: set[str]


def _real(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _call(stage, fn, *args):
    try:
        return fn(*args)
    except Exception:
        raise Unavailable(stage) from None


def find(deps: Deps, query: str, sources: list[str], limit: int, *, rerank: bool) -> Result:
    """The best verified passages for an already validated request."""
    provider = _call("embed", deps.provider)
    vectors = _call("embed", provider.embed, [query])
    if not (isinstance(vectors, list) and len(vectors) == 1 and isinstance(vectors[0], list)
            and len(vectors[0]) == DIMENSION and all(_real(v) for v in vectors[0])):
        raise Unavailable("embed")
    want = min(MAX_CANDIDATES, limit * (RETRIEVE_FACTOR if rerank else SEARCH_FACTOR))
    try:
        with deps.store() as store:
            candidates = store.search(list(sources), query, vectors[0], want)
    except Exception:
        raise Unavailable("store") from None
    _check_candidates(candidates, sources, want)
    adapters = _call("source", deps.sources, list(sources))
    result = Result(candidates=len(candidates))
    verified = _verify(deps, adapters, candidates, result)
    if not rerank:
        result.hits = sorted(verified, key=lambda h: -h["score"])[:limit]
    elif verified:
        texts = [h["text"] for h in verified]
        order = _call("rerank", provider.rerank, query, texts, min(limit, len(texts)))
        result.hits = [{**verified[i], "score": float(s)} for i, s in _check_order(order, len(texts), limit)]
    return result


def _check_candidates(candidates: object, sources: list[str], want: int) -> None:
    if not isinstance(candidates, list) or len(candidates) > want:
        raise Unavailable("store")
    for c in candidates:
        if not (isinstance(c, dict) and c.get("source") in sources and isinstance(c.get("id"), str)
                and _ID.fullmatch(c["id"]) and isinstance(c.get("text"), str)
                and isinstance(c.get("fingerprint"), str) and _real(c.get("score"))):
            raise Unavailable("store")


def _verify(deps: Deps, adapters: dict, candidates: list[dict], result: Result) -> list[dict]:
    """Re-read each candidate's document once (at most MAX_RECHECKS) and keep what still holds."""
    if not isinstance(adapters, dict) or not all(c["source"] in adapters for c in candidates):
        raise Unavailable("source")
    wanted: dict[tuple[str, str], dict[str, set[str]]] = {}
    for c in candidates:
        key = (c["source"], c["id"])
        wanted.setdefault(key, {}).setdefault(c["fingerprint"], set()).add(c["text"])

    live: dict[tuple[str, str], _Live | None] = {}
    out, seen = [], set()
    for c in candidates:
        key = (c["source"], c["id"])
        if key not in live:
            if len(live) >= MAX_RECHECKS:
                result.dropped += 1
                continue
            live[key] = _reread(deps, adapters[key[0]], key, wanted[key])
            result.checked += 1
        entry = live[key]
        identity = (*key, c["text"])
        if (entry is None or c["fingerprint"] != entry.fingerprint or c["text"] not in entry.matching
                or identity in seen):
            result.dropped += 1
            continue
        seen.add(identity)
        out.append({"source": key[0], "id": key[1], "title": entry.title,
                    "text": c["text"], "url": entry.url, "updated_at": entry.updated_at,
                    "score": float(c["score"])})
    return out


def _reread(deps: Deps, adapter, key: tuple[str, str], wanted: dict[str, set[str]]) -> _Live | None:
    """Keep only live metadata and exact candidate passages; release the body before the next read."""
    source, doc_id = key
    doc = _call("source", adapter.get, doc_id)
    if doc is None:
        return None
    try:
        check_document(doc, source)
    except ContractError:
        return None
    if doc["id"] != doc_id:
        return None
    fingerprint = _call("source", deps.fingerprint, doc)
    if not isinstance(fingerprint, str) or fingerprint not in wanted:
        return None
    prepared = prepare(doc)
    matching = wanted[fingerprint].intersection(prepared.passages)
    if not matching:
        return None
    return _Live(prepared.title, doc["url"], doc["updated_at"], fingerprint, matching)


def _check_order(order: object, count: int, limit: int) -> list[tuple[int, float]]:
    if not isinstance(order, list) or not 0 < len(order) <= min(limit, count):
        raise Unavailable("rerank")
    pairs = []
    for pair in order:
        if not (isinstance(pair, (tuple, list)) and len(pair) == 2 and type(pair[0]) is int
                and 0 <= pair[0] < count and _real(pair[1])):
            raise Unavailable("rerank")
        pairs.append((pair[0], pair[1]))
    scores = [s for _, s in pairs]
    if len({i for i, _ in pairs}) != len(pairs) or scores != sorted(scores, reverse=True):
        raise Unavailable("rerank")
    return pairs


def status(deps: Deps, sources: list[str]) -> list[dict]:
    """Index counts for the given sources, in their order, checked against the store contract."""
    try:
        with deps.store() as store:
            rows = store.status(list(sources))
    except Exception:
        raise Unavailable("store") from None
    keys = {"source", "documents", "passages", "synced_at"}
    if not (isinstance(rows, list) and all(isinstance(r, dict) and r.keys() == keys for r in rows)):
        raise Unavailable("store")
    by_source = {r["source"]: r for r in rows}
    if len(rows) != len(sources) or by_source.keys() != set(sources):
        raise Unavailable("store")
    for r in rows:
        if not (type(r["documents"]) is int and type(r["passages"]) is int and r["documents"] >= 0
                and r["passages"] >= 0 and isinstance(r["synced_at"], str) and valid_timestamp(r["synced_at"])):
            raise Unavailable("store")
    return [dict(by_source[s]) for s in sources]
