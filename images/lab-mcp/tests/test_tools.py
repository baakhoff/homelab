"""The tools against a pretend lab: every upstream is an httpx mock.

Run from images/lab-mcp:  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. uv run --no-project --python 3.13 --with-requirements requirements.txt --with pytest --with reportlab pytest -q -p no:cacheprovider
"""

import asyncio
import io
import json
import zipfile
import os

import httpx
import pytest

os.environ.update(
    OUTLINE_API_KEY="k", VIKUNJA_API_TOKEN="k", KARAKEEP_API_KEY="k", IMMICH_API_KEY="k", PAPERLESS_API_TOKEN="k",
    MEALIE_API_TOKEN="k", HOME_ASSISTANT_TOKEN="k", CLICKHOUSE_PASSWORD="k", MANYFOLD_CLIENT_ID="i",
    MANYFOLD_CLIENT_SECRET="s", BMM_API_TOKEN="k",
)

from lab_mcp import core, services, tools  # noqa: E402

SEEN: list[httpx.Request] = []
# Outline documents as last written, by id: documents.info reads them back from here.
PAGES: dict[str, dict] = {}
PHOTO = "11111111-2222-3333-4444-555555555555"
PHOTO2 = "22222222-2222-3333-4444-555555555555"
ANNA, BORIS, NOBODY = (f"{n}aaaaaaa-0000-0000-0000-000000000000" for n in "abc")


def picture(width: int, height: int) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (width, height), "navy").save(out, "JPEG")
    return out.getvalue()


def lab(request: httpx.Request) -> httpx.Response:
    SEEN.append(request)
    host, path = request.url.host.split(".")[0], request.url.path
    body = json.loads(request.content) if request.headers.get("content-type", "").startswith("application/json") else None
    if host == "outline":
        assert request.headers["authorization"] == "Bearer k"
        doc = {"id": "d1", "title": "Boiler", "updatedAt": "2026-11-01T10:00:00Z", "url": "/doc/boiler-Ab12Cd34"}
        other_docs = [
            {"id": "d2", "title": "Unlinked", "updatedAt": doc["updatedAt"]},
            {"id": "d3", "title": "Absolute", "updatedAt": doc["updatedAt"], "url": "https://wiki.example/doc/absolute"},
            {"id": "d4", "title": "Not a URL", "updatedAt": doc["updatedAt"], "url": 5},
            {"id": "d5", "title": "Network path", "updatedAt": doc["updatedAt"], "url": "//wiki.example/x"},
        ]
        if path == "/api/documents.search" and request.method == "POST":
            assert body is not None
            hits = [{"context": "the <b>boiler</b> manual", "document": doc}]
            if body["query"] == "link cases":
                hits.extend({"context": "", "document": other} for other in other_docs)
            return httpx.Response(200, json={"data": hits})
        if path == "/api/documents.info" and request.method == "POST":
            assert body is not None
            if body["id"] in PAGES:
                return httpx.Response(200, json={"data": PAGES[body["id"]]})
            found = next(item for item in [doc, *other_docs] if item["id"] == body["id"])
            return httpx.Response(200, json={"data": {**found, "text": "Pressure 1.5 bar.", "revision": 3}})
        if path == "/api/collections.list":
            return httpx.Response(200, json={"data": [{"id": "c1", "name": "House"}]})
        if path == "/api/documents.create":
            assert body["collectionId"] == "c1" and body["publish"] is True
            PAGES["d2"] = {"id": "d2", "title": body["title"], "text": body["text"], "revision": 1, "collectionId": "c1"}
            return httpx.Response(200, json={"data": PAGES["d2"]})
        if path == "/api/documents.update":
            assert body == {"id": "d1", "text": "more", "append": True, "lastRevision": 3}
            PAGES["d1"] = {**doc, "text": "Pressure 1.5 bar." + body["text"], "revision": 4}
            return httpx.Response(200, json={"data": PAGES["d1"]})
    if host == "vikunja":
        if path == "/api/v1/tasks" and request.method == "GET":
            assert request.url.params["filter"] == "done = false"
            return httpx.Response(200, json=[{"id": 7, "title": "Buy salt", "done": False, "due_date": "0001-01-01T00:00:00Z", "project_id": 1}],
                                  headers={"x-pagination-total-pages": "1"})
        if path == "/api/v1/projects":
            return httpx.Response(200, json=[{"id": 1, "title": "Inbox"}, {"id": 2, "title": "House"}],
                                  headers={"x-pagination-total-pages": "1"})
        if path == "/api/v1/projects/2/tasks" and request.method == "PUT":
            assert body == {"title": "Fix tap", "due_date": "2026-12-01T12:00:00Z"}
            return httpx.Response(201, json={"id": 8, "project_id": 2, "done": False, **body})
        if path == "/api/v1/tasks/7" and request.method == "GET":
            return httpx.Response(200, json={"id": 7, "title": "Buy salt", "done": False, "project_id": 1, "priority": 3})
        if path == "/api/v1/tasks/7" and request.method == "DELETE":
            return httpx.Response(200, json={"message": "Successfully deleted."})
        if path == "/api/v1/tasks/99":
            return httpx.Response(404, json={"message": "The task does not exist."})
        if path == "/api/v1/tasks/7" and request.method == "POST":
            assert body["done"] is True and body["priority"] == 3
            return httpx.Response(200, json=body)
        if path == "/api/v1/docs.json":
            return httpx.Response(200, json={"paths": {"/labels": {"get": {"summary": "Get all labels", "parameters": [{"in": "query", "name": "s"}]},
                                                                  "put": {"summary": "Create a label", "parameters": [{"in": "body", "schema": {"$ref": "#/definitions/Label"}}]}}},
                                             "definitions": {"Label": {"properties": {"title": {}, "hex_color": {}}}}})
        if path == "/api/v1/labels" and request.method == "PUT":
            return httpx.Response(201, json={"id": 3, **body})
    if host == "karakeep":
        if path == "/api/v1/bookmarks/search":
            return httpx.Response(200, json={"bookmarks": [{"id": "b1", "createdAt": "2026-10-01T00:00:00Z", "tags": [{"name": "diy"}], "content": {"type": "link", "url": "https://example.org/a", "title": "A guide"}}]})
        if path == "/api/v1/bookmarks" and request.method == "POST":
            assert body == {"type": "link", "url": "https://example.org/b", "note": "later"}
            return httpx.Response(201, json={"id": "b2"})
    if host == "immich-server":
        assert request.headers["x-api-key"] == "k"
        if path == "/api/search/smart":
            return httpx.Response(200, json={"assets": {"items": [{"id": PHOTO, "originalFileName": "IMG_1.jpg", "type": "IMAGE", "localDateTime": "2026-07-04T12:30:00.000Z", "exifInfo": {"city": "Novi Sad", "country": "Serbia"}}]}})
        if path == f"/api/assets/{PHOTO}/thumbnail":
            return httpx.Response(200, content=b"\xff\xd8jpeg", headers={"content-type": "image/jpeg"})
        if path == "/api/people":
            return httpx.Response(200, json={"hasNextPage": False, "people": [{"id": ANNA, "name": "Anna"}, {"id": BORIS, "name": "Boris"}, {"id": NOBODY, "name": ""}]})
        if path.endswith("/statistics"):
            return httpx.Response(200, json={"assets": {ANNA: 12, BORIS: 40, NOBODY: 3}[path.split("/")[3]]})
        if path == "/api/search/metadata":
            assert body["personIds"] == [ANNA] and body["type"] == "IMAGE"
            return httpx.Response(200, json={"assets": {"nextPage": "2", "items": [{"id": PHOTO2, "originalFileName": "IMG_2.jpg", "localDateTime": "2026-08-01T09:00:00.000Z"}]}})
        if path == "/api/faces":
            if request.url.params["id"] != PHOTO2:
                return httpx.Response(200, json=[])
            box = {"imageWidth": 200, "imageHeight": 100}
            return httpx.Response(200, json=[
                {**box, "boundingBoxX1": 0, "boundingBoxY1": 0, "boundingBoxX2": 90, "boundingBoxY2": 90, "person": {"id": BORIS}},
                {**box, "boundingBoxX1": 150, "boundingBoxY1": 20, "boundingBoxX2": 170, "boundingBoxY2": 40, "person": {"id": ANNA}}])
        if path == f"/api/assets/{PHOTO2}/thumbnail":
            return httpx.Response(200, content=picture(400, 200), headers={"content-type": "image/jpeg"})
        if path == f"/api/assets/{PHOTO2}/original":
            return httpx.Response(200, content=b"heic bytes", headers={"content-type": "image/heic", "content-disposition": 'attachment; filename="IMG_2.HEIC"'})
    if host == "paperless":
        assert request.headers["authorization"] == "Token k"
        if path == "/api/documents/" and request.method == "GET":
            return httpx.Response(200, json={"count": 1, "results": [{"id": 5, "title": "Washer warranty", "created": "2025-03-02", "__search_hit__": {"highlights": "<span>warranty</span> until 2028"}}]})
        if path == "/api/documents/5/":
            return httpx.Response(200, json={"id": 5, "title": "Washer warranty", "created": "2025-03-02", "content": "Valid until 2028."})
        if path == "/api/documents/5/download/":
            return httpx.Response(200, content=b"%PDF-1.4 x", headers={"content-type": "application/pdf", "content-disposition": 'attachment; filename="washer warranty.pdf"'})
        if path == "/api/documents/post_document/":
            assert b'name="document"; filename="note.txt"' in request.content and b'name="title"' in request.content
            return httpx.Response(200, json="task-uuid")
    if host == "mealie":
        if path == "/api/recipes":
            return httpx.Response(200, json={"items": [{"slug": "borscht", "name": "Borscht", "description": "Beet soup"}]})
        if path == "/api/recipes/borscht":
            return httpx.Response(200, json={"name": "Borscht", "recipeYield": "6", "recipeIngredient": [{"display": "3 beets"}], "recipeInstructions": [{"text": "Boil."}]})
    if host == "home-assistant":
        if path == "/api/states":
            return httpx.Response(200, json=[{"entity_id": "light.kitchen", "state": "off", "attributes": {"friendly_name": "Kitchen"}},
                                             {"entity_id": "sensor.t", "state": "21.5", "attributes": {"friendly_name": "Hall temperature", "unit_of_measurement": "°C"}}])
        if path == "/api/services/light/turn_on":
            assert body == {"entity_id": "light.kitchen"}
            return httpx.Response(200, json=[{"entity_id": "light.kitchen", "state": "on"}])
    if host == "firefly-broker":
        assert "authorization" not in request.headers
        if path == "/v1/accounts":
            return httpx.Response(200, json={"data": [{"id": "1", "attributes": {"name": "Main", "current_balance": "100.50", "currency_code": "EUR", "type": "asset"}}]})
        if path == "/v1/transactions":
            assert request.url.params["start"] == "2026-11-01"
            return httpx.Response(200, json={"data": [{"id": "9", "attributes": {"transactions": [{"date": "2026-11-02T00:00:00+01:00", "type": "withdrawal", "amount": "12.500000000000", "currency_code": "EUR", "source_name": "Main", "destination_name": "Shop", "description": "Bread", "category_name": "Groceries"}]}}]})
    if host == "bmm" and path == "/api/v1/auth/me":
        assert request.headers["authorization"] == "Bearer k"
        return httpx.Response(200, json={"via": "token", "scopes": ["audit:read"]})
    if host == "manyfold":
        if path == "/oauth/token":
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 7200})
        if path == "/models":
            assert request.headers["authorization"] == "Bearer tok" and "manyfold" in request.headers["accept"]
            return httpx.Response(200, json={"totalItems": 0})
    if host == "kube-prometheus-stack-prometheus" and path in ("/api/v1/alerts", "/api/v1/query"):
        key = "alerts" if path.endswith("/alerts") else "result"
        return httpx.Response(200, json={"status": "success", "data": {key: []}})
    if host == "kube-prometheus-stack-alertmanager" and request.method == "GET":
        assert "authorization" not in request.headers
        if path == "/api/v2/alerts":
            return httpx.Response(200, json=[{"labels": {"alertname": "ExampleQueueSlow"}}])
        if path == "/api/v2/alerts/groups":
            return httpx.Response(200, json=[{"receiver": {"name": "example-team"}}])
        if path == "/api/v2/silences":
            return httpx.Response(200, json=[{"status": {"state": "active"}}])
    if host == "clickhouse":
        assert request.headers["x-clickhouse-user"] == "labmcp"
        sql = request.content.decode()
        if "system.tables" in sql:
            return httpx.Response(200, json={"meta": [{"name": "table"}, {"name": "rows"}, {"name": "comment"}], "data": [["ods.vikunja_tasks", "42", "Tasks"], ["ods.logs", "9", "Logs"]]})
        if "system.columns" in sql:
            assert "database = 'ods' AND table = 'vikunja_tasks'" in sql
            return httpx.Response(200, json={"meta": [], "data": [["id", "UInt64", "the task"]]})
        if sql == "SELECT test_values":
            return httpx.Response(200, json={
                "meta": [{"name": name, "type": kind} for name, kind in (
                    ("u8", "UInt8"), ("i64", "Int64"), ("f64", "Float64"), ("f32", "Float32"),
                    ("off", "Bool"), ("on", "Bool"), ("missing", "Nullable(UInt8)"),
                    ("obj", "JSON"), ("arr", "Array(Bool)"),
                )],
                "data": [[0, 0, 0.0, -0.0, False, True, None, {"ok": False}, [True, False]]],
            })
        if sql == "SELECT cell_lengths":
            return httpx.Response(200, json={"meta": [{"name": "s"}], "data": [
                ["a" * 299], ["b" * 300], ["c" * 301], ["d" * 301 + "…"], ["e" * 299 + "…"],
            ]})
        if sql == "SELECT real_ellipsis":
            return httpx.Response(200, json={"meta": [{"name": "s"}], "data": [["a" * 299 + "…"]]})
        if sql == "SELECT wide_rows":
            return httpx.Response(200, json={"meta": [{"name": "s"}], "data": [
                [f"{i:03d} " + "x" * 296] for i in range(100)
            ]})
        if "boom" in sql:
            return httpx.Response(403, text="Code: 164. DB::Exception: Cannot execute query in readonly mode")
        return httpx.Response(200, json={"meta": [{"name": "n"}], "data": [[1], [2], [3]], "rows": 3})
    if host == "searxng":
        assert request.url.params["format"] == "json"
        bad_link = {"title": "Hostless", "url": "http:///go/abc"}
        if request.url.params["q"] == "mixed links":
            return httpx.Response(200, json={"answers": [{"answer": "A direct answer"}], "results": [
                bad_link, {"title": "Usable", "url": "https://usable.example/a", "content": "First usable result"},
                {"title": "Missing URL"}, {"title": "FTP", "url": "ftp://usable.example/b"},
                {"title": "Another", "url": "http://usable.example/c"},
            ]})
        if request.url.params["q"] == "malformed link":
            return httpx.Response(200, json={"results": [
                {"title": "Bad IDN", "url": "http://xn--/x"},
                {"title": "Usable", "url": "https://usable.example/a", "content": "A result"},
            ]})
        if request.url.params["q"] == "hostless links":
            return httpx.Response(200, json={"results": [bad_link, {"url": "https:///missing"}]})
        return httpx.Response(200, json={"results": [{"title": "Kubernetes", "url": "https://kubernetes.io/", "content": "Production-grade"}]})
    if host == "cobalt":
        if request.method == "POST":
            assert body["url"] == "https://video.example/watch?v=1" and body["downloadMode"] == "audio"
            return httpx.Response(200, json={"status": "tunnel", "url": "https://cobalt.lab.example/tunnel?id=1&sig=2", "filename": "song.mp3"})
        if path == "/tunnel":
            assert request.url.params["sig"] == "2"
            return httpx.Response(200, content=b"ID3 audio", headers={"content-type": "audio/mpeg"})
    if host == "stirling-pdf" and path == "/api/v1/misc/ocr-pdf":
        assert request.content.count(b'name="languages"') == 2 and b'name="fileInput"' in request.content
        return httpx.Response(200, content=b"%PDF-1.4 ocr", headers={"content-type": "application/pdf"})
    if host == "news":
        if path == "/old":
            return httpx.Response(302, headers={"location": "/article"})
        pages = {
            "/title-only": "<html><head><title>News</title></head><body><script>load()</script></body></html>",
            "/menu-only": ("<html><body><footer><nav><a href='/'>Menu</a></nav>"
                           "<aside>Sidebar</aside>Footer</footer></body></html>"),
            "/blank": "<html><body></body></html>",
            "/preview": ("<html><head><title>Page</title>"
                         "<meta content='News &amp; views' property='og:title'>"
                         "<meta property='og:description' content='An excerpt'>"
                         "<meta content='A description' name='description'></head>"
                         "<body><header>Banner</header><nav>Menu</nav><aside>Sidebar</aside>"
                         "<div id='app'>Please wait</div><footer>Footer</footer></body></html>"),
            "/preview-no-body": ("<html><head><title>Page</title>"
                                 "<meta property='og:description' content='One &amp; only'>"
                                 "<meta name='description' content='One &#38; only'>"
                                 "</head><body></body></html>"),
            "/short-article": ("<html><head><title>Local news</title><meta property='og:title' content='Preview'></head>"
                               "<body><article><p>The council opened the new bridge today after several years of repairs. "
                               "Pedestrians can now cross it safely.</p></article></body></html>"),
        }
        if path in pages:
            return httpx.Response(200, html=pages[path])
        if path == "/plain":
            return httpx.Response(200, text="Just a little text.")
        return httpx.Response(200, html="<html><head><title>Big news</title></head><body><nav>menu</nav><article><p>"
                              + "The council approved the new bridge today after a long debate. " * 8 + "</p></article></body></html>")
    return httpx.Response(404, json={"message": f"no route {request.method} {host}{path}"})


@pytest.fixture(autouse=True)
def pretend_lab(tmp_path, monkeypatch):
    SEEN.clear()
    PAGES.clear()
    monkeypatch.setattr(core, "WORK", tmp_path)

    async def everything_is_public(url):
        return httpx.URL(url)

    monkeypatch.setattr(core, "require_public", everything_is_public)
    core.set_client(httpx.AsyncClient(transport=httpx.MockTransport(lab)))
    yield tmp_path
    core.set_client(None)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def upstream():
    def use(handler):
        def dispatch(request):
            response = handler(request)
            if response is None:
                return lab(request)
            SEEN.append(request)
            return response

        core.set_client(httpx.AsyncClient(transport=httpx.MockTransport(dispatch)))

    return use


def test_notes():
    assert "Boiler  [id d1]" in run(tools.notes_search("boiler")) and "the boiler manual" in run(tools.notes_search("boiler"))
    assert "Pressure 1.5 bar." in run(tools.notes_read("d1"))
    assert run(tools.notes_write(title="Pump", text="x", collection="house")).splitlines() == [
        "Created 'Pump' [id d2] in 'House'", "[verified at revision 1; saved length 1 characters]",
    ]
    assert (SEEN[-1].url.path, json.loads(SEEN[-1].content)) == ("/api/documents.info", {"id": "d2"})
    assert run(tools.notes_write(id="d1", text="more", append=True)).splitlines() == [
        "Updated 'Boiler' [id d1]", "[verified at revision 4; saved length 21 characters]",
    ]
    assert [(r.url.path, json.loads(r.content)) for r in SEEN[-3:]] == [
        ("/api/documents.info", {"id": "d1"}),
        ("/api/documents.update", {"id": "d1", "text": "more", "append": True, "lastRevision": 3}),
        ("/api/documents.info", {"id": "d1"}),
    ]
    with pytest.raises(core.ToolError, match="Collections: 'House'"):
        run(tools.notes_write(title="Pump"))


@pytest.mark.parametrize("base", ["", "https://notes.example/", "https://notes.example/wiki/"])
def test_notes_search_links(base, monkeypatch):
    if base:
        monkeypatch.setenv("NOTES_PUBLIC_URL", base)
    else:
        monkeypatch.delenv("NOTES_PUBLIC_URL", raising=False)
    assert run(tools.notes_search("link cases")).splitlines()[::2] == [
        f"Boiler  [id d1]  updated 2026-11-01  {base.rstrip('/')}/doc/boiler-Ab12Cd34",
        "Unlinked  [id d2]  updated 2026-11-01",
        "Absolute  [id d3]  updated 2026-11-01  https://wiki.example/doc/absolute",
        "Not a URL  [id d4]  updated 2026-11-01",
        "Network path  [id d5]  updated 2026-11-01  //wiki.example/x",
    ]
    assert [request.url.path for request in SEEN] == ["/api/documents.search"]


@pytest.mark.parametrize(("doc_id", "base", "start", "expected"), [
    ("d1", "https://notes.example", 10, "Link: https://notes.example/doc/boiler-Ab12Cd34\nPressure 1.5 bar."),
    ("d1", "", 0, "Link: /doc/boiler-Ab12Cd34\n# Boiler\n\nPressure 1.5 bar."),
    ("d2", "https://notes.example", 0, "# Unlinked\n\nPressure 1.5 bar."),
    ("d3", "https://notes.example", 0, "Link: https://wiki.example/doc/absolute\n# Absolute\n\nPressure 1.5 bar."),
    ("d4", "https://notes.example", 0, "# Not a URL\n\nPressure 1.5 bar."),
    ("d5", "https://notes.example", 0, "Link: //wiki.example/x\n# Network path\n\nPressure 1.5 bar."),
])
def test_notes_read_links_outside_text_window(doc_id, base, start, expected, monkeypatch):
    if base:
        monkeypatch.setenv("NOTES_PUBLIC_URL", base)
    else:
        monkeypatch.delenv("NOTES_PUBLIC_URL", raising=False)
    assert run(tools.notes_read(doc_id, start=start)) == expected
    assert [request.url.path for request in SEEN] == ["/api/documents.info"]


@pytest.mark.parametrize("action", ["create", "replace", "append"])
def test_notes_write_text_file(pretend_lab, upstream, action):
    text = "  Café\r\n茶\n"
    (pretend_lab / "draft.md").write_bytes(b"\xef\xbb\xbf" + text.encode())
    if action == "create":
        assert run(tools.notes_write(title="Pump", collection="House", text_file="draft.md")) == (
            f"Created 'Pump' [id d2] in 'House'\n[verified at revision 1; saved length {len(text)} characters]"
        )
        expected = [
            ("/api/collections.list", {"limit": 100}),
            ("/api/documents.create", {"title": "Pump", "collectionId": "c1", "publish": True, "text": text}),
            ("/api/documents.info", {"id": "d2"}),
        ]
    else:
        page = {"id": "d1", "title": "Boiler", "text": "Before.", "revision": 3}

        def reply(request):
            assert request.method == "POST"
            if request.url.path == "/api/documents.info":
                return httpx.Response(200, json={"data": page})
            assert request.url.path == "/api/documents.update"
            sent = json.loads(request.content)
            page.update(text=page["text"] + sent["text"] if sent["append"] else sent["text"], revision=page["revision"] + 1)
            return httpx.Response(200, json={"data": page})

        upstream(reply)
        append = action == "append"
        saved = "Before." + text if append else text
        assert run(tools.notes_write(id="d1", append=append, text_file="draft.md")) == (
            f"Updated 'Boiler' [id d1]\n[verified at revision 4; saved length {len(saved)} characters]"
        )
        update = {"id": "d1", "text": text, "append": append, **({"lastRevision": 3} if append else {})}
        expected = [("/api/documents.update", update), ("/api/documents.info", {"id": "d1"})]
        if append:
            expected.insert(0, ("/api/documents.info", {"id": "d1"}))
    assert [(r.url.path, json.loads(r.content)) for r in SEEN] == expected


@pytest.mark.parametrize(("raw", "text", "message"), [
    (b"replacement", "inline", "give text or text_file, not both"),
    (None, "", "no file named 'draft.md'"),
    (b"x" * (core.MAX_TEXT_BYTES + 1), "", "larger than 5 MiB"),
    (b"x" * 4096 + b"\x00", "", "NUL byte"),
    (b"\xff", "", "valid UTF-8"),
    (b"", "", "empty or only whitespace"),
    (b"  \r\n\t", "", "empty or only whitespace"),
])
def test_notes_write_rejects_invalid_text_file(pretend_lab, raw, text, message):
    if raw is not None:
        (pretend_lab / "draft.md").write_bytes(raw)
    with pytest.raises(core.ToolError, match=message):
        run(tools.notes_write(id="d1", text=text, text_file="draft.md"))
    assert SEEN == []


@pytest.mark.parametrize("from_file", [False, True])
def test_notes_write_refuses_explicit_empty_find(pretend_lab, from_file):
    args = {"text": "short"}
    if from_file:
        (pretend_lab / "draft.md").write_text("short")
        args = {"text_file": "draft.md"}
    with pytest.raises(core.ToolError) as error:
        run(tools.notes_write(id="d1", find="", **args))
    assert str(error.value) == "find is empty; nothing changed. Leave find out to replace the whole page."
    assert SEEN == []


def test_notes_write_find_through_mcp(upstream):
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import CallToolResult, TextContent

    from lab_mcp.app import _logged

    page = {"id": "d1", "title": "Boiler", "text": "Before.", "revision": 3}

    def reply(request):
        assert request.method == "POST"
        if request.url.path == "/api/documents.info":
            assert json.loads(request.content) == {"id": "d1"}
            return httpx.Response(200, json={"data": page})
        assert request.url.path == "/api/documents.update"
        assert json.loads(request.content) == {"id": "d1", "text": "short", "append": False}
        page.update(text="short", revision=page["revision"] + 1)
        return httpx.Response(200, json={"data": page})

    upstream(reply)
    server = MCPServer("lab")
    server.tool(structured_output=False)(_logged(tools.notes_write))

    async def check():
        published, = await server.list_tools()
        assert published.name == "notes_write"
        assert "rebuild the whole page" in (published.description or "")
        schema = published.input_schema
        assert "find" not in schema.get("required", [])
        find = schema["properties"]["find"]
        assert find["default"] is None
        assert {variant["type"] for variant in find["anyOf"]} == {"string", "null"}

        args = {"id": "d1", "text": "short"}
        for revision, optional in ((4, {}), (5, {"find": None})):
            result = await server.call_tool("notes_write", {**args, **optional})
            assert isinstance(result, CallToolResult)
            assert not result.is_error
            item, = result.content
            assert isinstance(item, TextContent) and item.text == (
                f"Updated 'Boiler' [id d1]\n[verified at revision {revision}; saved length 5 characters]"
            )
        assert [r.url.path for r in SEEN] == ["/api/documents.update", "/api/documents.info"] * 2

        with pytest.raises(ToolError, match="find is empty; nothing changed"):
            await server.call_tool("notes_write", {**args, "find": ""})
        assert len(SEEN) == 4

    run(check())


def _passage_routes(upstream, snapshot, *, status=200, answer=None):
    saved = {}  # the page as a successful update left it, read back by id

    def reply(request):
        assert request.method == "POST"
        if request.url.path == "/api/documents.info":
            assert json.loads(request.content) == {"id": "d1"}
            if saved:
                return httpx.Response(200, json={"data": saved})
            if isinstance(snapshot, bytes):
                return httpx.Response(200, content=snapshot, headers={"content-type": "application/json"})
            return httpx.Response(200, json=snapshot)
        assert request.url.path == "/api/documents.update"
        if status != 200 or answer is not None:
            return httpx.Response(status, json={"data": {"id": "d1", "title": "Boiler"}} if answer is None else answer)
        sent = json.loads(request.content)
        saved.update(id="d1", title="Boiler", text=sent["text"], revision=sent["lastRevision"] + 1)
        return httpx.Response(200, json={"data": saved})

    upstream(reply)


@pytest.mark.parametrize(("prefix", "tail", "from_file"), [
    ("# Café\n\n", "\n\n" + "芬 café\n" * 3000, True),
    ("", "\n\nThe end.\n", False),
    ("A heading\n\n", "", False),
])
def test_notes_write_passage_preserves_other_markdown(pretend_lab, upstream, prefix, tail, from_file):
    before = prefix + "Old café" + tail
    replacement = "New crème"
    after = prefix + replacement + tail
    _passage_routes(upstream, {"data": {"text": before, "revision": 17}})
    kwargs = {"text": replacement}
    if from_file:
        (pretend_lab / "draft.md").write_bytes(replacement.encode())
        kwargs = {"text_file": "draft.md"}
    assert run(tools.notes_write(id="d1", find="Old café", **kwargs)) == (
        f"Updated 'Boiler' [id d1]: passage edit ({len(before)} -> {len(after)} characters requested)\n"
        f"[verified at revision 18; saved length {len(after)} characters]"
    )
    assert [(r.url.path, json.loads(r.content)) for r in SEEN] == [
        ("/api/documents.info", {"id": "d1"}),
        ("/api/documents.update", {"id": "d1", "text": after, "lastRevision": 17, "editMode": "replace"}),
        ("/api/documents.info", {"id": "d1"}),
    ]


@pytest.mark.parametrize(("before", "find", "message"), [
    ("THE marker", "the marker", "passage was not found; nothing changed.*stored Markdown.*read the page again"),
    ("marker then marker", "marker", "passage occurs 2 times; nothing changed.*surrounding text"),
    ("aaaa", "aa", "passage occurs 3 times; nothing changed.*surrounding text"),
])
def test_notes_write_passage_refuses_nonunique_find(upstream, before, find, message):
    _passage_routes(upstream, {"data": {"text": before, "revision": 0}})
    with pytest.raises(core.ToolError, match=message) as error:
        run(tools.notes_write(id="d1", find=find, text="replacement"))
    assert repr(find) not in str(error.value) and before not in str(error.value)
    assert [r.url.path for r in SEEN] == ["/api/documents.info"]


@pytest.mark.parametrize("snapshot", [
    {"data": {"text": "page content"}},
    {"data": {"text": "page content", "revision": "7"}},
    {"data": {"text": "page content", "revision": True}},
    {"data": {"text": "page content", "revision": -1}},
    {"data": {"revision": 7}},
    {"data": {"text": [], "revision": 7}},
    {"data": []},
    b"{malformed page content",
    b'{"data":{"text":"page content\xff","revision":7}}',
])
def test_notes_write_passage_refuses_invalid_snapshot(upstream, snapshot):
    _passage_routes(upstream, snapshot)
    with pytest.raises(core.ToolError, match="could not read.*nothing was written") as error:
        run(tools.notes_write(id="d1", find="page content", text="replacement"))
    assert "page content" not in str(error.value)
    assert [r.url.path for r in SEEN] == ["/api/documents.info"]


def test_notes_write_passage_rejects_oversized_snapshot(upstream, monkeypatch):
    monkeypatch.setattr(core, "MAX_TEXT_BYTES", 128)
    _passage_routes(upstream, {"data": {"text": "page content " * 128, "revision": 7}})
    with pytest.raises(core.ToolError, match="could not read.*nothing was written"):
        run(tools.notes_write(id="d1", find="page content", text="replacement"))
    assert [r.url.path for r in SEEN] == ["/api/documents.info"]


@pytest.mark.parametrize(("status", "answer", "message"), [
    (409, {"error": "document_conflict", "message": "page content"}, "changed by someone.*nothing was written.*read the page again"),
    (409, {"error": "another_conflict", "message": "page content"}, "HTTP 409.*nothing was written"),
    (422, {"message": "page content"}, "HTTP 422.*nothing was written"),
])
def test_notes_write_passage_does_not_retry_refusal(upstream, status, answer, message):
    _passage_routes(upstream, {"data": {"text": "page content", "revision": 7}}, status=status, answer=answer)
    with pytest.raises(core.ToolError, match=message) as error:
        run(tools.notes_write(id="d1", find="page content", text="replacement"))
    assert "page content" not in str(error.value)
    assert [r.url.path for r in SEEN] == ["/api/documents.info", "/api/documents.update"]
    assert json.loads(SEEN[-1].content)["lastRevision"] == 7


@pytest.mark.parametrize(("status", "message"), [
    (400, "Outline refused the passage edit (HTTP 400); nothing was written. "
          f"The edited page would be {len('Old passage (checked twice).')} characters long; Outline limits the length of a page."),
    (429, "Outline refused the passage edit (HTTP 429); nothing was written"),
    *[(status, f"Outline answered HTTP {status} and did not confirm the passage edit; the write may have "
               "taken effect; check the document or collection and do not repeat the write automatically")
      for status in (500, 502, 504)],
])
def test_notes_write_passage_reports_update_status(upstream, status, message):
    _passage_routes(upstream, {"data": {"text": "Old passage.", "revision": 7}}, status=status,
                    answer={"message": "private page content"})
    with pytest.raises(core.ToolError) as error:
        run(tools.notes_write(id="d1", find="Old passage", text="Old passage (checked twice)"))
    assert str(error.value) == message
    assert [r.url.path for r in SEEN] == ["/api/documents.info", "/api/documents.update"]
    assert json.loads(SEEN[-1].content)["text"] == "Old passage (checked twice)."


def test_notes_write_passage_does_not_retry_update_timeout(upstream):
    def reply(request):
        assert request.method == "POST"
        if request.url.path == "/api/documents.info":
            return httpx.Response(200, json={"data": {"text": "Old passage.", "revision": 7}})
        assert request.url.path == "/api/documents.update"
        SEEN.append(request)
        raise httpx.ReadTimeout("private page content", request=request)

    upstream(reply)
    with pytest.raises(core.ToolError) as error:
        run(tools.notes_write(id="d1", find="Old passage", text="Old passage (checked)"))
    assert str(error.value) == ("Outline did not confirm the passage edit; the write may have taken effect; "
                                "check the document or collection and do not repeat the write automatically")
    assert [r.url.path for r in SEEN] == ["/api/documents.info", "/api/documents.update"]


@pytest.mark.parametrize("status", [404, 403])
def test_notes_write_passage_reports_read_status(upstream, status):
    def reply(request):
        assert request.method == "POST" and request.url.path == "/api/documents.info"
        return httpx.Response(status, json={"message": "private page content"})

    upstream(reply)
    with pytest.raises(core.ToolError) as error:
        run(tools.notes_write(id="d1", find="Old passage", text="New passage"))
    assert str(error.value) == f"could not read the page from Outline (HTTP {status}); nothing was written"
    assert [r.url.path for r in SEEN] == ["/api/documents.info"]


@pytest.mark.parametrize(("kwargs", "message"), [
    ({"text": "replacement"}, "find needs a document id"),
    ({"id": "d1", "text": "replacement", "append": True}, "find cannot be combined with append, title or collection"),
    ({"id": "d1", "text": "replacement", "title": "Boiler"}, "find cannot be combined with append, title or collection"),
    ({"id": "d1", "text": "replacement", "collection": "House"}, "find cannot be combined with append, title or collection"),
    ({"id": "d1", "text": ""}, "delete a passage.*neighbouring line.*find.*repeat it in text"),
    ({"id": "d1", "text": "  "}, "delete a passage.*neighbouring line.*find.*repeat it in text"),
])
def test_notes_write_passage_refuses_invalid_arguments(kwargs, message):
    with pytest.raises(core.ToolError, match=message):
        run(tools.notes_write(find="marker", **kwargs))
    assert not SEEN


def test_notes_write_passage_logs_only_find_length(capsys):
    from lab_mcp.app import _logged

    with pytest.raises(core.ToolError):
        run(_logged(tools.notes_write)(find="private passage", text="new text"))
    output = capsys.readouterr().out
    assert "private passage" not in output and "new text" not in output
    assert json.loads(output)["args"] == {"find": "<15 chars>", "text": "<8 chars>"}
    assert not SEEN


def test_tasks():
    assert run(tools.tasks_list()) == "#7 [open] Buy salt (Inbox, project 1)"
    assert "Created #8 [open] Fix tap due 2026-12-01 12:00 (project 2) in 'House'" == run(tools.task_save(title="Fix tap", project="house", due="2026-12-01"))
    assert run(tools.task_save(id=7, done=True)).startswith("Updated #7 [done]")
    assert run(tools.task_done([7, 99])).splitlines()[0].startswith("#7 [done] Buy salt")
    assert "#99 FAILED" in run(tools.task_done("7, 99"))
    assert run(tools.task_delete([7, 99])).splitlines() == ["#7 deleted", '#99 FAILED: HTTP 404 {"message":"The task does not exist."}']
    with pytest.raises(core.ToolError):
        run(tools.task_done([]))


@pytest.mark.parametrize(("include_done", "project", "expected"), [
    (False, "", {"filter": "done = false"}),
    (True, "", {}),
    (False, "House", {"filter": "done = false && project = 2"}),
    (True, "hOuSe", {"filter": "project = 2"}),
    (True, "2", {"filter": "project = 2"}),
])
def test_tasks_list_project_filter(upstream, include_done, project, expected):
    def reply(request):
        if request.url.path == "/api/v1/projects":
            page = int(request.url.params["page"])
            return httpx.Response(200, json=[{"id": page, "title": ["Inbox", "House"][page - 1]}],
                                  headers={"x-pagination-total-pages": "2"})
        assert request.method == "GET" and request.url.path == "/api/v1/tasks"
        assert dict(request.url.params) == {
            "sort_by": "due_date", "order_by": "asc", "per_page": "50", "page": "1", "s": "tap", **expected,
        }
        return httpx.Response(200, json=[{"id": 8, "title": "Fix tap", "project_id": 2}],
                              headers={"x-pagination-total-pages": "1"})

    upstream(reply)
    assert run(tools.tasks_list(search="tap", include_done=include_done, project=project)) == (
        "#8 [open] Fix tap (House, project 2)"
    )
    paths = [r.url.path for r in SEEN]
    projects, tasks = ["/api/v1/projects"] * 2, ["/api/v1/tasks"]
    assert paths == (projects + tasks if project else tasks + projects)


@pytest.mark.parametrize(("wanted", "message"), [
    ("Shed", "no project 'Shed'. Projects: 'House', 'HOUSE'"),
    ("house", "project 'house' is ambiguous. Matches: 'House' (id 2), 'HOUSE' (id 3)"),
])
def test_tasks_list_rejects_unknown_or_ambiguous_project(upstream, wanted, message):
    def reply(request):
        assert request.method == "GET" and request.url.path == "/api/v1/projects"
        return httpx.Response(200, json=[{"id": 2, "title": "House"}, {"id": 3, "title": "HOUSE"}],
                              headers={"x-pagination-total-pages": "1"})

    upstream(reply)
    with pytest.raises(core.ToolError) as error:
        run(tools.tasks_list(project=wanted))
    assert str(error.value) == message
    assert [r.url.path for r in SEEN] == ["/api/v1/projects"]


@pytest.mark.parametrize("status", [200, 403])
def test_tasks_list_numbers_survive_missing_project_names(upstream, status):
    def reply(request):
        if request.url.path == "/api/v1/projects":
            return httpx.Response(status, json=[{"id": 2, "title": "House"}],
                                  headers={"x-pagination-total-pages": "1"})
        return httpx.Response(200, json=[{"id": 7, "title": "Buy salt", "project_id": 1}],
                              headers={"x-pagination-total-pages": "1"})

    upstream(reply)
    assert run(tools.tasks_list()) == "#7 [open] Buy salt (project 1)"
    assert [r.url.path for r in SEEN] == ["/api/v1/tasks", "/api/v1/projects"]


def test_tasks_list_empty_does_not_request_projects(upstream):
    def reply(request):
        assert request.url.path == "/api/v1/tasks"
        return httpx.Response(200, json=[])

    upstream(reply)
    assert run(tools.tasks_list()) == "No tasks."
    assert len(SEEN) == 1


@pytest.mark.parametrize("batch", [
    {}, {"id": 7}, ["not a task"], [{"title": "Missing id"}], [{"id": None}], [{"id": True}], [{"id": "7"}], None,
])
def test_tasks_list_refuses_invalid_task_rows(upstream, batch):
    def reply(request):
        assert (request.method, request.url.path) == ("GET", "/api/v1/tasks")
        if batch is None:
            return httpx.Response(200, content=b"null", headers={"content-type": "application/json"})
        return httpx.Response(200, json=batch)

    upstream(reply)
    with pytest.raises(core.ToolError) as error:
        run(tools.tasks_list())
    assert str(error.value) == "Vikunja did not return a list of tasks with ids"
    assert [r.url.path for r in SEEN] == ["/api/v1/tasks"]


@pytest.mark.parametrize(("limit", "shown"), [(60, 53), (50, 50), (53, 53)])
def test_tasks_list_follows_total_pages(upstream, limit, shown):
    def reply(request):
        if request.url.path == "/api/v1/projects":
            return httpx.Response(200, json=[])
        assert request.url.path == "/api/v1/tasks"
        page = int(request.url.params["page"])
        ids = {1: range(1, 51), 2: range(51, 54)}[page]
        return httpx.Response(200, json=[{"id": n, "title": "Task", "project_id": 2} for n in ids],
                              headers={"x-pagination-total-pages": "2"})

    upstream(reply)
    expected = [f"#{n} [open] Task (project 2)" for n in range(1, shown + 1)]
    if shown < 53:
        expected.append("[more tasks exist than the 50 shown: raise limit (at most 200), or narrow with search or project]")
    assert run(tools.tasks_list(limit=limit)).splitlines() == expected
    assert [r.url.params["page"] for r in SEEN if r.url.path == "/api/v1/tasks"] == ["1", "2"]


@pytest.mark.parametrize("header", [{}, {"x-pagination-total-pages": "invalid"}])
def test_tasks_list_reads_past_short_pages_and_deduplicates(upstream, header):
    def reply(request):
        if request.url.path == "/api/v1/projects":
            return httpx.Response(200, json=[])
        assert request.url.path == "/api/v1/tasks"
        ids = {1: [7], 2: [7, 8], 3: [7], 4: []}[int(request.url.params["page"])]
        return httpx.Response(200, json=[{"id": n, "title": "Task", "project_id": 2} for n in ids], headers=header)

    upstream(reply)
    assert run(tools.tasks_list(limit=2)).splitlines() == ["#7 [open] Task (project 2)", "#8 [open] Task (project 2)"]
    assert [r.url.params["page"] for r in SEEN if r.url.path == "/api/v1/tasks"] == ["1", "2", "3", "4"]


def test_tasks_list_falls_back_once_and_bounds_requests(upstream):
    def reply(request):
        if request.url.path == "/api/v1/tasks":
            return httpx.Response(404)
        page = int(request.url.params["page"])
        if request.url.path == "/api/v1/projects":
            return httpx.Response(200, json=[{"id": page, "title": "House"}])
        assert request.url.path == "/api/v1/tasks/all"
        return httpx.Response(200, json=[{"id": page, "title": "Task", "project_id": 10}])

    upstream(reply)
    assert run(tools.tasks_list()).splitlines() == [
        *[f"#{n} [open] Task (House, project 10)" for n in range(1, 8)],
        "[stopped after 8 task requests: narrow with search or project to check for more tasks]",
    ]
    assert [r.url.path for r in SEEN] == ["/api/v1/tasks"] + ["/api/v1/tasks/all"] * 7 + ["/api/v1/projects"] * 10


def test_link_save_original_request_unchanged():
    assert run(tools.link_save("https://example.org/b", "later")) == "Saved [id b2]"
    assert [(r.method, r.url.path, json.loads(r.content)) for r in SEEN] == [
        ("POST", "/api/v1/bookmarks", {"type": "link", "url": "https://example.org/b", "note": "later"}),
    ]


def test_link_save_title(upstream):
    def reply(request):
        assert (request.method, request.url.path) == ("POST", "/api/v1/bookmarks")
        assert json.loads(request.content) == {"type": "link", "url": "https://example.test/b", "title": "Bread"}
        return httpx.Response(201, json={"id": "b2"})

    upstream(reply)
    assert run(tools.link_save("https://example.test/b", title="Bread")) == "Saved [id b2]"
    assert len(SEEN) == 1


@pytest.mark.parametrize(("flag", "title", "note", "suffix"), [
    ({"alreadyExists": True}, "", "", ""),
    ({"alreadyExists": True}, "Bread", "", ", and replaced its title"),
    ({"alreadyExists": True}, "", "later", ", and replaced its note"),
    ({"alreadyExists": True}, "Bread", "later", ", and replaced its title and note"),
    ({}, "Bread", "later", None),
    ({"alreadyExists": False}, "Bread", "later", None),
    ({"alreadyExists": "true"}, "Bread", "later", None),
    ({"alreadyExists": 1}, "Bread", "later", None),
])
def test_link_save_reports_existing_bookmark(upstream, flag, title, note, suffix):
    def reply(request):
        assert (request.method, request.url.path) == ("POST", "/api/v1/bookmarks")
        expected = {"type": "link", "url": "https://example.test/b"}
        if title:
            expected["title"] = title
        if note:
            expected["note"] = note
        assert json.loads(request.content) == expected
        return httpx.Response(200 if suffix is not None else 201, json={"id": "b2", **flag})

    upstream(reply)
    expected = "Saved [id b2]"
    if suffix is not None:
        expected += (". Karakeep already had this link: it moved it to the top of the list "
                     f"and took it out of the archive if it was there{suffix}.")
    assert run(tools.link_save("https://example.test/b", note=note, title=title)) == expected
    assert len(SEEN) == 1


def _link_save_routes(upstream, *, bookmark=None, put_status=204, post_status=201, list_name="Recipes"):
    def reply(request):
        if (request.method, request.url.path) == ("GET", "/api/v1/lists"):
            return httpx.Response(200, json={"lists": [
                {"id": "l1", "name": list_name, "type": "manual", "parentId": None},
                {"id": "l2", "name": "Quick", "type": "manual", "parentId": "l1"},
                {"id": "l3", "name": "Quick", "type": "manual", "parentId": None},
                {"id": "l4", "name": "Unread", "type": "smart", "parentId": None},
            ]})
        if (request.method, request.url.path) == ("POST", "/api/v1/bookmarks"):
            assert json.loads(request.content) == {"type": "link", "url": "https://example.test/b", "note": "later", "title": "Bread"}
            return httpx.Response(post_status, json={"id": "b2"} if bookmark is None else bookmark)
        assert (request.method, request.url.path) == ("PUT", "/api/v1/lists/l1/bookmarks/b2")
        assert not request.content
        return httpx.Response(204) if put_status == 204 else httpx.Response(put_status, text="List unavailable")

    upstream(reply)


@pytest.mark.parametrize("wanted", ["l1", "rEcIpEs"])
def test_link_save_in_list(upstream, wanted):
    _link_save_routes(upstream)
    assert run(tools.link_save("https://example.test/b", "later", title="Bread", list=wanted)) == "Saved [id b2] in list 'Recipes'"
    assert [(r.method, r.url.path) for r in SEEN] == [
        ("GET", "/api/v1/lists"), ("POST", "/api/v1/bookmarks"), ("PUT", "/api/v1/lists/l1/bookmarks/b2"),
    ]


def test_link_save_strips_surrounding_whitespace_from_list_name(upstream):
    _link_save_routes(upstream, list_name="To watch")
    assert run(tools.link_save("https://example.test/b", "later", title="Bread", list="  To watch  ")) == (
        "Saved [id b2] in list 'To watch'"
    )
    assert [(r.method, r.url.path) for r in SEEN] == [
        ("GET", "/api/v1/lists"), ("POST", "/api/v1/bookmarks"), ("PUT", "/api/v1/lists/l1/bookmarks/b2"),
    ]


@pytest.mark.parametrize(("wanted", "message"), [
    ("Missing", "no list 'Missing'. Lists: 'Recipes', 'Quick', 'Quick', 'Unread'"),
    ("Quick", "list 'Quick' is ambiguous. Matches: 'Quick' (id l2), 'Quick' (id l3)"),
    ("Unread", "list 'Unread' is a smart list and cannot hold bookmarks"),
])
def test_link_save_refuses_invalid_list_before_post(upstream, wanted, message):
    _link_save_routes(upstream)
    with pytest.raises(core.ToolError) as error:
        run(tools.link_save("https://example.test/b", "later", title="Bread", list=wanted))
    assert str(error.value) == message
    assert [(r.method, r.url.path) for r in SEEN] == [("GET", "/api/v1/lists")]


@pytest.mark.parametrize("bookmark", [{}, {"id": ""}, {"id": None}])
def test_link_save_does_not_file_bookmark_without_id(upstream, bookmark):
    _link_save_routes(upstream, bookmark=bookmark)
    with pytest.raises(core.ToolError, match="did not return a bookmark id"):
        run(tools.link_save("https://example.test/b", "later", title="Bread", list="Recipes"))
    assert [(r.method, r.url.path) for r in SEEN] == [("GET", "/api/v1/lists"), ("POST", "/api/v1/bookmarks")]


def test_link_save_reports_failed_list_step(upstream):
    _link_save_routes(upstream, put_status=500)
    assert run(tools.link_save("https://example.test/b", "later", title="Bread", list="Recipes")) == (
        "Saved [id b2], but adding it to list 'Recipes' failed (HTTP 500 List unavailable). "
        'The link is saved: repeat only the list step with api_call("links", "PUT", "/lists/l1/bookmarks/b2").'
    )
    assert [r.method for r in SEEN] == ["GET", "POST", "PUT"]


@pytest.mark.parametrize(("put_status", "result"), [
    (204, "Saved [id b2] in list 'Recipes'."),
    (500, "Saved [id b2], but adding it to list 'Recipes' failed (HTTP 500 List unavailable). "
          'The link is saved: repeat only the list step with api_call("links", "PUT", "/lists/l1/bookmarks/b2").'),
])
def test_link_save_reports_existing_bookmark_with_list(upstream, put_status, result):
    _link_save_routes(upstream, bookmark={"id": "b2", "alreadyExists": True}, post_status=200, put_status=put_status)
    assert run(tools.link_save("https://example.test/b", "later", title="Bread", list="Recipes")) == (
        result + " Karakeep already had this link: it moved it to the top of the list and took it out of the archive "
        "if it was there, and replaced its title and note."
    )
    assert [r.method for r in SEEN] == ["GET", "POST", "PUT"]


def test_links_photos_documents(pretend_lab):
    assert "A guide  [id b1]" in run(tools.links_search("guide")) and "tags: diy" in run(tools.links_search("guide"))
    assert run(tools.link_save("https://example.org/b", "later")) == "Saved [id b2]"
    assert "Novi Sad, Serbia" in run(tools.photos_search("beach"))
    assert "photo-11111111.jpg" in run(tools.photo_get(PHOTO))
    assert (pretend_lab / "photo-11111111.jpg").read_bytes() == b"\xff\xd8jpeg"
    assert "warranty until 2028" in run(tools.documents_search("warranty"))
    assert "Valid until 2028." in run(tools.document_read(5))
    assert "washer warranty.pdf" in run(tools.document_download(5))
    run(tools.file_write("note.txt", "hello"))
    assert "Handed note.txt" in run(tools.document_upload("note.txt", "A note"))


def test_photo_people_and_export(pretend_lab):
    from PIL import Image

    people = run(tools.photos_people()).splitlines()
    assert people == [f"Boris  [id {BORIS}]  40 photos", f"Anna  [id {ANNA}]  12 photos"]
    assert "(no name)" in run(tools.photos_people(include_unnamed=True))
    listed = run(tools.photos_by_person("anna"))
    assert f"[id {PHOTO2}]" in listed and "face 150,20,170,40 of 200x100" in listed and "page=2" in listed
    with pytest.raises(tools.ToolError, match="People: Anna, Boris"):
        run(tools.photos_by_person("Zed"))

    # A face crop: Anna's box, scaled from the 200x100 the faces were found
    # on to the 400x200 picture, squared with the margin. The photo with no
    # face is reported and left out.
    answer = run(tools.photos_export(f"{PHOTO2}, {PHOTO}", crop="face", person="Anna", margin=0.5))
    assert "Anna-faces.zip" in answer and "1 faces of Anna" in answer and f"{PHOTO} FAILED" in answer
    with zipfile.ZipFile(pretend_lab / "Anna-faces.zip") as archive:
        assert archive.namelist() == [f"{PHOTO2}.jpg"]
        assert Image.open(io.BytesIO(archive.read(f"{PHOTO2}.jpg"))).size == (80, 80)

    answer = run(tools.photos_export([PHOTO, PHOTO2], save_as="set"))
    assert "set.zip" in answer and "2 photos" in answer
    with zipfile.ZipFile(pretend_lab / "set.zip") as archive:
        assert sorted(archive.namelist()) == [f"{PHOTO}.jpg", f"{PHOTO2}.jpg"]
    run(tools.photos_export(PHOTO2, size="original", save_as="raw.zip"))
    with zipfile.ZipFile(pretend_lab / "raw.zip") as archive:
        assert archive.namelist() == [f"{PHOTO2}.heic"]
    assert sorted(p.name for p in pretend_lab.iterdir()) == ["Anna-faces.zip", "raw.zip", "set.zip"]
    with pytest.raises(tools.ToolError, match="not \"original\""):
        run(tools.photos_export(PHOTO2, size="original", crop="face"))


def test_recipes_home_money():
    assert "[slug borscht]" in run(tools.recipes_search("soup"))
    assert "- 3 beets" in run(tools.recipe_read("borscht")) and "1. Boil." in run(tools.recipe_read("borscht"))
    assert run(tools.home_states("temperature")) == "sensor.t = 21.5 °C  (Hall temperature)"
    assert "light.kitchen = on" in run(tools.home_call("light", "turn_on", {"entity_id": "light.kitchen"}))
    assert "Main  [id 1]  100.50 EUR" in run(tools.money_accounts())
    assert "2026-11-02  withdrawal  12.5 EUR  Main -> Shop  Bread  [Groceries]  (id 9)" == run(tools.money_transactions(start="2026-11-01"))


def test_warehouse():
    assert run(tools.warehouse_tables("task")) == "ods.vikunja_tasks (42 rows): Tasks"
    assert "id  UInt64  the task" == run(tools.warehouse_columns("ods.vikunja_tasks"))
    assert run(tools.warehouse_query("SELECT 1;", max_rows=2)).splitlines() == ["n", "1", "2", "[1 more rows not shown; add LIMIT/OFFSET or aggregate]"]
    with pytest.raises(core.ToolError, match="readonly"):
        run(tools.warehouse_query("boom"))
    with pytest.raises(core.ToolError):
        run(tools.warehouse_columns("ods.x'; DROP"))


def test_warehouse_scalar_and_json_cells():
    header, row = run(tools.warehouse_query("SELECT test_values")).splitlines()
    assert header.split("\t") == ["u8", "i64", "f64", "f32", "off", "on", "missing", "obj", "arr"]
    assert row.split("\t") == ["0", "0", "0.0", "-0.0", "false", "true", "", '{"ok": false}', "[true, false]"]


def test_warehouse_cell_length_notice():
    assert run(tools.warehouse_query("SELECT cell_lengths")).splitlines() == [
        "s", "a" * 299, "b" * 300, "c" * 299 + "…", "d" * 299 + "…", "e" * 299 + "…",
        "[2 cells cut at 300 characters, marked …; select a substring or a narrower column to read one whole]",
    ]
    assert run(tools.warehouse_query("SELECT real_ellipsis")) == "s\n" + "a" * 299 + "…"


def test_warehouse_output_cut_at_row_boundary():
    assert run(tools.warehouse_query("SELECT wide_rows")).splitlines() == [
        "s", *(f"{i:03d} " + "x" * 296 for i in range(99)),
        "[output cut after 99 of 100 rows at 30000 characters; add LIMIT/OFFSET, fewer columns or aggregate]",
    ]


@pytest.mark.parametrize("max_rows", [60, 100])
def test_warehouse_budget_cut_with_one_cut_cell(max_rows):
    rows = [["a" * 301, "b" * 300]] + [["c" * 300, "d" * 300]] * 99
    result = {"meta": [{"name": "a"}, {"name": "b"}], "data": rows}
    core.set_client(httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=result))))
    assert run(tools.warehouse_query("SELECT test_rows", max_rows=max_rows)).splitlines() == [
        "a\tb", "a" * 299 + "…\t" + "b" * 300, *["c" * 300 + "\t" + "d" * 300] * 48,
        "[1 cell cut at 300 characters, marked …; select a substring or a narrower column to read one whole]",
        "[output cut after 49 of 100 rows at 30000 characters; add LIMIT/OFFSET, fewer columns or aggregate]",
    ]


def test_warehouse_first_row_over_budget():
    names = [f"c{i}" for i in range(100)]
    result = {"meta": [{"name": name} for name in names], "data": [["a" * 300] * 100]}
    core.set_client(httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=result))))
    assert run(tools.warehouse_query("SELECT test_rows")).splitlines() == [
        "\t".join(names),
        "[output cut after 0 of 1 rows at 30000 characters; add LIMIT/OFFSET, fewer columns or aggregate]",
    ]


def test_warehouse_column_names_cut_at_tab_boundary():
    names = [f"{i:03d}" + "x" * 97 for i in range(400)]
    result = {"meta": [{"name": name} for name in names], "data": [["hidden"] * 400]}
    core.set_client(httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=result))))
    output = run(tools.warehouse_query("SELECT test_columns"))
    notice = "[column names cut at 30000 characters; select fewer columns]"
    omitted = "[0 of 1 rows shown because the header exceeded the response budget]"
    # The whole answer, both notices included, stays within the cap, with as many whole names as fit.
    assert output.splitlines() == ["\t".join(names[:295]), notice, omitted]
    assert len(output) <= 30000 < len("\t".join(names[:296])) + 2 + len(notice) + len(omitted)


def test_web(pretend_lab):
    assert "1. Kubernetes\n   https://kubernetes.io/" in run(tools.web_search("k8s"))
    page = run(tools.web_read("https://news.example/old"))
    assert page.startswith("# Big news") and "approved the new bridge" in page and "menu" not in page
    assert "song.mp3" in run(tools.media_download("https://video.example/watch?v=1", audio_only=True))
    assert (pretend_lab / "song.mp3").read_bytes() == b"ID3 audio"
    assert SEEN[-1].url.host == "cobalt.cobalt.svc.cluster.local"


def test_web_search_filters_before_limit():
    assert run(tools.web_search("mixed links", limit=1)) == (
        "Answer: A direct answer\n1. Usable\n   https://usable.example/a\n   First usable result\n"
        "[3 results without a usable link left out]"
    )
    assert "\n2. Another\n   http://usable.example/c\n" in run(tools.web_search("mixed links"))


def test_web_search_ignores_malformed_idn():
    assert run(tools.web_search("malformed link")) == (
        "1. Usable\n   https://usable.example/a\n   A result\n"
        "[1 results without a usable link left out]"
    )


def test_web_search_no_usable_links():
    assert run(tools.web_search("hostless links")) == "No results.\n[2 results without a usable link left out]"


LITTLE_TEXT = ("[Little or no readable text came back from this page. It may need JavaScript or a login, "
               "or it may have refused the request. What did come back follows.]")


@pytest.mark.parametrize(("path", "remaining"), [
    ("title-only", "\n# News\n\n"), ("menu-only", ""), ("blank", ""),
])
def test_web_read_flags_little_text(path, remaining):
    assert run(tools.web_read(f"https://news.example/{path}")) == LITTLE_TEXT + remaining


@pytest.mark.parametrize(("opening", "closing", "prefix"), [
    ("<head><title>Oops", "", "Oops"),
    ("<head><title>Page</title><style>", "", "# Page\n\nPage"),
    ("<body><nav><header>Menu</nav>", "", ""),
    ("<body><nav>Menu</nav>", "</body>", ""),
])
def test_web_read_fallback_keeps_text_with_skipped_blocks(opening, closing, prefix, monkeypatch):
    import trafilatura

    monkeypatch.setattr(trafilatura, "extract", lambda *args, **kwargs: None)
    article = "The reader should see this article. " * 7
    page = f"<html>{opening}<p>{article}</p>{closing}</html>"
    core.set_client(httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, html=page))))
    assert run(tools.web_read("https://news.example/article")) == prefix + article.strip()


def test_web_read_flags_indented_menu(monkeypatch):
    import trafilatura

    monkeypatch.setattr(trafilatura, "extract", lambda *args, **kwargs: None)
    links = "\n" + " " * 30
    links = links.join(f"<a href='/page-{i}'>Page {i}</a>" for i in range(12))
    page = f"<html><body><div>{links}</div></body></html>"
    core.set_client(httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, html=page))))
    text = run(tools.web_read("https://news.example/menu"))
    warning, _, body = text.partition("\n")
    assert warning == LITTLE_TEXT
    assert len(body) > 200
    assert " ".join(body.split()) == " ".join(f"Page {i}" for i in range(12))


def test_web_read_flags_fallback_and_shows_its_preview(monkeypatch):
    import trafilatura

    # Exercise the fallback regardless of how the extractor treats loading text.
    monkeypatch.setattr(trafilatura, "extract", lambda *args, **kwargs: None)
    assert run(tools.web_read("https://news.example/preview")) == (
        LITTLE_TEXT + "\n# Page\n\nPlease wait\n\n"
        "Link preview, from the page's own tags (may be cut short):\nNews & views\nAn excerpt\nA description"
    )
    assert [request.url.path for request in SEEN] == ["/preview"]


def test_web_read_preview_deduplicates_and_follows_title_with_one_blank_line():
    assert run(tools.web_read("https://news.example/preview-no-body")) == (
        LITTLE_TEXT + "\n# Page\n\n"
        "Link preview, from the page's own tags (may be cut short):\nOne & only"
    )


def test_web_read_short_article_is_not_flagged_even_when_paged():
    url = "https://news.example/short-article"
    page = run(tools.web_read(url))
    assert page.startswith("# Local news\n\nThe council opened")
    assert "Link preview" not in page
    assert run(tools.web_read(url, start=len(page) - 5)) == page[-5:]
    assert run(tools.web_read("https://news.example/plain")) == "Just a little text."


def test_api_call_and_find():
    assert "PUT /labels: Create a label | body: title, hex_color" in run(tools.api_find("tasks", "label"))
    assert run(tools.api_call("tasks", "PUT", "/labels", body={"title": "x"})) == 'HTTP 201\n{"id":3,"title":"x"}'
    assert run(tools.api_call("tasks", "PUT", "/labels", body='{"title": "x"}')) == 'HTTP 201\n{"id":3,"title":"x"}'
    assert run(tools.api_call("models", "GET", "/models")) == 'HTTP 200\n{"totalItems":0}'
    assert run(tools.api_call("metrics", "GET", "/alerts")).startswith("HTTP 200")
    assert '"scopes":["audit:read"]' in run(tools.api_call("social", "GET", "/auth/me"))
    assert "POST /posts/validate" in run(tools.api_find("social"))
    assert run(tools.api_call("tasks", "GET", "/nope")).startswith("HTTP 404")
    assert "Endpoints" in run(tools.api_find("notes"))
    for bad in [("metrics", "POST", "/admin/tsdb/snapshot"), ("tasks", "GET", "/../admin"), ("tasks", "GET", "http://evil/"), ("nothing", "GET", "/")]:
        with pytest.raises(core.ToolError):
            run(tools.api_call(*bad))


@pytest.mark.parametrize(("service", "path"), [
    ("tasks", "/..#x"), ("tasks", "/tasks/../..#/admin"), ("tasks", "/tasks/7/..#"), ("alerts", "/..#top"),
    ("tasks", "/..?a=1#b"),
])
def test_api_call_refuses_a_parent_component_before_a_fragment_without_a_request(service, path):
    # The HTTP client resolves ".." before sending, so "/..#x" would leave the service's API.
    with pytest.raises(core.ToolError, match="path must start with / and stay inside the service's API"):
        run(tools.api_call(service, "GET", path))
    assert SEEN == []


@pytest.mark.parametrize(("path", "target"), [
    ("/tasks/7", "/api/v1/tasks/7"), ("/tasks/7?q=a/../b", "/api/v1/tasks/7?q=a/../b"),
    ("/tasks/7#/../x", "/api/v1/tasks/7"), ("/tasks/7?q=1#..", "/api/v1/tasks/7?q=1"),
])
def test_api_call_checks_only_the_path_for_parent_components(path, target):
    assert run(tools.api_call("tasks", "GET", path)).startswith("HTTP 200\n")
    request, = SEEN
    assert request.url.raw_path.decode() == target  # what goes on the wire: never the fragment


@pytest.mark.parametrize(("path", "answer"), [
    ("/alerts", '[{"labels":{"alertname":"ExampleQueueSlow"}}]'),
    ("/alerts/groups", '[{"receiver":{"name":"example-team"}}]'),
    ("/silences", '[{"status":{"state":"active"}}]'),
])
def test_alertmanager_reads(path, answer):
    assert run(tools.api_call("alerts", "GET", path)) == f"HTTP 200\n{answer}"
    request, = SEEN
    assert request.url.host == "kube-prometheus-stack-alertmanager.monitoring.svc.cluster.local"
    assert request.url.port == 9093
    assert request.url.path == "/api/v2" + path


@pytest.mark.parametrize(("method", "path"), [
    ("POST", "/silences"), ("POST", "/alerts"),
    ("DELETE", "/silence/11111111-2222-3333-4444-555555555555"),
])
def test_alertmanager_rejects_writes_without_a_request(method, path):
    with pytest.raises(core.ToolError, match="alerts is read only: GET requests only"):
        run(tools.api_call("alerts", method, path))
    assert SEEN == []


def test_alertmanager_repeats_filter_parameters():
    matchers = ['alertname="ExampleQueueSlow"', 'severity="warning"']
    assert run(tools.api_call("alerts", "GET", "/alerts", query={"filter": matchers})).startswith("HTTP 200\n")
    request, = SEEN
    assert request.url.params.multi_items() == [("filter", matcher) for matcher in matchers]


def test_alertmanager_is_listed_as_read_only_once():
    line, = [line for line in run(tools.lab_services()).splitlines() if line.startswith("- alerts: Alertmanager, ")]
    assert line.endswith(" (read only)")
    assert line.count(" (read only)") == 1


def test_alertmanager_guide_is_available_and_searchable():
    guide = run(tools.api_find("alerts"))
    assert guide.startswith("# alerts: Alertmanager")
    assert "GET /silences" in guide
    hits = run(tools.api_find("alerts", "silence"))
    assert "From the guide:" in hits and "GET /silences" in hits
    assert SEEN == []


def test_alertmanager_guide_explains_how_to_find_the_silence_for_an_alert():
    hits = run(tools.api_find("alerts", "silencedBy"))
    assert any(
        "status.silencedBy" in line and "GET /alerts" in line and "GET /silence/{id}" in line
        for line in hits.splitlines()
    )
    assert SEEN == []


@pytest.mark.parametrize(("service", "root", "endpoint"), [
    ("metrics", "/api/v1", "/query"), ("notes", "/api", "/documents.info"),
    ("alerts", "/api/v2", "/alerts"),
])
def test_api_call_doubled_root_is_explained_without_retry(service, root, endpoint):
    status, hint, body = run(tools.api_call(service, "GET", root + endpoint)).splitlines()
    assert status == "HTTP 404"
    assert hint == (f"[paths are relative to {service}'s API root, which already ends in {root}: "
                    f'try {endpoint}. api_find("{service}") lists the endpoints.]')
    assert json.loads(body)["message"].endswith(root + root + endpoint)
    assert [request.url.path for request in SEEN] == [root + root + endpoint]


@pytest.mark.parametrize(("path", "suggestion", "requested", "query"), [
    ("/api/v1/query?query=up", "/query?query=up", "/api/v1/api/v1/query", {"query": "up"}),
    ("/api/v1", "/", "/api/v1/api/v1", {}),
])
def test_api_call_hint_preserves_query_or_suggests_root(path, suggestion, requested, query):
    status, hint, body = run(tools.api_call("metrics", "GET", path)).splitlines()
    assert status == "HTTP 404"
    assert hint == ("[paths are relative to metrics's API root, which already ends in /api/v1: "
                    f'try {suggestion}. api_find("metrics") lists the endpoints.]')
    assert json.loads(body)["message"].endswith(requested)
    assert [(request.url.path, dict(request.url.params)) for request in SEEN] == [(requested, query)]


def test_api_call_other_replies_unchanged(monkeypatch):
    assert run(tools.api_call("metrics", "GET", "/query")) == 'HTTP 200\n{"status":"success","data":{"result":[]}}'
    assert run(tools.api_call("tasks", "GET", "/nope")) == 'HTTP 404\n{"message":"no route GET vikunja/api/v1/nope"}'
    assert run(tools.api_call("tasks", "GET", "/api/v12/nope")) == (
        'HTTP 404\n{"message":"no route GET vikunja/api/v1/api/v12/nope"}'
    )
    monkeypatch.setenv("TASKS_URL", "http://vikunja.example")
    assert run(tools.api_call("tasks", "GET", "/api/v1/nope")) == 'HTTP 404\n{"message":"no route GET vikunja/api/v1/nope"}'


def test_disabled_service(monkeypatch):
    monkeypatch.delenv("OUTLINE_API_KEY")
    with pytest.raises(core.ToolError, match="no key set"):
        run(tools.notes_search("x"))
    assert "notes: Outline" in run(tools.lab_services()) and "[not set up yet]" in run(tools.lab_services())


def test_files_and_pdfs(pretend_lab):
    from reportlab.pdfgen import canvas

    for name, words in (("a.pdf", ["alpha one", "alpha two"]), ("b.pdf", ["beta one"])):
        sheet = canvas.Canvas(str(pretend_lab / name))
        for word in words:
            sheet.drawString(72, 720, word)
            sheet.showPage()
        sheet.save()
    assert "merged.pdf" in run(tools.pdf_merge(["a.pdf", "b.pdf"]))
    text = run(tools.file_text("merged.pdf"))
    assert "[PDF, 3 pages]" in text and "beta one" in text
    run(tools.pdf_split("merged.pdf", "3,1", "pick.pdf"))
    picked = run(tools.file_text("pick.pdf"))
    assert picked.index("beta one") < picked.index("alpha one") and "alpha two" not in picked
    assert "a-ocr.pdf" in run(tools.pdf_ocr("a.pdf", "eng+rus"))
    assert "pick.pdf" in run(tools.files_list())
    run(tools.file_delete("pick.pdf"))
    with pytest.raises(core.ToolError, match="no file named"):
        run(tools.file_text("pick.pdf"))
    with pytest.raises(core.ToolError):
        run(tools.pdf_split("merged.pdf", "9"))
    assert core.work_path("../../etc/passwd").parent == pretend_lab
    assert core.clip("x" * 500, 200).endswith("[300 more characters; call again with start=200]")


def test_private_addresses_are_refused(monkeypatch):
    monkeypatch.undo()
    for url in ("http://127.0.0.1/", "http://192.168.1.1/admin", "file:///etc/passwd", "http://[::1]/"):
        with pytest.raises(core.ToolError):
            run(core.require_public(url))
