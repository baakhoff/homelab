"""Loopback test doubles for the storage suite.

FakeQdrant is a real HTTP server on 127.0.0.1 speaking the subset of the Qdrant v1.16 REST API the
store uses, strict about request shapes so a malformed request fails here as it would there.
FakeCatalogDB is an in-memory stand-in for the PostgreSQL catalog with the same semantics; the same
behaviour suite runs against real PostgreSQL and Qdrant in CI, which keeps the doubles honest.
The fake breaks ties by point id; real Qdrant defines no tie order, so tests must not rely on one.
"""

import contextlib
import datetime
import json
import math
import threading
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from knowledge.storage import StoreBusy, StoreError, StoreInvalid


class BadRequest(Exception):
    pass


def _listify(value):
    return [] if value is None else value if isinstance(value, list) else [value]


def _matches(flt, point):
    if not flt:
        return True
    if not isinstance(flt, dict) or set(flt) - {"must", "should", "must_not"}:
        raise BadRequest("filter")
    should = _listify(flt.get("should"))
    return (all(_condition(c, point) for c in _listify(flt.get("must")))
            and (not should or any(_condition(c, point) for c in should))
            and not any(_condition(c, point) for c in _listify(flt.get("must_not"))))


def _condition(cond, point):
    if "key" in cond and "range" in cond:
        value, bounds = point["payload"].get(cond["key"]), cond["range"]
        if set(cond) != {"key", "range"} or not bounds or set(bounds) - {"lt", "gt", "lte", "gte"} or not all(
                type(b) in (int, float) for b in bounds.values()):
            raise BadRequest("range")
        tests = {"lt": lambda v, b: v < b, "gt": lambda v, b: v > b, "lte": lambda v, b: v <= b,
                 "gte": lambda v, b: v >= b}
        return type(value) in (int, float) and all(tests[op](value, b) for op, b in bounds.items())
    if "key" in cond:
        value = point["payload"].get(cond["key"])
        values = value if isinstance(value, list) else [value]
        match = cond.get("match") or {}
        if set(cond) != {"key", "match"} or len(match) != 1:
            raise BadRequest("condition")
        if "value" in match:
            return match["value"] in values
        if "any" in match and isinstance(match["any"], list) and len(set(match["any"])) == len(match["any"]):
            return any(v in match["any"] for v in values)
        raise BadRequest("match")
    if "has_id" in cond:
        return point["id"] in cond["has_id"]
    return _matches(cond, point)


class FakeQdrant:
    def __init__(self, api_key):
        self.api_key = api_key
        self.collections = {}
        self.requests = []
        self.fail = {}          # (method, path suffix) -> HTTP status, or body -> status|None, to answer instead
        self.result = {}        # (method, path suffix) -> `result`, or body -> result|PASS, to answer with HTTP 200
        self.drop_upserts = False
        self.oversize = False
        self.redirect = False
        self.lock = threading.Lock()
        handler = type("Handler", (_Handler,), {"fake": self})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def start(self):
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()

    def points(self, name="knowledge"):
        return self.collections[name]["points"]

    # --- routes -------------------------------------------------------------------------------

    def handle(self, method, path, body):
        parts = path.strip("/").split("/")
        if parts[0] != "collections" or len(parts) < 2:
            return 404, None
        name, rest = parts[1], "/" + "/".join(parts[2:]) if len(parts) > 2 else ""
        if (method, rest) == ("GET", "/exists"):
            return 200, {"exists": name in self.collections}
        if (method, rest) == ("PUT", ""):
            if name in self.collections:
                return 409, None
            if set(body) - {"vectors", "sparse_vectors", "on_disk_payload", "hnsw_config"}:
                raise BadRequest("collection")
            self.collections[name] = {"config": body, "points": {}, "indexes": {}}
            return 200, True
        coll = self.collections.get(name)
        if coll is None:
            return 404, None
        if (method, rest) == ("GET", ""):
            params = {"vectors": coll["config"]["vectors"], "sparse_vectors": coll["config"].get("sparse_vectors")}
            return 200, {"status": "green", "config": {"params": params}, "payload_schema": coll["indexes"]}
        if (method, rest) == ("PUT", "/index"):
            if body.get("field_schema") not in ("keyword", "integer") or set(body) != {"field_name", "field_schema"}:
                raise BadRequest("index")
            coll["indexes"][body["field_name"]] = {"data_type": body["field_schema"]}
            return 200, {"status": "completed"}
        if (method, rest) == ("PUT", "/points"):
            for point in body["points"]:
                self._check_point(coll, point)
                if not self.drop_upserts:
                    coll["points"][point["id"]] = {"id": point["id"], "vector": point["vector"],
                                                   "payload": dict(point["payload"])}
            return 200, {"status": "completed"}
        if (method, rest) == ("POST", "/points"):
            fields = body.get("with_payload")
            if set(body) - {"ids", "with_payload", "with_vector"}:
                raise BadRequest("retrieve")
            vectors = body.get("with_vector", False)
            if not (vectors is False or (isinstance(vectors, list) and set(vectors) <= {"dense", "bm25"})):
                raise BadRequest("with_vector")
            found = [coll["points"][str(uuid.UUID(i))] for i in body["ids"] if str(uuid.UUID(i)) in coll["points"]]
            return 200, [{"id": p["id"], "payload": {k: p["payload"][k] for k in fields if k in p["payload"]},
                          **({"vector": {n: p["vector"][n] for n in vectors if n in p["vector"]}} if vectors else {})}
                         for p in found]
        if (method, rest) == ("POST", "/points/payload"):
            if set(body) - {"payload", "points", "filter"}:
                raise BadRequest("payload")
            for point in self._select(coll, body):
                point["payload"].update(body["payload"])
            return 200, {"status": "completed"}
        if (method, rest) == ("POST", "/points/count"):
            return 200, {"count": sum(1 for p in coll["points"].values() if _matches(body.get("filter"), p))}
        if (method, rest) == ("POST", "/points/delete"):
            for point in list(self._select(coll, body)):
                del coll["points"][point["id"]]
            return 200, {"status": "completed"}
        if (method, rest) == ("POST", "/points/query"):
            return 200, {"points": self._query(coll, body)}
        return 404, None

    def _select(self, coll, body):
        if "points" in body:
            return [coll["points"][str(i)] for i in body["points"] if str(i) in coll["points"]]
        return [p for p in coll["points"].values() if _matches(body["filter"], p)]

    def _check_point(self, coll, point):
        size = coll["config"]["vectors"]["dense"]["size"]
        dense, sparse = point["vector"]["dense"], point["vector"].get("bm25", {"indices": [], "values": []})
        if (set(point) != {"id", "vector", "payload"} or not {"dense"} <= set(point["vector"]) <= {"dense", "bm25"}
                or len(dense) != size or not all(isinstance(x, (int, float)) and math.isfinite(x) for x in dense)
                or len(sparse["indices"]) != len(sparse["values"])
                or (not sparse["indices"] and "bm25" in point["vector"])
                or len(set(sparse["indices"])) != len(sparse["indices"])):
            raise BadRequest("point")
        uuid.UUID(point["id"])

    def _query(self, coll, body):
        if set(body) - {"prefetch", "query", "using", "filter", "limit", "with_payload"}:
            raise BadRequest("query")
        if "prefetch" not in body:
            if body["using"] != "dense" or not isinstance(body["query"], list):
                raise BadRequest("query")
            fields = body["with_payload"]
            return [{"id": pid, "version": 0, "score": s,
                     "payload": {f: coll["points"][pid]["payload"][f] for f in fields}}
                    for s, pid in self._search(coll, body)]
        if set(body["query"]) != {"rrf"} or "using" in body:
            raise BadRequest("query")
        k = body["query"]["rrf"]["k"]
        if not isinstance(k, int) or k < 1 or not 1 <= len(body["prefetch"]) or any(
                p["limit"] < body["limit"] for p in body["prefetch"]):
            raise BadRequest("rrf")
        fused = {}
        for pre in body["prefetch"]:
            if set(pre) != {"query", "using", "filter", "limit"}:
                raise BadRequest("prefetch")
            for rank, (_, pid) in enumerate(self._search(coll, pre)):
                fused[pid] = fused.get(pid, 0.0) + 1.0 / (k + rank)
        ranked = sorted(((s, pid) for pid, s in fused.items() if _matches(body.get("filter"), coll["points"][pid])),
                        key=lambda item: (-item[0], item[1]))[:body["limit"]]
        fields = body["with_payload"]
        return [{"id": pid, "version": 0, "score": s,
                 "payload": {f: coll["points"][pid]["payload"][f] for f in fields}} for s, pid in ranked]

    def _search(self, coll, pre):
        points = [p for p in coll["points"].values() if _matches(pre["filter"], p)]
        if pre["using"] == "dense":
            query = pre["query"]
            qn = math.sqrt(sum(x * x for x in query))

            def score(p):
                v = p["vector"]["dense"]
                return sum(a * b for a, b in zip(v, query)) / (math.sqrt(sum(x * x for x in v)) * qn)
            scored = [(score(p), p["id"]) for p in points]
        elif pre["using"] == "bm25":
            everything = list(coll["points"].values())
            total = len(everything)

            def idf(index):
                n = sum(1 for p in everything if index in p["vector"].get("bm25", {}).get("indices", []))
                return math.log((total - n + 0.5) / (n + 0.5) + 1.0)
            query = dict(zip(pre["query"]["indices"], pre["query"]["values"]))
            weights = {i: idf(i) * w for i, w in query.items()}
            scored = []
            for p in points:
                bm25 = p["vector"].get("bm25", {"indices": [], "values": []})
                doc = dict(zip(bm25["indices"], bm25["values"]))
                if set(doc) & set(weights):
                    scored.append((sum(weights[i] * doc[i] for i in set(doc) & set(weights)), p["id"]))
        else:
            raise BadRequest("using")
        return sorted(scored, key=lambda item: (-item[0], item[1]))[:pre["limit"]]


PASS = object()  # a `result` rule's answer for "serve this request normally"


def _rule(rule, body):
    return rule(body) if callable(rule) else rule


class _Handler(BaseHTTPRequestHandler):
    fake: FakeQdrant

    def log_message(self, *args):
        pass

    def _serve(self, method):
        fake = self.fake
        url = urllib.parse.urlsplit(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        body = json.loads(raw) if raw else None
        with fake.lock:
            fake.requests.append({"method": method, "path": url.path, "query": url.query, "body": body,
                                  "api_key": self.headers.get("api-key")})
            suffix = url.path.split("/knowledge", 1)[-1]
            if self.headers.get("api-key") != fake.api_key:
                status, result = 401, None
            elif fake.redirect and not url.query.endswith("redirected"):
                self.send_response(307)
                self.send_header("Location", f"{fake.url}{url.path}?redirected")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            elif (method, suffix) in fake.fail and (status := _rule(fake.fail[(method, suffix)], body)):
                result = None
            elif (method, suffix) in fake.result and (answer := _rule(fake.result[(method, suffix)], body)) is not PASS:
                status, result = 200, answer
            else:
                try:
                    status, result = fake.handle(method, url.path, body)
                except (BadRequest, KeyError, TypeError, ValueError, AttributeError):
                    status, result = 400, None
        if fake.oversize and status == 200:
            payload = json.dumps({"result": result, "status": "ok", "padding": "x" * (17 * 1024 * 1024)}).encode()
        elif status == 200:
            payload = json.dumps({"result": result, "status": "ok", "time": 0.001}).encode()
        else:
            payload = json.dumps({"status": {"error": "synthetic failure"}, "time": 0.0}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self._serve("GET")

    def do_PUT(self):
        self._serve("PUT")

    def do_POST(self):
        self._serve("POST")


class FakeCatalogDB:
    """Shared in-memory state; connect() returns one session, like one PostgreSQL connection."""

    def __init__(self):
        self.meta = None
        self.sources = {}
        self.documents = {}   # (source, generation, id) -> row
        self.passages = {}    # (source, generation, point) -> doc id
        self.locks = {}
        self.mutex = threading.RLock()

    def connect(self, config=None):
        return FakeCatalog(self)


class FakeCatalog:
    """One session. close() is also how tests lose it: the server drops its locks, later calls fail."""

    def __init__(self, db):
        self.db = db
        self.closed = False

    def close(self):
        with self.db.mutex:
            self.closed = True
            for source in [s for s, owner in self.db.locks.items() if owner is self]:
                del self.db.locks[source]

    def _ready(self):
        if self.closed or self.db.meta is None:
            raise StoreError("database error")

    def setup(self, model, dimension):
        with self.db.mutex:
            if self.closed:
                raise StoreError("database error")
            if self.db.meta is None:
                self.db.meta = (model, dimension)
        self.check(model, dimension)

    def check(self, model, dimension):
        with self.db.mutex:
            self._ready()
            if self.db.meta != (model, dimension):
                raise StoreError("catalog was built for another embedding model")

    @contextlib.contextmanager
    def writer(self, source):
        with self.db.mutex:
            self._ready()
            if source in self.db.locks:
                raise StoreBusy("source is being written")
            self.db.locks[source] = self
        try:
            yield
        finally:
            with self.db.mutex:
                if self.db.locks.get(source) is self:
                    del self.db.locks[source]

    def _drop(self, source, keep):
        for table in (self.db.documents, self.db.passages):
            for key in [k for k in table if k[0] == source and k[1] != keep]:
                del table[key]

    def begin(self, source):
        with self.db.mutex:
            self._ready()
            row = self.db.sources.setdefault(source, {"active": 0, "next": 0, "documents": 0, "passages": 0,
                                                      "synced_at": None})
            row["next"] += 1
            self._drop(source, row["active"])
            return row["next"], row["active"]

    def add(self, source, generation, documents, passages):
        with self.db.mutex:
            self._ready()
            keys = [(source, generation, d[0]) for d in documents]
            if len(set(keys)) != len(keys) or set(keys) & set(self.db.documents):
                raise StoreInvalid("duplicate document")
            for key, row in zip(keys, documents):
                self.db.documents[key] = row
            for point, doc_id in passages:
                self.db.passages.setdefault((source, generation, point), doc_id)

    def publish(self, source, generation):
        with self.db.mutex:
            self._ready()
            row = self.db.sources[source]
            if row["next"] != generation:
                raise StoreError("snapshot was superseded")
            documents = sum(1 for k in self.db.documents if k[:2] == (source, generation))
            passages = sum(1 for k in self.db.passages if k[:2] == (source, generation))
            row.update(active=generation, documents=documents, passages=passages,
                       synced_at=datetime.datetime.now(datetime.UTC))
            self._drop(source, generation)
            return passages

    @contextlib.contextmanager
    def snapshot(self):
        with self.db.mutex:
            self._ready()
            yield

    def active(self, sources):
        with self.db.mutex:
            self._ready()
            return {s: self.db.sources[s]["active"] for s in sources
                    if s in self.db.sources and self.db.sources[s]["active"] > 0}

    def lookup(self, active, points):
        found = {}
        with self.db.mutex:
            self._ready()
            for source, generation in active.items():
                for point in points:
                    doc_id = self.db.passages.get((source, generation, point))
                    if doc_id is not None:
                        found[point] = (source, *self.db.documents[(source, generation, doc_id)])
        return found

    def status(self, sources):
        with self.db.mutex:
            self._ready()
            return {s: (r["documents"], r["passages"], r["synced_at"])
                    for s, r in self.db.sources.items() if s in sources and r["active"]}
