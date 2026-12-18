"""Qdrant over REST (httpx): one collection with a dense and a BM25 sparse vector per passage.

Each point belongs to exactly one generation of one source: payload `source`, `gen`, `doc`
(document id) and `text` (the passage); its id is derived from the passage and the generation,
so an attempt only ever writes its own generation's points. Searches filter on (source, active
generation) inside both prefetches and the fused result. Paths are constants; nothing from
documents or queries reaches a URL. Responses are size-capped, every result shape is checked
and writes must report `completed`; any deviation is one fixed, content-free StoreError.
"""

import json
import math
import uuid

import httpx

from knowledge.storage.common import COLLECTION, DIMENSION, StoreError

BASE = f"/collections/{COLLECTION}"
MAX_RESPONSE = 16 * 1024 * 1024
RRF_K = 60
FETCH = 64  # ids per retrieve: 64 dense vectors stay far below MAX_RESPONSE
PAYLOAD = ["source", "doc", "text"]
CONFIG = {
    "vectors": {"dense": {"size": DIMENSION, "distance": "Cosine", "on_disk": True}},
    "sparse_vectors": {"bm25": {"modifier": "idf", "index": {"on_disk": True}}},
    "on_disk_payload": True,
    "hnsw_config": {"on_disk": True},
}
INDEXES = (("source", "keyword"), ("gen", "integer"))


def _source(source):
    return {"key": "source", "match": {"value": source}}


def _generation(generation):
    return {"key": "gen", "match": {"value": generation}}


def _malformed():
    return StoreError("vector store error")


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
                        raise _malformed()
                if response.status_code != 200:
                    raise _malformed()
            return json.loads(data)["result"]
        except StoreError:
            raise
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise _malformed() from None

    def _update(self, method: str, path: str, body) -> None:
        """A write with wait=true: Qdrant must report it `completed`, not merely `acknowledged`."""
        result = self._call(method, path + "?wait=true", body)
        if not isinstance(result, dict) or result.get("status") != "completed":
            raise _malformed()

    def _exists(self) -> bool:
        result = self._call("GET", "/exists")
        if not isinstance(result, dict) or type(result.get("exists")) is not bool:
            raise _malformed()
        return result["exists"]

    def setup(self) -> None:
        if not self._exists():
            try:
                if self._call("PUT", "", CONFIG) is not True:
                    raise _malformed()
            except StoreError:
                if not self._exists():
                    raise
        self.check()
        for field, schema in INDEXES:
            self._update("PUT", "/index", {"field_name": field, "field_schema": schema})

    def check(self) -> None:
        try:
            params = self._call("GET", "")["config"]["params"]
            dense, bm25 = params["vectors"]["dense"], params["sparse_vectors"]["bm25"]
            ok = dense["size"] == DIMENSION and dense["distance"] == "Cosine" and bm25.get("modifier") == "idf"
        except (KeyError, TypeError):
            ok = False
        if not ok:
            raise StoreError("collection was built with other vector settings")

    def fetch(self, points: list) -> dict:
        """{point: (payload, dense vector or None)} for the stored ones among `points`.

        Shapes are checked here; whether a record may be reused is the caller's decision.
        """
        found = {}
        for start in range(0, len(points), FETCH):
            records = self._call("POST", "/points", {"ids": [str(p) for p in points[start:start + FETCH]],
                                                     "with_payload": PAYLOAD, "with_vector": ["dense"]})
            if not isinstance(records, list):
                raise _malformed()
            for record in records:
                try:
                    point, payload, vector = uuid.UUID(record["id"]), record["payload"], record["vector"]
                except (KeyError, TypeError, ValueError, AttributeError):
                    raise _malformed() from None
                if not isinstance(payload, dict) or not isinstance(vector, dict):
                    raise _malformed()
                found[point] = (payload, vector.get("dense"))
        return found

    def upsert(self, points: list) -> None:
        """points: [(point, dense, sparse, payload)]."""
        body = [{"id": str(p), "vector": {"dense": dense, **({"bm25": sparse} if sparse["indices"] else {})},
                 "payload": payload} for p, dense, sparse, payload in points]
        self._update("PUT", "/points", {"points": body})

    def count(self, source: str, generation: int) -> int:
        result = self._call("POST", "/points/count",
                            {"filter": {"must": [_source(source), _generation(generation)]}, "exact": True})
        count = result.get("count") if isinstance(result, dict) else None
        if type(count) is not int or count < 0:
            raise _malformed()
        return count

    def drop_generation(self, source: str, generation: int) -> None:
        """Delete one generation's points (a fresh attempt starts from none)."""
        self._update("POST", "/points/delete", {"filter": {"must": [_source(source), _generation(generation)]}})

    def drop_older(self, source: str, generation: int) -> None:
        """Delete every generation below `generation`. Generations only grow, so a late call from
        an older writer can never reach a newer snapshot."""
        self._update("POST", "/points/delete",
                     {"filter": {"must": [_source(source), {"key": "gen", "range": {"lt": generation}}]}})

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
        if not isinstance(result, dict) or not isinstance(result.get("points"), list):
            raise _malformed()
        hits = []
        for point in result["points"]:
            try:
                pid, score, payload = uuid.UUID(point["id"]), point["score"], point["payload"]
            except (KeyError, TypeError, ValueError, AttributeError):
                raise _malformed() from None
            if type(score) not in (int, float) or not isinstance(payload, dict):
                raise _malformed()
            try:
                score = float(score)
            except OverflowError:
                raise _malformed() from None
            if not math.isfinite(score):
                raise _malformed()
            hits.append((pid, score, payload))
        return hits[:limit]
