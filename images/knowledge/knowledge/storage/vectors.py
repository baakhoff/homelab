"""Qdrant over REST (httpx): one collection with a dense and a BM25 sparse vector per passage.

Point payload: `source`, `doc` (document id), `text` (the passage) and `gens`, the generations of
that source the passage belongs to. Searches filter on (source, active generation) inside both
prefetches and the fused result. Paths are constants; nothing from documents or queries reaches
a URL. Responses are size-capped and errors are content-free.
"""

import json
import math
import uuid

import httpx

from knowledge.storage.common import COLLECTION, DIMENSION, StoreError

BASE = f"/collections/{COLLECTION}"
MAX_RESPONSE = 16 * 1024 * 1024
RRF_K = 60
SLICE = 128  # ids per retrieve or payload request
PAYLOAD = ["source", "doc", "text"]
CONFIG = {
    "vectors": {"dense": {"size": DIMENSION, "distance": "Cosine", "on_disk": True}},
    "sparse_vectors": {"bm25": {"modifier": "idf", "index": {"on_disk": True}}},
    "on_disk_payload": True,
    "hnsw_config": {"on_disk": True},
}
INDEXES = (("source", "keyword"), ("gens", "integer"))


def _source(source):
    return {"key": "source", "match": {"value": source}}


def _generation(generation):
    return {"key": "gens", "match": {"value": generation}}


class Vectors:
    def __init__(self, url: str, key: str):
        self._http = httpx.Client(base_url=url, headers={"api-key": key}, follow_redirects=False, trust_env=False,
                                  timeout=httpx.Timeout(60.0, connect=5.0))

    def close(self):
        self._http.close()

    def _call(self, method: str, path: str, body=None):
        try:
            with self._http.stream(method, BASE + path, json=body) as response:
                data = bytearray()
                for part in response.iter_bytes():
                    data += part
                    if len(data) > MAX_RESPONSE:
                        raise StoreError("vector store error")
                if response.status_code != 200:
                    raise StoreError("vector store error")
            return json.loads(data)["result"]
        except StoreError:
            raise
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise StoreError("vector store error") from None

    def setup(self) -> None:
        if not self._call("GET", "/exists")["exists"]:
            try:
                self._call("PUT", "", CONFIG)
            except StoreError:
                if not self._call("GET", "/exists")["exists"]:
                    raise
        self.check()
        for field, schema in INDEXES:
            self._call("PUT", "/index?wait=true", {"field_name": field, "field_schema": schema})

    def check(self) -> None:
        try:
            params = self._call("GET", "")["config"]["params"]
            dense, bm25 = params["vectors"]["dense"], params["sparse_vectors"]["bm25"]
            ok = dense["size"] == DIMENSION and dense["distance"] == "Cosine" and bm25.get("modifier") == "idf"
        except (KeyError, TypeError):
            ok = False
        if not ok:
            raise StoreError("collection was built with other vector settings")

    def existing(self, source: str, wanted: dict) -> set:
        """Points already stored with exactly the expected payload: {point: (doc id, chunk)}."""
        ids = [str(p) for p in wanted]
        records = []
        for start in range(0, len(ids), SLICE):
            part = self._call("POST", "/points", {"ids": ids[start:start + SLICE], "with_payload": PAYLOAD,
                                                  "with_vector": False})
            records.extend(part if isinstance(part, list) else [])
        found = set()
        for record in records:
            try:
                point = uuid.UUID(record["id"])
                payload = record["payload"]
            except (KeyError, TypeError, ValueError, AttributeError):
                continue
            if point in wanted and payload == {"source": source, "doc": wanted[point][0], "text": wanted[point][1]}:
                found.add(point)
        return found

    def upsert(self, points: list) -> None:
        """points: [(point, dense, sparse, payload)]."""
        body = [{"id": str(p), "vector": {"dense": dense, **({"bm25": sparse} if sparse["indices"] else {})},
                 "payload": payload} for p, dense, sparse, payload in points]
        self._call("PUT", "/points?wait=true", {"points": body})

    def set_generations(self, points: list, generations: list) -> None:
        for start in range(0, len(points), SLICE):
            self._call("POST", "/points/payload?wait=true",
                       {"payload": {"gens": generations}, "points": [str(p) for p in points[start:start + SLICE]]})

    def count(self, source: str, generation: int) -> int:
        result = self._call("POST", "/points/count",
                            {"filter": {"must": [_source(source), _generation(generation)]}, "exact": True})
        count = result["count"] if isinstance(result, dict) else None
        if type(count) is not int:
            raise StoreError("vector store error")
        return count

    def delete_stale(self, source: str, generation: int) -> None:
        self._call("POST", "/points/delete?wait=true",
                   {"filter": {"must": [_source(source)], "must_not": [_generation(generation)]}})

    def query(self, active: dict, dense: list, sparse: dict, limit: int) -> list:
        """Fused hybrid search restricted to the active generations; [(point, score, payload)]."""
        scope = {"must": [{"key": "source", "match": {"any": sorted(active)}}],
                 "should": [{"must": [_source(s), _generation(g)]} for s, g in sorted(active.items())]}
        depth = max(4 * limit, 32)
        if sparse["indices"]:
            body = {"prefetch": [{"query": dense, "using": "dense", "filter": scope, "limit": depth},
                                 {"query": sparse, "using": "bm25", "filter": scope, "limit": depth}],
                    "query": {"rrf": {"k": RRF_K}}}
        else:
            body = {"query": dense, "using": "dense"}
        result = self._call("POST", "/points/query", {**body, "filter": scope, "limit": limit, "with_payload": PAYLOAD})
        hits = []
        try:
            for point in result["points"]:
                score, payload = point["score"], point["payload"]
                if type(score) not in (int, float) or not math.isfinite(score) or not isinstance(payload, dict):
                    raise StoreError("vector store error")
                hits.append((uuid.UUID(point["id"]), float(score), payload))
        except (KeyError, TypeError, ValueError, AttributeError):
            raise StoreError("vector store error") from None
        return hits[:limit]
