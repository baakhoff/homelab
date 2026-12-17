"""Contract tests for knowledge.sources against synthetic loopback servers.

Nothing here reaches a lab or public host: every adapter gets an injected
transport that sends its requests to a local server (or records them).
"""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from knowledge import sources as S

KEYS = {
    "outline": "OUTLINE_API_KEY",
    "paperless": "PAPERLESS_API_TOKEN",
    "karakeep": "KARAKEEP_API_KEY",
    "vikunja": "VIKUNJA_API_TOKEN",
}
HOSTS = {
    "outline": "outline.notes.svc.cluster.local",
    "paperless": "paperless.paperless.svc.cluster.local",
    "karakeep": "karakeep.karakeep.svc.cluster.local",
    "vikunja": "vikunja.vikunja.svc.cluster.local",
}
AUTH = {
    "outline": "Bearer synthetic-outline-key",
    "paperless": "Token synthetic-paperless-key",
    "karakeep": "Bearer synthetic-karakeep-key",
    "vikunja": "Bearer synthetic-vikunja-key",
}
SAMPLE_ID = {
    "outline": "11111111-1111-4111-8111-111111111111",
    "paperless": "12",
    "karakeep": "bm1",
    "vikunja": "12",
}
SAFE_URL = re.compile(r"/(?!/)[A-Za-z0-9/._~-]*")


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    for name, var in KEYS.items():
        monkeypatch.setenv(var, f"synthetic-{name}-key")


def reply(body, status=200, headers=None, ctype="application/json"):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return status, raw, {"Content-Type": ctype, **(headers or {})}


class Loopback(httpx.HTTPTransport):
    """Sends each request to the local server; the Host header keeps the origin."""

    def __init__(self, port):
        super().__init__()
        self.port = port

    def handle_request(self, request):
        request.url = request.url.copy_with(host="127.0.0.1", port=self.port)
        return super().handle_request(request)


class Lab:
    def __init__(self):
        self.calls, self.routes = [], {}
        lab = self

        class Handler(BaseHTTPRequestHandler):
            def handle_one(self):
                size = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(size) if size else b""
                url = urlsplit(self.path)
                call = {
                    "method": self.command,
                    "path": url.path,
                    "query": {k: v[0] for k, v in parse_qs(url.query).items()},
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "json": json.loads(raw) if raw else None,
                }
                lab.calls.append(call)
                route = lab.routes.get((self.command, url.path))
                status, body, headers = route(call) if route else reply({"error": "no route"}, 418)
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PUT = do_DELETE = handle_one

            def log_message(self, format, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()

    def route(self, method, path, fn):
        self.routes[(method, path)] = fn

    def adapter(self, name):
        return S.sources([name], transport=Loopback(self.server.server_address[1]))[name]


@pytest.fixture
def lab():
    server = Lab()
    yield server
    server.server.shutdown()
    server.server.server_close()


def assert_document(doc, source):
    assert list(doc) == ["source", "id", "title", "text", "url", "updated_at"]
    assert doc["source"] == source
    assert re.fullmatch(r"[A-Za-z0-9._-]{1,128}", doc["id"])
    assert all(isinstance(v, str) for v in doc.values())
    assert len(doc["title"]) <= 256 and len(doc["updated_at"]) <= 40
    assert doc["url"] == "" or (SAFE_URL.fullmatch(doc["url"]) and ".." not in doc["url"])


# --- registry and transport ---------------------------------------------------------


def test_sources_returns_only_requested_adapters():
    got = S.sources(["vikunja", "outline"])
    assert sorted(got) == ["outline", "vikunja"]
    assert S.sources([]) == {}


@pytest.mark.parametrize(
    "names", [["outline", "outline"], ["notion"], "outline", ["Outline"], [None], [["outline"]]]
)
def test_sources_rejects_unknown_duplicate_or_malformed_names(names):
    with pytest.raises(ValueError):
        S.sources(names)


@pytest.mark.parametrize("value", [None, "", "short", "has space in-the-middle", "x" * 513])
def test_sources_requires_a_usable_key_for_each_enabled_source(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("PAPERLESS_API_TOKEN")
    else:
        monkeypatch.setenv("PAPERLESS_API_TOKEN", value)
    S.sources(["outline"])  # other sources do not need it
    with pytest.raises(ValueError) as error:
        S.sources(["paperless"])
    assert "synthetic" not in str(error.value) and (value or "x") not in str(error.value)


@pytest.mark.parametrize("name", sorted(KEYS))
def test_fixed_origin_auth_and_no_override(monkeypatch, name):
    for var in ("OUTLINE_URL", "PAPERLESS_URL", "KARAKEEP_URL", "VIKUNJA_URL", "HTTP_PROXY", "ALL_PROXY"):
        monkeypatch.setenv(var, "http://198.51.100.7:9")
    seen = []

    def record(request):
        seen.append(request)
        return httpx.Response(404, json={})

    assert S.sources([name], transport=httpx.MockTransport(record))[name].get(SAMPLE_ID[name]) is None
    (request,) = seen
    assert request.url.scheme == "http" and request.url.host == HOSTS[name] and request.url.port is None
    assert request.headers["authorization"] == AUTH[name]
    assert "cookie" not in request.headers


@pytest.mark.parametrize("name", sorted(KEYS))
def test_redirects_are_never_followed(lab, name):
    for method in ("GET", "POST"):
        for path in ("/api/documents.list", "/api/documents/", "/api/v1/tasks", "/api/v1/bookmarks"):
            lab.route(method, path, lambda call: reply(b"", 302, {"Location": "/login"}, "text/html"))
    lab.route("GET", "/login", lambda call: reply({"data": [], "pagination": {"total": 0}}))
    with pytest.raises(S.SourceError):
        lab.adapter(name).scan()
    assert all(call["path"] != "/login" for call in lab.calls)



@pytest.mark.parametrize("name", sorted(KEYS))
def test_unreachable_source_raises_without_details(name):
    def refuse(request):
        raise httpx.ConnectError("connection refused to " + str(request.url))

    adapter = S.sources([name], transport=httpx.MockTransport(refuse))[name]
    for call in (adapter.scan, lambda: adapter.get(SAMPLE_ID[name])):
        with pytest.raises(S.SourceError) as error:
            call()
        assert HOSTS[name] not in str(error.value) and SAMPLE_ID[name] not in str(error.value)
        assert error.value.__cause__ is None and error.value.__suppress_context__


# --- Outline: published, live documents only ------------------------------------


def outline_doc(i, **extra):
    return {
        "id": f"{i:08d}-0000-4000-8000-000000000000",
        "url": f"/doc/ignored-slug-Ab{i:08d}",
        "urlId": f"Ab{i:08d}",
        "title": f"Doc {i}",
        "text": f"Body {i}",
        "createdBy": {"name": "Someone"},
        "updatedAt": "2026-12-01T10:00:00.000Z",
        "publishedAt": "2026-11-01T10:00:00.000Z",
        "archivedAt": None,
        "deletedAt": None,
    } | extra


def outline_list(docs, total=None):
    def handler(call):
        offset, limit = call["json"]["offset"], call["json"]["limit"]
        count = len(docs) if total is None else total(offset)
        pagination = {"offset": offset, "limit": limit, "total": count, "nextPath": "/api/documents.list?offset=999"}
        return reply({"pagination": pagination, "data": docs[offset : offset + limit], "policies": []})

    return handler


def test_outline_scan_pages_completely(lab):
    docs = [outline_doc(i) for i in range(1, 56)]
    lab.route("POST", "/api/documents.list", outline_list(docs))
    got = lab.adapter("outline").scan()
    assert [d["id"] for d in got] == [d["id"] for d in docs]
    for doc in got:
        assert_document(doc, "outline")
    assert got[0] == {
        "source": "outline",
        "id": "00000001-0000-4000-8000-000000000000",
        "title": "Doc 1",
        "text": "Doc 1\n\nBody 1",
        "url": "/doc/Ab00000001",
        "updated_at": "2026-12-01T10:00:00.000Z",
    }
    assert [c["json"] for c in lab.calls] == [
        {"statusFilter": ["published"], "sort": "createdAt", "direction": "ASC", "offset": o, "limit": 25}
        for o in (0, 25, 50)
    ]
    assert {c["headers"]["host"] for c in lab.calls} == {HOSTS["outline"]}
    assert all(c["headers"]["authorization"] == AUTH["outline"] for c in lab.calls)


def test_outline_scan_of_empty_source(lab):
    lab.route("POST", "/api/documents.list", outline_list([]))
    assert lab.adapter("outline").scan() == []
    assert len(lab.calls) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"publishedAt": None},
        {"archivedAt": "2026-12-02T10:00:00.000Z"},
        {"deletedAt": "2026-12-02T10:00:00.000Z"},
        {"template": True},
    ],
)
def test_outline_scan_refuses_items_that_are_not_published_and_live(lab, change):
    docs = [outline_doc(1), outline_doc(2, **change)]
    lab.route("POST", "/api/documents.list", outline_list(docs))
    with pytest.raises(S.SourceError):
        lab.adapter("outline").scan()


@pytest.mark.parametrize(
    "docs, total",
    [
        ([outline_doc(i) for i in range(1, 31)], lambda offset: 30 if offset == 0 else 31),  # grew
        ([outline_doc(i) for i in range(1, 31)], lambda offset: 31),  # promised more than served
        ([outline_doc(i) for i in range(1, 26)] + [outline_doc(25)], None),  # shifted page
    ],
)
def test_outline_scan_refuses_stale_or_incomplete_paging(lab, docs, total):
    lab.route("POST", "/api/documents.list", outline_list(docs, total))
    with pytest.raises(S.SourceError):
        lab.adapter("outline").scan()


def test_outline_scan_refuses_more_documents_than_the_bound(lab, monkeypatch):
    monkeypatch.setattr(S, "MAX_ITEMS", 10)
    lab.route("POST", "/api/documents.list", outline_list([outline_doc(i) for i in range(1, 12)]))
    with pytest.raises(S.SourceError):
        lab.adapter("outline").scan()
    assert len(lab.calls) == 1


@pytest.mark.parametrize(
    "answer",
    [
        reply({"data": [outline_doc(1)]}),
        reply({"data": {"id": "x"}, "pagination": {"total": 1}}),
        reply({"data": [outline_doc(1, id="../../x")], "pagination": {"total": 1}}),
        reply({"data": [outline_doc(1, text=None)], "pagination": {"total": 1}}),
        reply({"data": [outline_doc(1, title=7)], "pagination": {"total": 1}}),
        reply({"data": [outline_doc(1, updatedAt="yesterday")], "pagination": {"total": 1}}),
        reply({"data": [outline_doc(1)], "pagination": {"total": True}}),
        reply(b"<html>sign in</html>", ctype="text/html"),
        reply({"data": [], "pagination": {"total": 0}}, ctype="text/html"),
        reply(b"{not json"),
        reply([]),
    ],
)
def test_outline_scan_refuses_malformed_answers(lab, answer):
    lab.route("POST", "/api/documents.list", lambda call: answer)
    with pytest.raises(S.SourceError):
        lab.adapter("outline").scan()


@pytest.mark.parametrize("status", [400, 401, 403, 404, 429, 500, 503])
def test_outline_scan_refuses_denial_and_errors(lab, status):
    lab.route("POST", "/api/documents.list", lambda call: reply({"ok": False, "error": "SECRET-BODY"}, status))
    with pytest.raises(S.SourceError) as error:
        lab.adapter("outline").scan()
    assert "SECRET-BODY" not in str(error.value)


def test_outline_get_returns_the_live_published_document(lab):
    doc = outline_doc(7)
    lab.route("POST", "/api/documents.info", lambda call: reply({"data": doc, "policies": []}))
    lab.route("POST", "/api/documents.list", outline_list([doc]))
    adapter = lab.adapter("outline")
    assert adapter.get(doc["id"]) == adapter.scan()[0]
    assert lab.calls[0]["json"] == {"id": doc["id"]}


@pytest.mark.parametrize(
    "answer",
    [
        reply({"data": outline_doc(7, publishedAt=None)}),
        reply({"data": outline_doc(7, archivedAt="2026-12-02T10:00:00.000Z")}),
        reply({"data": outline_doc(7, deletedAt="2026-12-02T10:00:00.000Z")}),
        reply({"data": outline_doc(7, template=True)}),
        reply({"ok": False, "error": "not_found"}, 404),
        reply({"ok": False, "error": "authorization_error"}, 403),
    ],
)
def test_outline_get_treats_unpublished_archived_deleted_or_forbidden_as_missing(lab, answer):
    lab.route("POST", "/api/documents.info", lambda call: answer)
    assert lab.adapter("outline").get(outline_doc(7)["id"]) is None


@pytest.mark.parametrize(
    "answer",
    [
        reply({"ok": False}, 401),
        reply({"ok": False}, 429),
        reply({"ok": False}, 500),
        reply({"data": outline_doc(8)}),  # another document
        reply({"data": None}),
        reply(b"<html></html>", ctype="text/html"),
    ],
)
def test_outline_get_raises_when_the_answer_is_unusable(lab, answer):
    lab.route("POST", "/api/documents.info", lambda call: answer)
    with pytest.raises(S.SourceError):
        lab.adapter("outline").get(outline_doc(7)["id"])


@pytest.mark.parametrize("bad", ["", "Ab00000007", "../documents.delete", "x" * 200, 7, None])
def test_outline_get_of_an_impossible_id_is_missing_without_a_request(lab, bad):
    assert lab.adapter("outline").get(bad) is None
    assert lab.calls == []


def test_outline_link_is_empty_without_a_safe_url_id(lab):
    lab.route("POST", "/api/documents.list", outline_list([outline_doc(1, urlId="../x?y")]))
    assert lab.adapter("outline").scan()[0]["url"] == ""


# --- Paperless: OCR text of documents the token may view -------------------------


def paperless_doc(i, **extra):
    return {"id": i, "title": f"Scan {i}", "content": f"OCR text {i}", "modified": "2026-12-01T10:00:00.123456+01:00"} | extra


def paperless_list(docs, count=None):
    def handler(call):
        page, size = int(call["query"]["page"]), int(call["query"]["page_size"])
        part = docs[(page - 1) * size : page * size]
        if page > 1 and not part:
            return reply({"detail": "Invalid page."}, 404)
        nxt = "http://198.51.100.7/api/documents/?page=99"
        return reply({"count": len(docs) if count is None else count(page), "next": nxt, "previous": None, "results": part})

    return handler


def test_paperless_scan_pages_completely(lab):
    docs = [paperless_doc(i) for i in range(1, 61)]
    lab.route("GET", "/api/documents/", paperless_list(docs))
    got = lab.adapter("paperless").scan()
    assert [d["id"] for d in got] == [str(i) for i in range(1, 61)]
    for doc in got:
        assert_document(doc, "paperless")
    assert got[6] == {
        "source": "paperless",
        "id": "7",
        "title": "Scan 7",
        "text": "Scan 7\n\nOCR text 7",
        "url": "/documents/7/details",
        "updated_at": "2026-12-01T10:00:00.123456+01:00",
    }
    assert [c["query"] for c in lab.calls] == [
        {"page": str(p), "page_size": "25", "ordering": "id", "fields": "id,title,content,modified"} for p in (1, 2, 3)
    ]
    assert {c["headers"]["accept"] for c in lab.calls} == {"application/json; version=10"}
    assert {c["headers"]["host"] for c in lab.calls} == {HOSTS["paperless"]}


def test_paperless_scan_of_empty_source(lab):
    lab.route("GET", "/api/documents/", paperless_list([]))
    assert lab.adapter("paperless").scan() == []


@pytest.mark.parametrize(
    "docs, count",
    [
        ([paperless_doc(i) for i in range(1, 31)], lambda page: 30 if page == 1 else 29),  # shrank
        ([paperless_doc(i) for i in range(1, 31)], lambda page: 31),  # page 2 short
        ([paperless_doc(i) for i in range(1, 26)] + [paperless_doc(1)], None),  # repeated
    ],
)
def test_paperless_scan_refuses_stale_or_incomplete_paging(lab, docs, count):
    lab.route("GET", "/api/documents/", paperless_list(docs, count))
    with pytest.raises(S.SourceError):
        lab.adapter("paperless").scan()


@pytest.mark.parametrize(
    "item",
    [
        paperless_doc(True),
        paperless_doc(0),
        paperless_doc("7"),
        paperless_doc(7, content=None),
        paperless_doc(7, title=None),
        paperless_doc(7, modified="soon"),
        paperless_doc(7, content="x" * (1024 * 1024)),  # with the title line, over 1 MiB
    ],
)
def test_paperless_scan_refuses_malformed_or_oversized_items(lab, item):
    lab.route("GET", "/api/documents/", lambda call: reply({"count": 1, "next": None, "results": [item]}))
    with pytest.raises(S.SourceError):
        lab.adapter("paperless").scan()


@pytest.mark.parametrize("status", [401, 403, 404, 500])
def test_paperless_scan_refuses_denial_and_errors(lab, status):
    lab.route("GET", "/api/documents/", lambda call: reply({"detail": "x"}, status))
    with pytest.raises(S.SourceError):
        lab.adapter("paperless").scan()


def test_paperless_get(lab):
    lab.route("GET", "/api/documents/7/", lambda call: reply(paperless_doc(7)))
    lab.route("GET", "/api/documents/8/", lambda call: reply({"detail": "No Document matches the given query."}, 404))
    lab.route("GET", "/api/documents/9/", lambda call: reply({"detail": "denied"}, 403))
    lab.route("GET", "/api/documents/10/", lambda call: reply({"detail": "Invalid token."}, 401))
    lab.route("GET", "/api/documents/11/", lambda call: reply(paperless_doc(12)))
    adapter = lab.adapter("paperless")
    assert adapter.get("7")["text"] == "Scan 7\n\nOCR text 7"
    assert lab.calls[0]["query"] == {"fields": "id,title,content,modified"}
    assert adapter.get("8") is None and adapter.get("9") is None
    for bad in ("10", "11"):
        with pytest.raises(S.SourceError):
            adapter.get(bad)
    calls = len(lab.calls)
    for impossible in ("07", "7/", "../7", "-1", "", "1" * 30):
        assert adapter.get(impossible) is None
    assert len(lab.calls) == calls


# --- Vikunja: tasks the token's account may read -------------------------------------


def vikunja_task(i, **extra):
    return {
        "id": i,
        "title": f"Task {i}",
        "description": f"<p>Step <b>{i}</b></p><ul><li>one &amp; two</li></ul><script>x()</script>",
        "done": False,
        "updated": "2026-12-01T10:00:00.123456789+01:00",
        "project_id": 3,
        "identifier": "#1",
    } | extra


def vikunja_list(tasks, cap=50, pages=None):
    def handler(call):
        page, size = int(call["query"]["page"]), min(int(call["query"]["per_page"]), cap)
        part = tasks[(page - 1) * size : page * size]
        total = -(-len(tasks) // size)
        headers = {"x-pagination-total-pages": str(total if pages is None else pages(page))}
        return reply(part if tasks else None, headers=headers)

    return handler


@pytest.mark.parametrize("cap, requests", [(50, 3), (20, 6)])
def test_vikunja_scan_pages_completely(lab, cap, requests):
    tasks = [vikunja_task(i) for i in range(1, 121)]
    lab.route("GET", "/api/v1/tasks", vikunja_list(tasks, cap))
    got = lab.adapter("vikunja").scan()
    assert [d["id"] for d in got] == [str(i) for i in range(1, 121)]
    for doc in got:
        assert_document(doc, "vikunja")
    assert got[6] == {
        "source": "vikunja",
        "id": "7",
        "title": "Task 7",
        "text": "Task 7\n\nStep 7\none & two",
        "url": "/tasks/7",
        "updated_at": "2026-12-01T10:00:00.123456789+01:00",
    }
    assert [c["query"] for c in lab.calls] == [
        {"page": str(p), "per_page": "50", "sort_by": "id", "order_by": "asc"} for p in range(1, requests + 1)
    ]


@pytest.mark.parametrize("body", [None, []])
def test_vikunja_scan_of_empty_source(lab, body):
    lab.route("GET", "/api/v1/tasks", lambda call: reply(body, headers={"x-pagination-total-pages": "0"}))
    assert lab.adapter("vikunja").scan() == []


@pytest.mark.parametrize(
    "tasks, pages",
    [
        ([vikunja_task(i) for i in range(1, 61)], lambda page: 2 if page == 1 else 3),  # grew
        ([vikunja_task(i) for i in range(1, 61)], lambda page: 3),  # third page empty
        ([vikunja_task(i) for i in range(1, 51)] + [vikunja_task(50)], None),  # repeated
    ],
)
def test_vikunja_scan_refuses_stale_or_incomplete_paging(lab, tasks, pages):
    lab.route("GET", "/api/v1/tasks", vikunja_list(tasks, pages=pages))
    with pytest.raises(S.SourceError):
        lab.adapter("vikunja").scan()


@pytest.mark.parametrize(
    "answer",
    [
        reply([vikunja_task(1)]),  # no page count
        reply([vikunja_task(1)], headers={"x-pagination-total-pages": "many"}),
        reply([vikunja_task(1)], headers={"x-pagination-total-pages": "\u00b2"}),
        reply([vikunja_task(1)], headers={"x-pagination-total-pages": "0"}),
        reply(None, headers={"x-pagination-total-pages": "1"}),
        reply({"tasks": []}, headers={"x-pagination-total-pages": "1"}),
        reply([vikunja_task("1")], headers={"x-pagination-total-pages": "1"}),
        reply([vikunja_task(1, description=None)], headers={"x-pagination-total-pages": "1"}),
        reply([vikunja_task(1, updated=None)], headers={"x-pagination-total-pages": "1"}),
        reply({"code": 11, "message": "x"}, 401),
        reply({"code": 11, "message": "x"}, 403),
        reply({"message": "x"}, 500),
    ],
)
def test_vikunja_scan_refuses_malformed_answers_and_denial(lab, answer):
    lab.route("GET", "/api/v1/tasks", lambda call: answer)
    with pytest.raises(S.SourceError):
        lab.adapter("vikunja").scan()


def test_vikunja_get(lab):
    lab.route("GET", "/api/v1/tasks/7", lambda call: reply(vikunja_task(7)))
    lab.route("GET", "/api/v1/tasks/8", lambda call: reply({"code": 4002, "message": "not found"}, 404))
    lab.route("GET", "/api/v1/tasks/9", lambda call: reply({"code": 0, "message": "Forbidden"}, 403))
    lab.route("GET", "/api/v1/tasks/10", lambda call: reply({"message": "missing, malformed, expired or otherwise invalid token provided"}, 401))
    lab.route("GET", "/api/v1/tasks/11", lambda call: reply(vikunja_task(11, title=None)))
    adapter = lab.adapter("vikunja")
    assert adapter.get("7") == {
        "source": "vikunja",
        "id": "7",
        "title": "Task 7",
        "text": "Task 7\n\nStep 7\none & two",
        "url": "/tasks/7",
        "updated_at": "2026-12-01T10:00:00.123456789+01:00",
    }
    assert adapter.get("8") is None and adapter.get("9") is None
    for bad in ("10", "11"):
        with pytest.raises(S.SourceError):
            adapter.get(bad)
    calls = len(lab.calls)
    for impossible in ("7?x=1", "../7", "0", "", 7):
        assert adapter.get(impossible) is None
    assert len(lab.calls) == calls


# --- Karakeep: the owner's own text of bookmarks the key's account holds -------------


def karakeep_bookmark(i, kind="text", **extra):
    content = {
        "text": {"type": "text", "text": f"Saved text {i}", "sourceUrl": None},
        "link": {
            "type": "link",
            "url": "https://example.com/page",
            "title": f"Page title {i}",
            "description": "crawled description",
            "htmlContent": "<p>crawled page</p>",
            "imageUrl": "https://example.com/i.png",
        },
        "asset": {"type": "asset", "assetType": "pdf", "assetId": "a1", "fileName": "f.pdf", "content": "pdf text"},
    }[kind]
    return {
        "id": f"bm{i:04d}",
        "createdAt": "2026-11-01T10:00:00.000Z",
        "modifiedAt": "2026-12-01T10:00:00.000Z",
        "title": None,
        "archived": False,
        "favourited": False,
        "note": f"My note {i}",
        "summary": "generated summary",
        "tags": [{"id": "t1", "name": "tag", "attachedBy": "ai"}],
        "content": content,
        "assets": [],
    } | extra


def karakeep_list(bookmarks, cursor=None):
    def handler(call):
        limit, start = int(call["query"]["limit"]), 0
        if "cursor" in call["query"]:
            start = next(i for i, b in enumerate(bookmarks) if call["query"]["cursor"].startswith(b["id"] + "_"))
        part = bookmarks[start : start + limit]
        follow = bookmarks[start + limit] if start + limit < len(bookmarks) else None
        nxt = follow and f"{follow['id']}_{follow['createdAt']}"
        return reply({"bookmarks": part, "nextCursor": cursor(nxt) if cursor else nxt})

    return handler


def test_karakeep_scan_pages_completely(lab):
    marks = [karakeep_bookmark(i, ("text", "link", "asset")[i % 3]) for i in range(1, 121)]
    lab.route("GET", "/api/v1/bookmarks", karakeep_list(marks))
    got = lab.adapter("karakeep").scan()
    assert [d["id"] for d in got] == [m["id"] for m in marks]
    for doc in got:
        assert_document(doc, "karakeep")
        assert "crawled" not in doc["text"] and "generated" not in doc["text"] and "pdf text" not in doc["text"]
    assert got[2] == {
        "source": "karakeep",
        "id": "bm0003",
        "title": "",
        "text": "My note 3\n\nSaved text 3",
        "url": "/dashboard/preview/bm0003",
        "updated_at": "2026-12-01T10:00:00.000Z",
    }
    assert got[0]["title"] == "Page title 1" and got[0]["text"] == "Page title 1\n\nMy note 1"
    assert got[1]["text"] == "My note 2"
    base = {"limit": "50", "includeContent": "false", "sortOrder": "asc"}
    assert [c["query"] for c in lab.calls] == [
        base,
        base | {"cursor": "bm0051_2026-11-01T10:00:00.000Z"},
        base | {"cursor": "bm0101_2026-11-01T10:00:00.000Z"},
    ]


def test_karakeep_titles_and_fallback_times(lab):
    marks = [
        karakeep_bookmark(1, title="Own title", modifiedAt=None, note=None),
        karakeep_bookmark(2, "link", note=None),
    ]
    lab.route("GET", "/api/v1/bookmarks", karakeep_list(marks))
    first, second = lab.adapter("karakeep").scan()
    assert first["title"] == "Own title" and first["text"] == "Own title\n\nSaved text 1"
    assert first["updated_at"] == "2026-11-01T10:00:00.000Z"
    assert second["text"] == "Page title 2"


@pytest.mark.parametrize(
    "cursor",
    [
        lambda nxt: nxt and "bm0001_2026-11-01T10:00:00.000Z",  # points back
        lambda nxt: nxt and "http://198.51.100.7/next",
        lambda nxt: nxt and 51,
    ],
)
def test_karakeep_scan_refuses_bad_cursors(lab, cursor):
    marks = [karakeep_bookmark(i) for i in range(1, 121)]
    lab.route("GET", "/api/v1/bookmarks", karakeep_list(marks, cursor))
    with pytest.raises(S.SourceError):
        lab.adapter("karakeep").scan()
    assert len(lab.calls) <= 2


def test_karakeep_scan_refuses_a_cursor_that_does_not_move(lab):
    def handler(call):
        start = 50 * (len(lab.calls) - 1)
        part = [karakeep_bookmark(i) for i in range(start + 1, start + 51)]
        return reply({"bookmarks": part, "nextCursor": "bm9999_2026-11-01T10:00:00.000Z"})

    lab.route("GET", "/api/v1/bookmarks", handler)
    with pytest.raises(S.SourceError):
        lab.adapter("karakeep").scan()
    assert len(lab.calls) == 2


@pytest.mark.parametrize(
    "answer",
    [
        reply({"bookmarks": [karakeep_bookmark(1)]}),  # no nextCursor
        reply({"bookmarks": None, "nextCursor": None}),
        reply({"bookmarks": [karakeep_bookmark(1, id="a/b")], "nextCursor": None}),
        reply({"bookmarks": [karakeep_bookmark(1, note=5)], "nextCursor": None}),
        reply({"bookmarks": [karakeep_bookmark(1, content={"type": "text", "text": None})], "nextCursor": None}),
        reply({"bookmarks": [karakeep_bookmark(1, content=None)], "nextCursor": None}),
        reply({"bookmarks": [karakeep_bookmark(1), karakeep_bookmark(1)], "nextCursor": None}),
        reply({"bookmarks": [], "nextCursor": "bm0001_2026-11-01T10:00:00.000Z"}),
        reply({"code": "UNAUTHORIZED"}, 401),
        reply({"code": "FORBIDDEN"}, 403),
        reply({"code": "INTERNAL"}, 500),
    ],
)
def test_karakeep_scan_refuses_malformed_answers_and_denial(lab, answer):
    lab.route("GET", "/api/v1/bookmarks", lambda call: answer)
    with pytest.raises(S.SourceError):
        lab.adapter("karakeep").scan()


def test_karakeep_get(lab):
    lab.route("GET", "/api/v1/bookmarks/bm0007", lambda call: reply(karakeep_bookmark(7)))
    lab.route("GET", "/api/v1/bookmarks/bm0008", lambda call: reply({"code": "NOT_FOUND"}, 404))
    lab.route("GET", "/api/v1/bookmarks/bm0009", lambda call: reply({"code": "FORBIDDEN"}, 403))
    lab.route("GET", "/api/v1/bookmarks/bm0010", lambda call: reply({"code": "UNAUTHORIZED"}, 401))
    lab.route("GET", "/api/v1/bookmarks/bm0011", lambda call: reply(karakeep_bookmark(12)))
    adapter = lab.adapter("karakeep")
    assert adapter.get("bm0007")["text"] == "My note 7\n\nSaved text 7"
    assert lab.calls[0]["query"] == {"includeContent": "false"}
    assert adapter.get("bm0008") is None and adapter.get("bm0009") is None
    for bad in ("bm0010", "bm0011"):
        with pytest.raises(S.SourceError):
            adapter.get(bad)
    calls = len(lab.calls)
    for impossible in ("a/b", "..", "x" * 129, "", "bm 1"):
        assert adapter.get(impossible) is None
    assert len(lab.calls) == calls


# --- shared bounds ---------------------------------------------------------------------


def test_text_and_titles_are_cleaned_and_bounded(lab):
    doc = paperless_doc(1, title="A\x00B\n\tC  " + "t" * 400, content="line\x00one\r\nline\x1btwo\n")
    lab.route("GET", "/api/documents/", lambda call: reply({"count": 1, "next": None, "results": [doc]}))
    (got,) = lab.adapter("paperless").scan()
    assert got["title"].startswith("A B C t") and len(got["title"]) == 256
    assert got["text"] == got["title"] + "\n\nlineone\r\nlinetwo"


def test_oversized_answers_are_refused(lab, monkeypatch):
    monkeypatch.setattr(S, "MAX_BODY_BYTES", 2048)
    lab.route("GET", "/api/documents/", lambda call: reply({"count": 1, "next": None, "results": [paperless_doc(1, content="x" * 4096)]}))
    with pytest.raises(S.SourceError):
        lab.adapter("paperless").scan()


def test_deeply_nested_answers_are_refused(lab):
    lab.route("GET", "/api/documents/", lambda call: reply(b"[" * 100_000 + b"]" * 100_000))
    with pytest.raises(S.SourceError):
        lab.adapter("paperless").scan()


def test_text_of_exactly_one_mebibyte_is_accepted(lab):
    body = "x" * (1024 * 1024 - len("Scan 1\n\n"))
    lab.route("GET", "/api/documents/", lambda call: reply({"count": 1, "next": None, "results": [paperless_doc(1, content=body)]}))
    (got,) = lab.adapter("paperless").scan()
    assert len(got["text"].encode()) == 1024 * 1024


def test_import_reads_no_credentials(monkeypatch):
    import importlib

    for var in KEYS.values():
        monkeypatch.delenv(var)
    importlib.reload(S)
    assert S.sources([]) == {}
