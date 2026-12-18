"""A synthetic lab on one loopback port: the four sources and OpenRouter.

The end-to-end tests hand `Routes` to the real provider and source modules
as their HTTP transport. It sends the five fixed origins to the local server,
keeping each origin in the Host header so the server answers as that
service, and refuses every other destination. Everything served is
synthetic, and every request is recorded for the tests to inspect.
"""
from __future__ import annotations

import hashlib
import json
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import httpx

from knowledge import provider as prov

ORIGINS = {
    "https://openrouter.ai": "openrouter",
    "http://outline.notes.svc.cluster.local": "outline",
    "http://paperless.paperless.svc.cluster.local": "paperless",
    "http://karakeep.karakeep.svc.cluster.local": "karakeep",
    "http://vikunja.vikunja.svc.cluster.local": "vikunja",
}
HOSTS = {urlsplit(origin).hostname: name for origin, name in ORIGINS.items()}
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
SERVICES = ("outline", "paperless", "karakeep", "vikunja")


class Routes(httpx.HTTPTransport):
    """The only way out of a test: the five synthetic origins, on loopback."""

    def __init__(self, port: int):
        super().__init__(retries=0)
        self.port = port

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        origin = f"{url.scheme}://{url.host}" + (f":{url.port}" if url.port else "")
        if origin not in ORIGINS:
            raise httpx.ConnectError("not a synthetic origin", request=request)
        request.url = url.copy_with(scheme="http", host="127.0.0.1", port=self.port)
        return super().handle_request(request)

    # Each client closes its transport when done, and clients overlap across
    # the server's threads: the shared pool lives as long as the world.
    def __enter__(self):
        return self

    def __exit__(self, exc_type=None, exc_value=None, traceback=None) -> None:
        pass

    def close(self) -> None:
        pass

    def shutdown(self) -> None:
        super().close()


def words(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


def vector(text: str) -> list[float]:
    """A deterministic embedding: hashed bag of words, never all zero."""
    out = [0.0] * prov.EMBED_DIM
    for word in words(text):
        out[int.from_bytes(hashlib.sha256(word.encode()).digest()[:4], "big") % (prov.EMBED_DIM - 1)] += 1.0
    out[-1] = 0.01
    return out


def relevance(query: str, text: str) -> float:
    asked, found = set(words(query)), set(words(text))
    return round(len(asked & found) / len(asked), 6) if asked else 0.0


def zdr_listing(embed: bool = True, rerank: bool = True) -> dict:
    """OpenRouter's ZDR list; False marks that model's endpoint as keeping data."""
    return {"data": [
        {"model_id": prov.EMBED_MODEL, "provider_name": "Azure", "tag": "azure", "safety_retention": not embed},
        {"model_id": prov.RERANK_MODEL, "provider_name": "Cohere", "tag": "cohere", "safety_retention": not rerank},
    ]}


class World:
    """Four sources and a provider; tests change the records and failures between calls."""

    def __init__(self):
        self.lock = threading.Lock()
        self.calls: list[dict] = []
        self.records: dict[str, dict[str, dict]] = {name: {} for name in SERVICES}
        self.projects: dict[int, dict] = {}  # Vikunja projects by their own id, not the tasks'
        self.missing: dict[tuple[str, str], int] = {}  # (source, id) -> 403 or 404 on a single read
        self.failing: set[str] = set()  # "outline.get", "paperless.list", "openrouter.embed", ...
        self.zdr = zdr_listing()
        world = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def handle_one(self):
                size = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(size) if size else b""
                url = urlsplit(self.path)
                call = {"service": HOSTS.get(self.headers.get("Host", "").partition(":")[0], ""),
                        "method": self.command, "path": url.path,
                        "query": {k: v[0] for k, v in parse_qs(url.query).items()},
                        "auth": self.headers.get("Authorization", ""), "json": json.loads(raw) if raw else None}
                with world.lock:
                    world.calls.append(call)
                    status, body, headers = world.answer(call)
                data = json.dumps(body).encode()
                self.send_response(status)
                for name, value in {"Content-Type": "application/json", **headers}.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = handle_one

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.routes = Routes(self.server.server_address[1])

    def close(self) -> None:
        self.routes.shutdown()
        self.server.shutdown()
        self.server.server_close()

    # -- what the tests read ------------------------------------------------------------

    def seen(self, service: str, path: str | None = None) -> list[dict]:
        with self.lock:
            return [c for c in self.calls if c["service"] == service and (path is None or c["path"] == path)]

    def forget(self) -> None:
        with self.lock:
            self.calls.clear()

    def embedded(self) -> list[str]:
        return [t for c in self.seen("openrouter", "/api/v1/embeddings") for t in c["json"]["input"]]

    def reranked(self) -> list[str]:
        return [t for c in self.seen("openrouter", "/api/v1/rerank") for t in c["json"]["documents"]]

    # -- the services -------------------------------------------------------------------

    def answer(self, call: dict) -> tuple[int, object, dict]:
        service, path = call["service"], call["path"]
        if service == "openrouter":
            return self._openrouter(call)
        project = re.fullmatch(r"/api/v1/projects/([0-9]+)", path) if service == "vikunja" else None
        if project:  # read live by get, never listed
            found = self.projects.get(int(project.group(1)))
            return (200, found, {}) if found else (404, {"code": 3001, "message": "The project does not exist."}, {})
        name, single = self._route(service, path)
        if name is None:
            return 404, {"error": "no route"}, {}
        if f"{service}.{'list' if single is None else 'get'}" in self.failing:
            return 500, {"error": "synthetic outage"}, {}
        if single is not None:
            single = single or str((call["json"] or {}).get("id"))  # Outline names it in the body
            key = (service, single)
            if key in self.missing or single not in self.records[service]:
                return self.missing.get(key, 404), {"error": "not found"}, {}
            item = self.records[service][single]
            return 200, {"data": item} if service == "outline" else item, {}
        return self._page(service, call)

    def _route(self, service: str, path: str) -> tuple[str | None, str | None]:
        lists = {"outline": "/api/documents.list", "paperless": "/api/documents/",
                 "karakeep": "/api/v1/bookmarks", "vikunja": "/api/v1/tasks"}
        if service not in lists:
            return None, None
        if path == lists[service]:
            return service, None
        single = {"outline": r"/api/documents\.info()", "paperless": r"/api/documents/([0-9]+)/",
                  "karakeep": r"/api/v1/bookmarks/([A-Za-z0-9_-]+)", "vikunja": r"/api/v1/tasks/([0-9]+)"}[service]
        match = re.fullmatch(single, path)
        return (service, match.group(1)) if match else (None, None)

    def _listed(self, service: str) -> list[dict]:
        items = list(self.records[service].values())
        if service == "outline":  # Outline lists published, live documents only
            items = [i for i in items if i["publishedAt"] and not i["archivedAt"] and not i["deletedAt"]]
        if service == "vikunja":  # Vikunja lists tasks of readable, unarchived projects only
            live = {n for n, p in self.projects.items() if not p["is_archived"]}
            items = [i for i in items if i["project_id"] in live]
        return items

    def _page(self, service: str, call: dict) -> tuple[int, object, dict]:
        """One page, as large as the client asked, in each service's paging style."""
        items, query = self._listed(service), call["query"]
        if service == "outline":
            offset, size = call["json"]["offset"], call["json"]["limit"]
            return 200, {"data": items[offset:offset + size],
                         "pagination": {"offset": offset, "limit": size, "total": len(items)}}, {}
        if service == "paperless":
            page, size = int(query["page"]), int(query["page_size"])
            return 200, {"count": len(items), "next": None, "previous": None,
                         "results": items[(page - 1) * size:page * size]}, {}
        if service == "karakeep":
            start, size = int(query.get("cursor", "c0")[1:]), int(query["limit"])
            more = start + size < len(items)
            return 200, {"bookmarks": items[start:start + size], "nextCursor": f"c{start + size}" if more else None}, {}
        page, size = int(query["page"]), int(query["per_page"])
        pages, part = -(-len(items) // size), items[(page - 1) * size:page * size]
        return 200, part, {"x-pagination-total-pages": str(pages), "x-pagination-result-count": str(len(part))}

    def _openrouter(self, call: dict) -> tuple[int, object, dict]:
        path, body = call["path"], call["json"]
        if path == prov.ZDR_PATH:
            return (500, {"error": "outage"}, {}) if "openrouter.zdr" in self.failing else (200, self.zdr, {})
        if path == "/api/v1/embeddings":
            if "openrouter.embed" in self.failing:
                return 500, {"error": {"code": 500, "message": "synthetic outage"}}, {}
            data = [{"object": "embedding", "index": i, "embedding": vector(t)} for i, t in enumerate(body["input"])]
            return 200, {"object": "list", "model": prov.EMBED_MODEL, "provider": "Azure", "data": data}, {}
        if path == "/api/v1/rerank":
            if "openrouter.rerank" in self.failing:
                return 500, {"error": {"code": 500, "message": "synthetic outage"}}, {}
            texts = body["documents"]
            order = sorted(range(len(texts)), key=lambda i: (-relevance(body["query"], texts[i]), i))
            results = [{"index": i, "relevance_score": relevance(body["query"], texts[i]),
                        "document": {"text": texts[i]}} for i in order[:body["top_n"]]]
            return 200, {"model": prov.RERANK_MODEL, "provider": "Cohere", "results": results}, {}
        return 404, {"error": "no route"}, {}

    # -- synthetic records, in each service's own JSON shape ---------------------------

    def outline(self, n: int, title: str, text: str, updated: str = "2026-12-01T10:00:00.000Z", **over) -> str:
        id = f"{n:08x}-0000-4000-8000-{n:012x}"
        self.records["outline"][id] = {
            "id": id, "urlId": f"Doc{n:07d}", "title": title, "text": text, "createdAt": "2026-11-01T09:00:00.000Z",
            "updatedAt": updated, "publishedAt": "2026-11-01T09:00:00.000Z", "archivedAt": None, "deletedAt": None,
            "isCollectionDeleted": False, "template": False, **over}
        return id

    def paperless(self, n: int, title: str, content: str, modified: str = "2026-12-01T10:00:00.123456+01:00") -> str:
        self.records["paperless"][str(n)] = {"id": n, "title": title, "content": content, "modified": modified,
                                             "correspondent": None, "tags": []}
        return str(n)

    def karakeep(self, id: str, title: str, note: str, text: str, modified: str = "2026-12-01T10:00:00.000Z") -> str:
        self.records["karakeep"][id] = {"id": id, "title": title, "note": note, "createdAt": "2026-11-01T09:00:00.000Z",
                                        "modifiedAt": modified, "content": {"type": "text", "text": text}}
        return id

    def vikunja(self, n: int, title: str, html: str, updated: str = "2026-12-01T10:00:00+01:00", project: int = 3) -> str:
        self.records["vikunja"][str(n)] = {"id": n, "title": title, "description": html, "done": False,
                                           "updated": updated, "project_id": project, "identifier": f"#{n}"}
        return str(n)

    def project(self, n: int, title: str) -> int:
        """An active Vikunja project at the top level; tests archive it by flipping is_archived."""
        self.projects[n] = {"id": n, "title": title, "description": "", "identifier": "", "hex_color": "",
                            "parent_project_id": 0, "is_archived": False, "is_favorite": False, "position": 65536,
                            "created": "2026-11-01T09:00:00+01:00", "updated": "2026-11-01T09:00:00+01:00"}
        return n


class Offline:
    """Refuses any connection or name lookup that is not loopback, and remembers the attempt."""

    def __init__(self, monkeypatch):
        self.attempts: list[str] = []
        connect, lookup = socket.socket.connect, socket.getaddrinfo
        offline = self

        def guarded_connect(sock, address):
            host = address[0] if isinstance(address, tuple) else address
            if sock.family in (socket.AF_INET, socket.AF_INET6) and host not in LOOPBACK:
                offline.attempts.append(str(host))
                raise ConnectionRefusedError("test isolation: not loopback")
            return connect(sock, address)

        def guarded_lookup(host, *args, **kwargs):
            name = host.decode() if isinstance(host, bytes) else host
            if name is not None and name not in LOOPBACK:
                offline.attempts.append(str(name))
                raise socket.gaierror(socket.EAI_NONAME, "test isolation: not loopback")
            return lookup(host, *args, **kwargs)

        monkeypatch.setattr(socket.socket, "connect", guarded_connect)
        monkeypatch.setattr(socket, "getaddrinfo", guarded_lookup)
