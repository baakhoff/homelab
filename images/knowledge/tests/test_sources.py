"""Contract tests for knowledge.sources against synthetic loopback servers.

Nothing here reaches a lab or public host: every adapter gets an injected
transport that sends its requests to a local server (or records them).
"""

import gzip
import json
import re
import sys
import threading
import time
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


@pytest.mark.parametrize("name", sorted(KEYS))
def test_answers_an_injected_transport_already_read_are_accepted(name):
    """httpx.MockTransport, as callers' tests inject it, hands back bodies already in memory."""
    method, path, page = listing(name, json.dumps(record(name, "body")).encode())
    detail_method, detail_path, detail = DETAIL[name]
    routes = {
        (method, path): page,
        (detail_method, detail_path): detail(),
        ("GET", "/api/v1/projects/3"): reply(vikunja_project(3)),
    }

    def handler(request):
        status, raw, headers = routes[(request.method, request.url.path)]
        return httpx.Response(status, content=raw, headers=headers)

    adapter = S.sources([name], transport=httpx.MockTransport(handler))[name]
    (doc,) = adapter.scan()
    assert doc["text"].endswith("body") and adapter.get(doc["id"]) == doc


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
        "isCollectionDeleted": False,  # always sent to signed-in readers (presenters/document.ts)
    } | extra


MISSING = object()


def outline_with(field, value, i=1):
    """outline_doc(i) with one field changed, or removed when value is MISSING."""
    doc = outline_doc(i)
    if value is MISSING:
        del doc[field]
    else:
        doc[field] = value
    return doc


BAD_STAMPS = [
    "not an ISO timestamp",
    "",
    "2026-12-01",
    "2026-12-01 10:00:00Z",
    "2026-12-01T10:00:00.000",  # no zone
    "2026-13-01T10:00:00.000Z",
    "2026-12-01T10:00:00.000Z" + " " * 30,
    0,
    True,
    {},
    ["2026-12-01T10:00:00.000Z"],
]
MALFORMED_VISIBILITY = (
    [(field, MISSING) for field in ("publishedAt", "archivedAt", "deletedAt", "isCollectionDeleted")]
    + [(field, bad) for field in ("publishedAt", "archivedAt", "deletedAt") for bad in BAD_STAMPS]
    + [("isCollectionDeleted", bad) for bad in (None, 0, "false", [])]
    + [("template", bad) for bad in (None, 0, "true")]
)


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
        {"statusFilter": ["published"], "sort": "createdAt", "direction": "ASC", "offset": o, "limit": 10}
        for o in range(0, 60, 10)
    ]
    assert {c["headers"]["accept-encoding"] for c in lab.calls} == {"identity"}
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
    "hidden",
    [
        pytest.param({"archivedAt": "2026-12-02T10:00:00Z"}, id="archived"),
        pytest.param({"deletedAt": "2026-12-02T10:00:00Z"}, id="deleted"),
        pytest.param({"publishedAt": None}, id="unpublished"),
        pytest.param({"template": True}, id="template"),
        pytest.param({"isCollectionDeleted": True}, id="collection-deleted"),
    ],
)
@pytest.mark.parametrize(
    "response_id, message",
    [
        pytest.param(outline_doc(8)["id"], "answered another document", id="wrong-id"),
        pytest.param(MISSING, "answered an invalid or oversized record", id="missing-id"),
        pytest.param("not-a-uuid", "answered an invalid or oversized record", id="malformed-id"),
        pytest.param(7, "answered an invalid or oversized record", id="non-string-id"),
        pytest.param(outline_doc(7)["id"], None, id="matching-id"),
    ],
)
def test_outline_hidden_detail_requires_matching_identity(lab, hidden, response_id, message):
    doc = outline_with("id", response_id, i=7) | hidden
    for content_field in ("title", "text", "updatedAt"):
        del doc[content_field]
    lab.route("POST", "/api/documents.info", lambda call: reply({"data": doc}))
    adapter = lab.adapter("outline")
    requested_id = outline_doc(7)["id"]
    if message is None:
        assert adapter.get(requested_id) is None
    else:
        with pytest.raises(S.SourceError) as error:
            adapter.get(requested_id)
        assert_fixed_refusal(error, "outline", message)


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


@pytest.mark.parametrize("field, value", MALFORMED_VISIBILITY)
def test_outline_scan_refuses_missing_or_malformed_visibility(lab, field, value):
    lab.route("POST", "/api/documents.list", outline_list([outline_doc(2), outline_with(field, value)]))
    with pytest.raises(S.SourceError):
        lab.adapter("outline").scan()


@pytest.mark.parametrize("field, value", MALFORMED_VISIBILITY)
def test_outline_get_raises_on_missing_or_malformed_visibility(lab, field, value):
    lab.route("POST", "/api/documents.info", lambda call: reply({"data": outline_with(field, value)}))
    with pytest.raises(S.SourceError):
        lab.adapter("outline").get(outline_doc(1)["id"])


@pytest.mark.parametrize("field", ["publishedAt", "archivedAt", "deletedAt"])
@pytest.mark.parametrize("offset", ["+00:99", "-00:60", "+24:00", "-24:00"])
@pytest.mark.parametrize("detail", [False, True], ids=["scan", "detail"])
def test_outline_rejects_invalid_visibility_offsets(lab, field, offset, detail):
    doc = outline_with(field, "2026-11-14T13:22:45" + offset)
    lab.route("POST", "/api/documents.list", outline_list([doc]))
    lab.route("POST", "/api/documents.info", lambda call: reply({"data": doc}))
    adapter = lab.adapter("outline")
    with pytest.raises(S.SourceError) as error:
        if detail:
            adapter.get(doc["id"])
        else:
            adapter.scan()
    assert_fixed_refusal(error, "outline", "answered an invalid or oversized record")


@pytest.mark.parametrize(
    "change",
    [
        {"isCollectionDeleted": True},
        {"deletedAt": "2026-12-02T10:00:00.000Z", "isCollectionDeleted": True},
        {"archivedAt": "2026-12-02T10:00:00.000Z", "isCollectionDeleted": True},
        {"publishedAt": None, "isCollectionDeleted": True},
    ],
)
def test_outline_documents_of_deleted_collections_are_not_live(lab, change):
    doc = outline_doc(7, **change)
    lab.route("POST", "/api/documents.info", lambda call: reply({"data": doc}))
    lab.route("POST", "/api/documents.list", outline_list([doc]))
    adapter = lab.adapter("outline")
    assert adapter.get(doc["id"]) is None
    with pytest.raises(S.SourceError):
        adapter.scan()


@pytest.mark.parametrize(
    "stamps",
    [
        {},
        {"publishedAt": "2026-11-01T10:00:00Z"},
        {"publishedAt": "2026-11-01T11:00:00.123456+01:00"},
        {"publishedAt": "2026-11-01T10:00:00+05:45"},
        {"publishedAt": "2026-11-01T10:00:00-03:30"},
        {"publishedAt": "2026-11-01T10:00:00.123456789Z", "template": False},
    ],
)
def test_outline_accepts_published_live_documents(lab, stamps):
    doc = outline_doc(7, **stamps)
    lab.route("POST", "/api/documents.info", lambda call: reply({"data": doc}))
    lab.route("POST", "/api/documents.list", outline_list([doc]))
    adapter = lab.adapter("outline")
    (scanned,) = adapter.scan()
    assert adapter.get(doc["id"]) == scanned and scanned["text"] == "Doc 7\n\nBody 7"


def test_outline_document_archived_or_deleted_after_the_scan_is_missing(lab):
    doc = outline_doc(7)
    lab.route("POST", "/api/documents.info", lambda call: reply({"data": doc}))
    lab.route("POST", "/api/documents.list", outline_list([doc]))
    adapter = lab.adapter("outline")
    (scanned,) = adapter.scan()
    assert adapter.get(doc["id"]) == scanned
    doc["archivedAt"] = "2026-12-02T10:00:00.000Z"
    assert adapter.get(doc["id"]) is None
    doc.update(archivedAt=None, deletedAt="2026-12-03T10:00:00.000Z")
    assert adapter.get(doc["id"]) is None


@pytest.mark.parametrize("total", [0, 2])
def test_outline_scan_refuses_a_count_that_disagrees_with_the_rows(lab, total):
    page = {"pagination": {"offset": 0, "limit": 25, "total": total}, "data": [outline_doc(1)]}
    lab.route("POST", "/api/documents.list", lambda call: reply(page))
    with pytest.raises(S.SourceError):
        lab.adapter("outline").scan()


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
        {"page": str(p), "page_size": "10", "ordering": "id", "fields": "id,title,content,modified"} for p in range(1, 7)
    ]
    assert {c["headers"]["accept-encoding"] for c in lab.calls} == {"identity"}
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


# Each accepted by datetime.fromisoformat, each refused by the store; "" is malformed upstream.
STORE_REFUSED_STAMPS = ["2026-12-01T10:00:00+00:99", "2026-12-01T10:00:00+01", "20261201", "2026-W48-2",
                        "2026-12-01T10:00:00,5+01:00", "2026-12-01t10:00:00+01:00", ""]


@pytest.mark.parametrize("modified", STORE_REFUSED_STAMPS)
def test_paperless_refuses_a_timestamp_the_store_would_refuse(lab, modified):
    item = paperless_doc(7, modified=modified)
    lab.route("GET", "/api/documents/", lambda call: reply({"count": 1, "next": None, "results": [item]}))
    lab.route("GET", "/api/documents/7/", lambda call: reply(item))
    adapter = lab.adapter("paperless")
    with pytest.raises(S.SourceError):
        adapter.scan()
    with pytest.raises(S.SourceError):
        adapter.get("7")


@pytest.mark.parametrize("modified", ["2026-12-01", "2026-12-01 10:00", "2026-12-01T10:00:00-0530",
                                      "2026-12-01T10:00:00.123456789+01:00", "2026-12-01T10:00:00Z"])
def test_paperless_keeps_a_valid_timestamp_as_written(lab, modified):
    item = paperless_doc(7, modified=modified)
    lab.route("GET", "/api/documents/", lambda call: reply({"count": 1, "next": None, "results": [item]}))
    lab.route("GET", "/api/documents/7/", lambda call: reply(item))
    adapter = lab.adapter("paperless")
    (scanned,) = adapter.scan()
    assert scanned["updated_at"] == modified == adapter.get("7")["updated_at"]


@pytest.mark.parametrize("updated", ["2026-12-01T10:00:00.000+00:99", "2026-12-01T10:00:00,5Z", ""])
def test_outline_refuses_an_update_time_the_store_would_refuse(lab, updated):
    lab.route("POST", "/api/documents.list", outline_list([outline_doc(7, updatedAt=updated)]))
    with pytest.raises(S.SourceError):
        lab.adapter("outline").scan()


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


def vikunja_list(tasks, cap=50, pages=None, counts=None):
    """Vikunja's ReadAll: a JSON array plus the page-count and result-count headers."""

    def handler(call):
        page, size = int(call["query"]["page"]), min(int(call["query"]["per_page"]), cap)
        part = tasks[(page - 1) * size : page * size]
        total = -(-len(tasks) // size)
        headers = {
            "x-pagination-total-pages": str(total if pages is None else pages(page)),
            "x-pagination-result-count": str(len(part) if counts is None else counts(page)),
        }
        return reply(part, headers=headers)

    return handler


def vikunja_page(body, pages="1", count=None):
    count = str(len(body) if isinstance(body, list) else 0) if count is None else count
    return reply(body, headers={"x-pagination-total-pages": pages, "x-pagination-result-count": count})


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


def test_vikunja_bound_uses_the_page_size_the_server_chose(lab, monkeypatch):
    monkeypatch.setattr(S, "MAX_ITEMS", 100)
    lab.route("GET", "/api/v1/tasks", vikunja_list([vikunja_task(i) for i in range(1, 101)], cap=20))
    assert len(lab.adapter("vikunja").scan()) == 100
    lab.calls.clear()
    lab.route("GET", "/api/v1/tasks", vikunja_list([vikunja_task(i) for i in range(1, 102)], cap=20))
    with pytest.raises(S.SourceError):
        lab.adapter("vikunja").scan()
    assert len(lab.calls) == 1  # six pages of twenty promise more than 100 before any is kept


def test_vikunja_scan_of_empty_source(lab):
    lab.route("GET", "/api/v1/tasks", lambda call: vikunja_page([], pages="0"))
    assert lab.adapter("vikunja").scan() == []


@pytest.mark.parametrize(
    "answer",
    [
        vikunja_page(None, pages="0"),  # Vikunja answers [] when empty, never null
        vikunja_page([], pages="0", count="1"),
        reply([], headers={"x-pagination-total-pages": "0"}),
        vikunja_page([vikunja_task(1)], count="2"),
        vikunja_page([vikunja_task(1)], count="0"),
        vikunja_page([vikunja_task(1)], count="one"),
        vikunja_page([vikunja_task(1)], count="-1"),
        vikunja_page([vikunja_task(1)], count="1" * 12),
        reply([vikunja_task(1)], headers={"x-pagination-total-pages": "1"}),
    ],
)
def test_vikunja_scan_refuses_missing_or_wrong_result_counts(lab, answer):
    lab.route("GET", "/api/v1/tasks", lambda call: answer)
    with pytest.raises(S.SourceError):
        lab.adapter("vikunja").scan()


def test_vikunja_scan_refuses_pages_declaring_more_rows_than_they_hold(lab):
    tasks = [vikunja_task(1), vikunja_task(2)]
    lab.route("GET", "/api/v1/tasks", vikunja_list(tasks, cap=1, counts=lambda page: 2))
    with pytest.raises(S.SourceError):
        lab.adapter("vikunja").scan()
    assert len(lab.calls) == 1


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
        vikunja_page([vikunja_task(1)], pages="many"),
        vikunja_page([vikunja_task(1)], pages="\u00b2"),
        vikunja_page([vikunja_task(1)], pages="0"),
        vikunja_page(None),
        vikunja_page({"tasks": []}),
        vikunja_page([vikunja_task("1")]),
        vikunja_page([vikunja_task(1, description=None)]),
        vikunja_page([vikunja_task(1, updated=None)]),
        reply({"code": 11, "message": "x"}, 401),
        reply({"code": 11, "message": "x"}, 403),
        reply({"message": "x"}, 500),
    ],
)
def test_vikunja_scan_refuses_malformed_answers_and_denial(lab, answer):
    lab.route("GET", "/api/v1/tasks", lambda call: answer)
    with pytest.raises(S.SourceError):
        lab.adapter("vikunja").scan()


def vikunja_project(i, **extra):
    return {"id": i, "title": f"Project {i}", "is_archived": False, "parent_project_id": 0} | extra


def test_vikunja_get(lab):
    lab.route("GET", "/api/v1/tasks/7", lambda call: reply(vikunja_task(7)))
    lab.route("GET", "/api/v1/projects/3", lambda call: reply(vikunja_project(3)))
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
    assert [c["path"] for c in lab.calls] == ["/api/v1/tasks/7", "/api/v1/projects/3"]
    assert adapter.get("8") is None and adapter.get("9") is None
    for bad in ("10", "11"):
        with pytest.raises(S.SourceError):
            adapter.get(bad)
    calls = len(lab.calls)
    for impossible in ("7?x=1", "../7", "0", "", 7):
        assert adapter.get(impossible) is None
    assert len(lab.calls) == calls


def test_vikunja_task_whose_project_was_archived_after_the_scan_is_missing(lab):
    project = vikunja_project(3)
    lab.route("GET", "/api/v1/tasks", vikunja_list([vikunja_task(7)]))
    lab.route("GET", "/api/v1/tasks/7", lambda call: reply(vikunja_task(7)))
    lab.route("GET", "/api/v1/projects/3", lambda call: reply(project))
    adapter = lab.adapter("vikunja")
    (scanned,) = adapter.scan()
    assert adapter.get("7") == scanned
    project["is_archived"] = True  # Vikunja still serves the task itself
    assert adapter.get("7") is None


@pytest.mark.parametrize(
    "answer", [reply({"code": 3001, "message": "not found"}, 404), reply({"message": "Forbidden"}, 403)]
)
def test_vikunja_task_whose_project_is_gone_or_hidden_is_missing(lab, answer):
    lab.route("GET", "/api/v1/tasks/7", lambda call: reply(vikunja_task(7)))
    lab.route("GET", "/api/v1/projects/3", lambda call: answer)
    assert lab.adapter("vikunja").get("7") is None


@pytest.mark.parametrize("status", [200, 403, 404], ids=["archived", "forbidden", "gone"])
@pytest.mark.parametrize("wrong_id", [True, False], ids=["wrong-task", "missing-description"])
def test_vikunja_rejects_invalid_task_before_project_lookup(lab, status, wrong_id):
    task = vikunja_task(8 if wrong_id else 7)
    if not wrong_id:
        del task["description"]
    lab.route("GET", "/api/v1/tasks/7", lambda call: reply(task))
    lab.route("GET", "/api/v1/projects/3", lambda call: reply(vikunja_project(3, is_archived=True), status))
    with pytest.raises(S.SourceError) as error:
        lab.adapter("vikunja").get("7")
    assert [c["path"] for c in lab.calls] == ["/api/v1/tasks/7"]
    message = "answered another document" if wrong_id else "answered an invalid or oversized record"
    assert_fixed_refusal(error, "vikunja", message)


@pytest.mark.parametrize(
    "task, project",
    [
        (vikunja_task(7), reply(vikunja_project(4))),  # another project
        (vikunja_task(7), reply(vikunja_project(3, is_archived=None))),
        (vikunja_task(7), reply(vikunja_project(3, is_archived="false"))),
        (vikunja_task(7), reply({"id": 3, "title": "Project 3"})),
        (vikunja_task(7), reply([vikunja_project(3)])),
        (vikunja_task(7), reply({"message": "Unauthorized"}, 401)),
        (vikunja_task(7), reply({"message": "x"}, 500)),
        (vikunja_task(7, project_id=None), reply(vikunja_project(3))),
        (vikunja_task(7, project_id=0), reply(vikunja_project(3))),
        (vikunja_task(7, project_id="3"), reply(vikunja_project(3))),
    ],
)
def test_vikunja_get_fails_closed_when_the_project_state_is_unknown(lab, task, project):
    lab.route("GET", "/api/v1/tasks/7", lambda call: reply(task))
    lab.route("GET", "/api/v1/projects/3", lambda call: project)
    with pytest.raises(S.SourceError):
        lab.adapter("vikunja").get("7")
    assert all(c["path"] in ("/api/v1/tasks/7", "/api/v1/projects/3") for c in lab.calls)


@pytest.mark.parametrize("project_id", [None, 0, -1, "3", True])
def test_vikunja_scan_refuses_tasks_without_a_valid_project(lab, project_id):
    lab.route("GET", "/api/v1/tasks", vikunja_list([vikunja_task(7, project_id=project_id)]))
    with pytest.raises(S.SourceError):
        lab.adapter("vikunja").scan()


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


def test_karakeep_scan_refuses_a_short_page_that_promises_more(lab):
    # Karakeep reads limit + 1 rows and sends a cursor only when the extra row exists,
    # so a page with a cursor always holds exactly the limit asked for.
    marks = [karakeep_bookmark(i) for i in range(1, 4)]

    def handler(call):
        if "cursor" not in call["query"]:
            return reply({"bookmarks": marks[:1], "nextCursor": "bm0002_2026-11-01T10:00:00.000Z"})
        return reply({"bookmarks": marks[1:], "nextCursor": None})

    lab.route("GET", "/api/v1/bookmarks", handler)
    with pytest.raises(S.SourceError):
        lab.adapter("karakeep").scan()
    assert len(lab.calls) == 1


@pytest.mark.parametrize("limit, total", [(3, 3), (3, 4)])
def test_karakeep_scan_holds_at_most_the_item_bound(lab, monkeypatch, limit, total):
    monkeypatch.setattr(S, "MAX_ITEMS", limit)
    lab.route("GET", "/api/v1/bookmarks", karakeep_list([karakeep_bookmark(i) for i in range(1, total + 1)]))
    if total <= limit:
        assert len(lab.adapter("karakeep").scan()) == total
    else:
        with pytest.raises(S.SourceError):
            lab.adapter("karakeep").scan()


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


@pytest.mark.parametrize("opening, closing", [(b"[", b"]"), (b'{"a":', b"}")])
def test_nesting_under_the_value_cap_but_too_deep_to_parse_is_malformed(lab, opening, closing):
    depth = 40_000  # under MAX_JSON_VALUES even at two values a level, past CPython 3.13's C recursion limit
    assert 2 * depth + 20 < S.MAX_JSON_VALUES
    raw = b'{"count":0,"next":null,"results":[],"extra":' + opening * depth + b"1" + closing * depth + b"}"
    lab.route("GET", "/api/documents/", lambda call: reply(raw))
    with pytest.raises(S.SourceError) as error:
        lab.adapter("paperless").scan()
    assert_fixed_refusal(error, "paperless", "answered malformed JSON")


@pytest.mark.parametrize("name", ["paperless", "vikunja"])
@pytest.mark.parametrize("big", [10**18, 2**63 - 1, 2**63])
def test_numeric_ids_get_could_not_read_are_refused(lab, name, big):
    raw = raw_record(name, b"text").replace(b'{"id": 1,', b'{"id": %d,' % big, 1)
    assert raw.startswith(b'{"id": %d,' % big)
    serve(lab, name, raw)
    with pytest.raises(S.SourceError):
        lab.adapter(name).scan()


@pytest.mark.parametrize("name", ["paperless", "vikunja"])
def test_the_largest_numeric_id_round_trips_through_scan_and_get(lab, name):
    big = 10**18 - 1
    raw = raw_record(name, b"text").replace(b'{"id": 1,', b'{"id": %d,' % big, 1)
    serve(lab, name, raw)
    (doc,) = lab.adapter(name).scan()
    assert doc["id"] == str(big)
    assert lab.adapter(name).ids.fullmatch(doc["id"])  # get() would send the request


def test_text_of_exactly_one_mebibyte_is_accepted(lab):
    body = "x" * (1024 * 1024 - len("Scan 1\n\n"))
    lab.route("GET", "/api/documents/", lambda call: reply({"count": 1, "next": None, "results": [paperless_doc(1, content=body)]}))
    (got,) = lab.adapter("paperless").scan()
    assert len(got["text"].encode()) == 1024 * 1024


@pytest.mark.parametrize("extra, fits", [("", True), ("\u00e9", False)])
def test_the_text_bound_counts_utf8_bytes(lab, extra, fits):
    body = "\U0001f600" * ((1024 * 1024 - len("Scan 1\n\n")) // 4) + extra  # four bytes each
    lab.route("GET", "/api/documents/", lambda call: reply({"count": 1, "next": None, "results": [paperless_doc(1, content=body)]}))
    if fits:
        (got,) = lab.adapter("paperless").scan()
        assert len(got["text"].encode()) == 1024 * 1024
    else:
        with pytest.raises(S.SourceError):
            lab.adapter("paperless").scan()


# --- strict JSON and encoding ------------------------------------------------------------


def record(name, text):
    """A valid record of the source whose indexed text ends with ``text``."""
    return {
        "outline": lambda: outline_doc(1, text=text),
        "paperless": lambda: paperless_doc(1, content=text),
        "vikunja": lambda: vikunja_task(1, description=text),
        "karakeep": lambda: karakeep_bookmark(1, content={"type": "text", "text": text, "sourceUrl": None}),
    }[name]()


def listing(name, item: bytes):
    """(method, path, answer): one page listing exactly the raw JSON record ``item``."""
    if name == "outline":
        return "POST", "/api/documents.list", reply(b'{"pagination":{"offset":0,"limit":10,"total":1},"data":[' + item + b"]}")
    if name == "paperless":
        return "GET", "/api/documents/", reply(b'{"count":1,"next":null,"previous":null,"results":[' + item + b"]}")
    if name == "vikunja":
        counts = {"x-pagination-total-pages": "1", "x-pagination-result-count": "1"}
        return "GET", "/api/v1/tasks", reply(b"[" + item + b"]", headers=counts)
    return "GET", "/api/v1/bookmarks", reply(b'{"bookmarks":[' + item + b'],"nextCursor":null}')


def raw_record(name, payload: bytes) -> bytes:
    """A record's JSON with ``payload`` spliced in, unescaped, as the end of its text."""
    return json.dumps(record(name, "PAYLOAD")).encode().replace(b"PAYLOAD", payload)


def serve(lab, name, item: bytes):
    method, path, answer = listing(name, item)
    lab.route(method, path, lambda call: answer)


def assert_fixed_refusal(error, name, message):
    assert str(error.value) == f"{name} {message}"
    assert error.value.__cause__ is None and error.value.__suppress_context__


@pytest.mark.parametrize("name", sorted(KEYS))
@pytest.mark.parametrize(
    "payload, expected",
    [
        (b"caf\xc3\xa9", "caf\u00e9"),
        (b"\xf0\x9f\x98\x80", "\U0001f600"),
        (b"\\ud83d\\ude00", "\U0001f600"),  # an escaped surrogate pair
        (b"\\u00e9", "\u00e9"),
        (b"\\\\ud800", "\\ud800"),  # an escaped backslash, then plain letters
    ],
)
def test_utf8_text_and_valid_escapes_are_read(lab, name, payload, expected):
    serve(lab, name, raw_record(name, payload))
    (doc,) = lab.adapter(name).scan()
    assert doc["text"].endswith(expected)


BAD_TEXT = [
    pytest.param(b"\\ud800", id="lone-high-surrogate"),
    pytest.param(b"\\uDC00", id="lone-low-surrogate"),
    pytest.param(b"\\ude00\\ud83d", id="reversed-pair"),
    pytest.param(b"\xed\xa0\x80", id="utf8-encoded-surrogate"),
    pytest.param(b"\xff", id="invalid-byte"),
    pytest.param(b"\xc3", id="truncated-sequence"),
    pytest.param(b"\xc0\xaf", id="overlong"),
]


@pytest.mark.parametrize("name", sorted(KEYS))
@pytest.mark.parametrize("payload", BAD_TEXT)
def test_malformed_text_encoding_is_a_fixed_refusal(lab, name, payload):
    serve(lab, name, raw_record(name, payload))
    with pytest.raises(S.SourceError) as error:
        lab.adapter(name).scan()
    assert_fixed_refusal(error, name, "answered malformed JSON")


BAD_MEMBERS = [
    pytest.param(lambda raw: b'{"title":"shadow",' + raw[1:], id="duplicate-record-member"),
    pytest.param(lambda raw: raw[:-1] + b',"extra":{"a":1,"a":1}}', id="duplicate-nested-member"),
    pytest.param(lambda raw: raw[:-1] + b',"extra":NaN}', id="nan"),
    pytest.param(lambda raw: raw[:-1] + b',"extra":Infinity}', id="infinity"),
    pytest.param(lambda raw: raw[:-1] + b',"extra":-Infinity}', id="minus-infinity"),
    pytest.param(lambda raw: raw[:-1] + b',"extra":1e999}', id="overflowing-number"),
    pytest.param(lambda raw: raw[:-1] + b',"extra":' + b"9" * 5000 + b"}", id="huge-integer"),
    # under Python's own 4300-digit guard, so only the adapter's 20-character bound refuses it
    pytest.param(lambda raw: raw[:-1] + b',"extra":' + b"9" * 4000 + b"}", id="long-integer"),
    pytest.param(lambda raw: raw[:-1] + b',"extra":' + b"1" * 21 + b"}", id="integer-of-21-digits"),
]


@pytest.mark.parametrize("name", sorted(KEYS))
@pytest.mark.parametrize("change", BAD_MEMBERS)
def test_duplicate_members_and_non_finite_numbers_are_a_fixed_refusal(lab, name, change):
    serve(lab, name, change(raw_record(name, b"text")))
    with pytest.raises(S.SourceError) as error:
        lab.adapter(name).scan()
    assert_fixed_refusal(error, name, "answered malformed JSON")


def test_a_duplicate_deletion_marker_cannot_revive_an_outline_document(lab):
    doc = outline_doc(7)
    shadowed = b'{"deletedAt":"2026-12-02T10:00:00.000Z",' + json.dumps(doc).encode()[1:]
    lab.route("POST", "/api/documents.info", lambda call: reply(b'{"data":' + shadowed + b"}"))
    serve(lab, "outline", shadowed)
    adapter = lab.adapter("outline")
    for call in (adapter.scan, lambda: adapter.get(doc["id"])):
        with pytest.raises(S.SourceError) as error:
            call()
        assert_fixed_refusal(error, "outline", "answered malformed JSON")


def paperless_page_bytes():
    return json.dumps({"count": 1, "next": None, "results": [paperless_doc(1, content="caf\u00e9")]}, ensure_ascii=False)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(lambda text: text.encode("utf-16"), id="utf-16"),
        pytest.param(lambda text: text.encode("utf-16-le"), id="utf-16-le"),
        pytest.param(lambda text: text.encode("utf-32"), id="utf-32"),
        pytest.param(lambda text: b"\xef\xbb\xbf" + text.encode(), id="utf-8-bom"),
        pytest.param(lambda text: text.encode("latin-1"), id="latin-1"),
    ],
)
def test_bodies_that_are_not_plain_utf8_are_a_fixed_refusal(lab, body):
    raw = body(paperless_page_bytes())
    lab.route("GET", "/api/documents/", lambda call: reply(raw))
    with pytest.raises(S.SourceError) as error:
        lab.adapter("paperless").scan()
    assert_fixed_refusal(error, "paperless", "answered malformed JSON")


@pytest.mark.parametrize(
    "ctype, ok",
    [
        ("application/json", True),
        ("application/json; charset=utf-8", True),
        ('Application/JSON; Charset="UTF-8"', True),
        ("application/json; version=10", True),
        ("application/json; charset=iso-8859-1", False),
        ("application/json; charset=utf-16", False),
        ("application/problem+json", False),
    ],
)
def test_only_utf8_json_media_types_are_read(lab, ctype, ok):
    raw = paperless_page_bytes().encode()
    lab.route("GET", "/api/documents/", lambda call: reply(raw, ctype=ctype))
    if ok:
        assert lab.adapter("paperless").scan()[0]["text"] == "Scan 1\n\ncaf\u00e9"
    else:
        with pytest.raises(S.SourceError):
            lab.adapter("paperless").scan()


@pytest.mark.parametrize("encoding", ["gzip", "deflate", "br", "zstd", "identity, gzip"])
def test_encoded_answers_are_refused_before_decoding(lab, encoding):
    raw = paperless_page_bytes().encode()
    body = gzip.compress(raw) if encoding == "gzip" else raw
    lab.route("GET", "/api/documents/", lambda call: reply(body, headers={"Content-Encoding": encoding}))
    with pytest.raises(S.SourceError):
        lab.adapter("paperless").scan()
    assert lab.calls[0]["headers"]["accept-encoding"] == "identity"


def test_an_answer_declared_too_large_is_refused_unread(monkeypatch):
    monkeypatch.setattr(S, "MAX_BODY_BYTES", 1024)
    read = []

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            read.append(True)
            yield b"{}"

    def handler(request):
        return httpx.Response(200, headers={"content-type": "application/json", "content-length": "1025"}, stream=Body())

    adapter = S.sources(["paperless"], transport=httpx.MockTransport(handler))["paperless"]
    with pytest.raises(S.SourceError) as error:
        adapter.scan()
    assert_fixed_refusal(error, "paperless", "answer is too large")
    assert read == []


def test_answers_with_too_many_json_values_are_refused(lab, monkeypatch):
    monkeypatch.setattr(S, "MAX_JSON_VALUES", 1000)
    crowded = {"count": 1, "next": None, "results": [paperless_doc(1, extra=[0] * 1000)]}
    lab.route("GET", "/api/documents/", lambda call: reply(crowded))
    with pytest.raises(S.SourceError) as error:
        lab.adapter("paperless").scan()
    assert_fixed_refusal(error, "paperless", "answer is too large")
    # punctuation inside strings is text, not structure
    wordy = {"count": 1, "next": None, "results": [paperless_doc(1, content='a, b: [c] {d} "e" \\ ' * 2000)]}
    lab.route("GET", "/api/documents/", lambda call: reply(wordy))
    assert lab.adapter("paperless").scan()[0]["text"].endswith('{d} "e" \\')


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b'"' + b'\\"' * 2_000_000, id="unterminated-escapes"),
        pytest.param(b'["' + b'a\\"' * 1_000_000, id="unterminated-string"),
        pytest.param(b'"",' * 1_000_000, id="many-strings"),
        pytest.param(b"[" + b"{}," * 1_000_000 + b"{}]", id="many-objects"),
    ],
)
def test_hostile_answers_are_refused_quickly(lab, body):
    lab.route("GET", "/api/documents/", lambda call: reply(body))
    started = time.monotonic()
    with pytest.raises(S.SourceError):
        lab.adapter("paperless").scan()
    assert time.monotonic() - started < 5


# --- aggregate bounds --------------------------------------------------------------------


def held(docs):
    """Memory the documents take as Python objects: each dict and its strings."""
    return sum(sys.getsizeof(d) + sum(sys.getsizeof(v) for v in d.values()) for d in docs)


def test_bounds_fit_the_sync_job():
    assert S.MAX_ITEMS == 20_000  # the sync's own per-source cap
    assert S.MAX_SCAN_BYTES == 128 * 1024 * 1024
    assert S.MAX_BODY_BYTES == 8 * 1024 * 1024
    assert S.MAX_TEXT_BYTES == 1024 * 1024
    # one answer decodes to at most 4 bytes per input byte, twice (text, then strings),
    # plus about 128 bytes per JSON value; with a full inventory that stays under half
    # of the sync job's 1 GiB memory limit
    worst = S.MAX_SCAN_BYTES + 9 * S.MAX_BODY_BYTES + 128 * S.MAX_JSON_VALUES
    assert worst <= 512 * 1024 * 1024
    assert (S.TIMEOUT.connect, S.TIMEOUT.read, S.TIMEOUT.write, S.TIMEOUT.pool) == (30.0, 30.0, 30.0, 30.0)


def test_scan_refuses_an_inventory_over_the_memory_bound_before_keeping_it(lab, monkeypatch):
    docs = [paperless_doc(i, content="x" * 5000) for i in range(1, 31)]
    lab.route("GET", "/api/documents/", paperless_list(docs))
    full = lab.adapter("paperless").scan()
    monkeypatch.setattr(S, "MAX_SCAN_BYTES", held(full))
    assert lab.adapter("paperless").scan() == full
    monkeypatch.setattr(S, "MAX_SCAN_BYTES", held(full[:15]))
    lab.calls.clear()
    with pytest.raises(S.SourceError) as error:
        lab.adapter("paperless").scan()
    assert len(lab.calls) == 2  # stopped on the page that crossed the bound
    assert "x" * 10 not in str(error.value)


def test_the_memory_bound_counts_wide_characters(lab, monkeypatch):
    def scan(content):
        lab.route("GET", "/api/documents/", paperless_list([paperless_doc(1, content=content)]))
        return lab.adapter("paperless").scan()

    narrow = scan("x" * 10_000)
    monkeypatch.setattr(S, "MAX_SCAN_BYTES", held(narrow) + 1000)
    assert scan("x" * 10_000) == narrow
    with pytest.raises(S.SourceError):
        scan("x" * 9_999 + "\U0001f600")  # same length and nearly the same UTF-8 size, four times the memory


# --- visibility is re-read, never remembered ----------------------------------------------


DETAIL = {
    "outline": ("POST", "/api/documents.info", lambda: reply({"data": record("outline", "body")})),
    "paperless": ("GET", "/api/documents/1/", lambda: reply(record("paperless", "body"))),
    "vikunja": ("GET", "/api/v1/tasks/1", lambda: reply(record("vikunja", "body"))),
    "karakeep": ("GET", "/api/v1/bookmarks/bm0001", lambda: reply(record("karakeep", "body"))),
}


@pytest.mark.parametrize("name", sorted(KEYS))
@pytest.mark.parametrize("status", [403, 404])
def test_a_record_hidden_or_removed_after_the_scan_is_missing(lab, name, status):
    serve(lab, name, json.dumps(record(name, "body")).encode())
    method, path, answer = DETAIL[name]
    lab.route(method, path, lambda call: answer())
    lab.route("GET", "/api/v1/projects/3", lambda call: reply(vikunja_project(3)))
    adapter = lab.adapter(name)
    (scanned,) = adapter.scan()
    assert adapter.get(scanned["id"]) == scanned
    lab.route(method, path, lambda call: reply({"message": "gone"}, status))
    assert adapter.get(scanned["id"]) is None


def test_import_reads_no_credentials(monkeypatch):
    import importlib

    for var in KEYS.values():
        monkeypatch.delenv(var)
    importlib.reload(S)
    assert S.sources([]) == {}
