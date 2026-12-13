"""The six tools added in 0.2.1, through lab-mcp's real MCP endpoint on a loopback port.

app.build_app() - the token door, the log wrapper and the MCP server the
cluster runs - is served by uvicorn on 127.0.0.1, on a port the system picks,
and two independent clients talk to it: the MCP SDK's own client and the
plain JSON-RPC client written here. The tools reach small fakes of Prometheus
and Outline written here and the fake Manyfold of test_model_extras.py, all on
loopback, and work in a temporary workspace. All data is made up.

Run from images/lab-mcp:  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. uv run --no-project --python 3.13 --with-requirements requirements.txt --with pytest --with reportlab pytest -q -p no:cacheprovider tests/test_release_tools.py
"""

import asyncio
import base64
import hashlib
import inspect
import io
import itertools
import json
import logging
import re
import socket
import threading
import time
import zipfile
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import httpx
import httpx2
import pytest
import uvicorn
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from PIL import Image
from test_model_extras import manyfold  # noqa: F401  (loopback Manyfold with cover selection and replacement)

from lab_mcp import app, core, inspection, metrics, models, tools, wiki

NEW = ["metrics_query", "notes_backlinks", "notes_archive", "files_inspect", "models_verify", "models_preview"]
FUNCTIONS = {fn.__name__: fn for fn in (metrics.metrics_query, wiki.notes_backlinks, wiki.notes_archive,
                                        inspection.files_inspect, models.models_verify, models.models_preview)}
TOKEN = "release-test-token-0123456789"
HEADERS = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json, text/event-stream"}
CONFIRM = "archive with descendants"
TARGET = "11111111-2222-4888-8888-555555555555"
LINKER = "22222222-3333-4444-9999-555555555555"
QUERY = 'up{job="qx9-exporter"}'
# What the inputs and the fakes' data hold: none of it may reach a log line.
MARKERS = ["qx9", TARGET, LINKER]


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def png(size=(4, 3), color=(30, 90, 200)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, "PNG")
    return buffer.getvalue()


SHOT = png()
SHOT_NAME = f"preview-{sha(SHOT)[:16]}.png"
REPLACEMENT = png(color=(90, 30, 200))
REVISION_PNG = "bracket-qx9.r20261210T090000Z-0a0b0c0d.png"
STL = b"solid bracket_qx9\nendsolid bracket_qx9\n"


# --- fakes of Prometheus and Outline, on loopback --------------------------------


class Service(ThreadingHTTPServer):
    """A JSON service on 127.0.0.1 that answers from `routes` and keeps each request in `seen`."""

    daemon_threads = True

    def __init__(self, routes):
        super().__init__(("127.0.0.1", 0), Handler)
        self.routes = routes  # (method, path) -> function(query, body) -> (status, payload)
        self.seen: list[tuple[str, str, dict, object]] = []
        self.lock = threading.Lock()
        self.url = f"http://127.0.0.1:{self.server_address[1]}"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args) -> None:
        pass

    def answer(self) -> None:
        split = urlsplit(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        query = parse_qs(split.query)
        with self.server.lock:
            self.server.seen.append((self.command, split.path, query, body))
        route = self.server.routes.get((self.command, split.path))
        status, payload = route(query, body) if route else (404, {"error": "no such route"})
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = answer


def serving(routes):
    server = Service(routes)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    return server, thread


def stop(server, thread) -> None:
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


@pytest.fixture
def prometheus(monkeypatch):
    def query(params, _):
        series = {"__name__": "up", "job": "qx9-exporter"} if "qx9" in params["query"][0] else {}
        return 200, {"status": "success", "data": {"resultType": "vector",
                                                   "result": [{"metric": series, "value": [1765600000, "1"]}]}}

    server, thread = serving({("GET", "/api/v1/query"): query})
    monkeypatch.setenv("METRICS_URL", server.url + "/api/v1")
    yield server
    stop(server, thread)


def document(archived_at=None):
    return {"data": {"id": TARGET, "title": "Boiler QX9 details", "archivedAt": archived_at, "deletedAt": None,
                     "text": "not for display"}}


@pytest.fixture
def outline(monkeypatch):
    def listing(_, body):
        if body.get("backlinkDocumentId") == TARGET:
            rows = [{"id": LINKER, "title": "Boiler QX9 manual", "url": "/doc/boiler-qx9-manual"}]
            return 200, {"data": rows, "pagination": {"limit": body["limit"], "offset": body["offset"], "total": 1}}
        return 200, {"data": [], "pagination": {"limit": body.get("limit", 1), "offset": 0, "total": 0}}

    server, thread = serving({
        ("POST", "/api/documents.list"): listing,
        ("POST", "/api/documents.info"): lambda _, body: (200, document()),
        ("POST", "/api/documents.archive"): lambda _, body: (500, {"error": "the test never archives"}),
    })
    monkeypatch.setenv("NOTES_URL", server.url + "/api")
    monkeypatch.setenv("NOTES_PUBLIC_URL", "http://127.0.0.1:9/")  # links only; never contacted
    monkeypatch.setenv("OUTLINE_API_KEY", "outline-fixture")
    yield server
    stop(server, thread)


# --- lab-mcp itself, served on a loopback port -----------------------------------


class Lab:
    def __init__(self, url: str, hosts: list[str]):
        self.url = url
        self.hosts = hosts


@pytest.fixture
def lab(tmp_path, monkeypatch, manyfold, prometheus, outline):
    """app.build_app() under uvicorn on 127.0.0.1, its tools reaching the fakes only."""
    monkeypatch.setenv("MCP_TOKEN", TOKEN)
    monkeypatch.setattr(core, "WORK", tmp_path)
    hosts: list[str] = []
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))  # the port is fixed before the server starts: no race for it
    listener.listen(16)
    server = uvicorn.Server(uvicorn.Config(app.build_app(), log_config=None, access_log=False, lifespan="on"))

    async def serve():
        async def note(request):
            hosts.append(request.url.host)

        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=httpx.Timeout(30, connect=5),
                                     event_hooks={"request": [note]}) as client:
            core.set_client(client)
            try:
                await server.serve(sockets=[listener])
            finally:
                core.set_client(None)

    thread = threading.Thread(target=asyncio.run, args=(serve(),), daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "lab-mcp did not start on loopback"
        time.sleep(0.01)
    url = f"http://127.0.0.1:{listener.getsockname()[1]}"
    assert httpx.get(url + "/healthz", trust_env=False).text == "ok\n"
    try:
        yield Lab(url, hosts)
    finally:
        server.should_exit = True
        thread.join(timeout=20)
        listener.close()
        core.set_client(None)
    assert not thread.is_alive(), "lab-mcp did not stop"
    assert set(hosts) <= {"127.0.0.1"}


class Rpc:
    """The plain client: JSON-RPC over HTTP, one connection of its own."""

    def __init__(self, url: str):
        self.http = httpx.Client(base_url=url, headers=HEADERS, trust_env=False, timeout=30)
        self.ids = itertools.count(1)
        self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                "clientInfo": {"name": "plain-test-client", "version": "0"}})

    def rpc(self, method: str, params: dict | None = None) -> dict:
        reply = self.http.post("/mcp", json={"jsonrpc": "2.0", "id": next(self.ids), "method": method,
                                             "params": params or {}})
        assert reply.status_code == 200, reply.text
        answer = reply.json()
        assert "error" not in answer, answer
        return answer["result"]

    def call(self, tool: str, **arguments) -> tuple[bool, str]:
        result = self.rpc("tools/call", {"name": tool, "arguments": arguments})
        return bool(result.get("isError")), "\n".join(c["text"] for c in result["content"] if c["type"] == "text")

    def close(self) -> None:
        self.http.close()


def sdk(lab: Lab, steps):
    """Run `steps(session)` in the MCP SDK's own client, on a connection of its own."""

    async def go():
        async with httpx2.AsyncClient(headers={"Authorization": HEADERS["Authorization"]}, trust_env=False,
                                      timeout=30) as http:
            async with streamable_http_client(lab.url + "/mcp", http_client=http) as streams:
                async with ClientSession(streams[0], streams[1]) as session:
                    await session.initialize()
                    return await steps(session)

    return asyncio.run(go())


def sdk_call(lab: Lab, tool: str, **arguments) -> tuple[bool, str]:
    async def steps(session):
        result = await session.call_tool(tool, arguments)
        return bool(result.is_error), "\n".join(c.text for c in result.content if c.type == "text")

    return sdk(lab, steps)


@pytest.fixture
def plain(lab):
    client = Rpc(lab.url)
    yield client
    client.close()


# --- what the tools publish ---------------------------------------------------------


def test_the_six_are_registered_once_each_and_logged_privately():
    names = [fn.__name__ for fn in tools.TOOLS]
    assert [name for name, count in Counter(names).items() if count > 1] == []
    assert all(names.count(name) == 1 for name in NEW)
    assert {name: fn for name, fn in zip(names, tools.TOOLS) if name in NEW} == FUNCTIONS
    assert set(NEW) <= app.PRIVATE_TOOLS and not set(NEW) & app.PROJECTED_TOOLS


def test_lab_services_names_the_six_and_which_model_tools_write():
    text = asyncio.run(tools.lab_services())
    for name in NEW:
        assert name in text, name
    assert "models_verify re-reads saved files and compares their sha256 (read only, safe to repeat)" in text
    assert "Only models_save" in text and "and models_preview" in text and "write to the model library" in text
    assert "api_call on models stays read only" in text


def test_both_clients_list_every_tool_once_with_the_six_real_contracts(lab, plain):
    async def steps(session):
        page = await session.list_tools()
        assert page.next_cursor is None  # one page: nothing left out
        return [tool.model_dump(by_alias=True, exclude_none=True) for tool in page.tools]

    by_sdk = sdk(lab, steps)
    raw = plain.rpc("tools/list")
    assert "nextCursor" not in raw
    by_plain = raw["tools"]
    for listed in (by_sdk, by_plain):
        names = [tool["name"] for tool in listed]
        assert names == [fn.__name__ for fn in tools.TOOLS]  # every tool, once, in registration order
    published = {tool["name"]: tool for tool in by_plain}
    for tool in by_sdk:
        assert tool["inputSchema"] == published[tool["name"]]["inputSchema"], tool["name"]
        assert tool["description"] == published[tool["name"]]["description"], tool["name"]

    for name in NEW:
        tool, fn = published[name], FUNCTIONS[name]
        params = inspect.signature(fn).parameters
        schema = tool["inputSchema"]
        assert list(schema["properties"]) == list(params), name
        assert sorted(schema.get("required", [])) == sorted(
            key for key, param in params.items() if param.default is inspect.Parameter.empty), name
        for key, prop in schema["properties"].items():
            assert {"type", "anyOf", "enum"} & set(prop), (name, key, prop)  # the annotation resolved
            if params[key].default is not inspect.Parameter.empty:
                assert prop["default"] == params[key].default, (name, key)
        assert tool["description"] == fn.__doc__, name  # the docstring, as written

    properties = {name: published[name]["inputSchema"]["properties"] for name in NEW}
    confirm = properties["notes_archive"]["confirm"]
    assert confirm["enum"] == [False, CONFIRM] and confirm["default"] is False and "type" not in confirm
    assert properties["models_verify"]["expected"]["anyOf"] == [
        {"additionalProperties": {"type": "string"}, "type": "object"}, {"type": "string"}, {"type": "null"}]
    assert properties["metrics_query"]["labels"]["anyOf"] == [
        {"items": {"type": "string"}, "type": "array"}, {"type": "string"}, {"type": "null"}]
    assert properties["files_inspect"]["sha256"]["anyOf"] == [{"type": "string"}, {"type": "null"}]
    for name, key in (("metrics_query", "limit"), ("notes_backlinks", "limit"), ("notes_backlinks", "offset"),
                      ("files_inspect", "start"), ("files_inspect", "limit")):
        assert properties[name][key]["type"] == "integer", (name, key)
    assert published["models_preview"]["inputSchema"]["required"] == ["model_id"]
    file = properties["models_preview"]["file"]
    assert file["anyOf"] == [{"type": "string"}, {"type": "null"}] and file["default"] is None


# --- each tool, called the way an agent calls it -----------------------------------


def lab_lines(out: str) -> list[dict]:
    return [json.loads(line) for line in out.splitlines() if line.startswith('{"event": "lab-mcp"')]


def assert_logged_privately(capfd, caplog, markers: list[str], prometheus) -> list[dict]:
    """The new tools' log lines hold sizes, numbers and error classes only; nothing in `markers` is logged."""
    out, err = capfd.readouterr()
    lines = lab_lines(out)
    for line in lines:
        if line["tool"] not in NEW:
            continue
        for key, value in line["args"].items():
            assert isinstance(value, (bool, int, float)) or re.fullmatch(r"<\d+ (?:chars|items)>", value), (line, key)
        assert "run_id" not in line.get("run", {}), line
        assert line["ok"] or re.fullmatch(r"\w+", line["error"]), line
    for captured in (out, err, caplog.text):
        for marker in markers:
            assert marker.lower() not in captured.lower(), (marker, captured[-2000:])
    # The capture is real: a tool outside the private set still logs its request and its arguments in full.
    assert f"HTTP Request: GET {prometheus.url}/api/v1/query?query=vector%281%29" in caplog.text
    control, = [line for line in lines if line["tool"] == "api_call"]
    assert control["args"]["service"] == "metrics" and control["args"]["path"] == "/query"
    return lines


def control_call(plain) -> None:
    failed, text = plain.call("api_call", service="metrics", method="GET", path="/query", query={"query": "vector(1)"})
    assert not failed and text.startswith("HTTP 200"), text


def test_the_reading_tools_answer_both_clients_from_the_fakes(lab, plain, manyfold, prometheus, outline, tmp_path,
                                                             capfd, caplog):
    caplog.set_level(logging.INFO)
    capfd.readouterr()
    control_call(plain)

    failed, text = sdk_call(lab, "metrics_query", query=QUERY, labels=["job"])
    assert not failed and 'job="qx9-exporter"' in text and "  1" in text, text
    assert [(m, p, q["query"]) for m, p, q, _ in prometheus.seen[1:]] == [("GET", "/api/v1/query", [QUERY])]

    failed, text = plain.call("notes_backlinks", id=TARGET)
    assert not failed and f'"Boiler QX9 manual"  [id {LINKER}]' in text and "End of results." in text, text
    assert [(path, body) for _, path, _, body in outline.seen] == [
        ("/api/documents.list", {"backlinkDocumentId": TARGET, "limit": 10, "offset": 0})]

    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("3D/3dmodel.model", "<model unit='millimeter'/>")
        archive.writestr("notes-qx9.txt", "synthetic")
    data = bundle.getvalue()
    (tmp_path / "bundle-qx9.zip").write_bytes(data)
    before = sorted((p.name, p.stat().st_mtime_ns) for p in tmp_path.iterdir())
    failed, text = sdk_call(lab, "files_inspect", name="bundle-qx9.zip", sha256=sha(data))
    assert not failed and "Comparison: matches the expected SHA-256" in text and "ZIP check: passed" in text, text
    assert '2. "notes-qx9.txt" 9 bytes' in text
    failed, text = plain.call("files_inspect", name="../bundle-qx9.zip")
    assert failed
    failed, text = plain.call("files_inspect", name="missing-qx9.zip")
    assert failed and "missing-qx9.zip" in text  # the caller is told; the log is not
    assert sorted((p.name, p.stat().st_mtime_ns) for p in tmp_path.iterdir()) == before

    mid = manyfold.add_model("Bracket QX9", files=[("bracket-qx9.stl", STL)])
    failed, text = plain.call("models_verify", model_id=mid, file="bracket-qx9.stl", expected=sha(STL))
    assert not failed and text.startswith("VERIFIED: file bracket-qx9.stl "), text
    failed, text = sdk_call(lab, "models_verify", model_id=mid, file="bracket-qx9.stl", expected="0" * 64)
    assert not failed and text.startswith("NOT VERIFIED") and "MISMATCH" in text, text
    assert all(e["method"] in ("GET", "HEAD") for e in manyfold.log) and set(manyfold.token_requests) <= {"read"}
    assert sorted((p.name, p.stat().st_mtime_ns) for p in tmp_path.iterdir()) == before

    lines = assert_logged_privately(capfd, caplog, MARKERS + [mid, sha(data), sha(STL)], prometheus)
    assert [(line["tool"], line["ok"]) for line in lines if line["tool"] in NEW] == [
        ("metrics_query", True), ("notes_backlinks", True), ("files_inspect", True), ("files_inspect", False),
        ("files_inspect", False), ("models_verify", True), ("models_verify", True)]


def test_the_writing_tools_write_only_when_confirmed_and_allowed(lab, plain, manyfold, prometheus, outline, tmp_path,
                                                                 monkeypatch, capfd, caplog):
    caplog.set_level(logging.INFO)
    capfd.readouterr()
    control_call(plain)

    # notes_archive: the default is a dry run that reads only; a wrong confirmation sends nothing.
    failed, text = sdk_call(lab, "notes_archive", id=TARGET)
    assert not failed and text.startswith(f'Dry run: would target "Boiler QX9 details" [id {TARGET}]. Nothing was written.'), text
    assert f'confirm="{CONFIRM}"' in text
    for value in (True, 0, "true", "yes", CONFIRM + " ", CONFIRM.upper()):
        failed, text = plain.call("notes_archive", id=TARGET, confirm=value)
        assert failed and "confirm" in text, (value, text)
    failed, text = sdk_call(lab, "notes_archive", id=TARGET, confirm="yes")
    assert failed and "confirm" in text, text
    assert [path for _, path, _, _ in outline.seen] == ["/api/documents.info"]

    # models_preview: no file means inspect; only an allowed write can attach or replace a cover.
    originals = {"bracket-qx9.stl": STL, REVISION_PNG: png(color=(30, 200, 90))}
    mid = manyfold.add_model("Bracket QX9", files=originals.items())
    path = f"/models/{mid}"
    raw = f"{path}/raw/{SHOT_NAME}"
    files = manyfold.models[mid]["files"]
    before = {fid: record.copy() for fid, record in files.items()}

    def writes():
        return [e for e in manyfold.log if e["method"] not in ("GET", "HEAD")]

    def reads_since(index):
        return [(e["method"], e["path"]) for e in manyfold.log[index:] if e["scopes"] == {"read"}]

    (tmp_path / "shot-qx9.png").write_bytes(SHOT)
    (tmp_path / "replacement-qx9.png").write_bytes(REPLACEMENT)
    failed, text = sdk_call(lab, "models_preview", model_id=mid, file="shot-qx9.png")
    assert failed and "switched off" in text and "Nothing was attached" in text, text
    assert manyfold.log == [] and manyfold.token_requests == []
    failed, text = plain.call("models_preview", model_id=mid)
    assert not failed and text.startswith(f"No selected cover on model 'Bracket QX9' [id {mid}]."), text
    assert "1 attached image file(s)" in text
    assert reads_since(0) == [("GET", path)] and not writes() and manyfold.token_requests == ["read"]

    monkeypatch.setenv("MANYFOLD_SAVE_ENABLED", "true")
    for blank in ("", " "):
        size = len(manyfold.log)
        failed, text = sdk_call(lab, "models_preview", model_id=mid, file=blank)
        assert failed and "file must be the plain name of a PNG" in text, text
        assert len(manyfold.log) == size and manyfold.token_requests == ["read"]

    failed, text = plain.call("models_preview", model_id=mid, file="shot-qx9.png")
    assert not failed and text.startswith(f"Attached {SHOT_NAME} to model 'Bracket QX9' [id {mid}]: read back"), text
    assert "; selected cover" in text and sha(SHOT) in text
    cover = manyfold.file_id(mid, SHOT_NAME)
    assert manyfold.covers[mid] == cover
    assert manyfold.names(mid) == sorted([*originals, SHOT_NAME])
    upload_id, = manyfold.uploads
    upload_path = f"/upload/{upload_id}"
    added = writes()
    assert [(e["method"], e["path"]) for e in added] == [
        ("POST", "/upload"), ("PATCH", upload_path), ("POST", f"{path}/model_files"), ("PATCH", path)]
    assert all(e["scopes"] == {"write", "upload"} for e in added)
    assert added[0]["body"] == b"" and added[0]["headers"]["upload-length"] == str(len(SHOT))
    assert added[0]["headers"]["upload-metadata"] == "filename " + base64.b64encode(SHOT_NAME.encode()).decode()
    assert added[1]["body"] == SHOT
    assert json.loads(added[2]["body"]) == {"files": [{"id": manyfold.url + upload_path, "name": SHOT_NAME}]}
    assert json.loads(added[3]["body"]) == {"preview_file": {"@id": f"{manyfold.url}{path}/model_files/{cover}"}}
    assert ("GET", raw) in reads_since(manyfold.log.index(added[2]) + 1)
    assert ("GET", path) in reads_since(manyfold.log.index(added[3]) + 1)

    with monkeypatch.context() as disabled:
        disabled.delenv("MANYFOLD_SAVE_ENABLED")
        size = len(manyfold.log)
        failed, text = sdk_call(lab, "models_preview", model_id=mid)
        assert not failed and text.startswith(f"Selected cover on model 'Bracket QX9' [id {mid}]: {SHOT_NAME!r}"), text
        assert f"[file {cover}, image/png]" in text and sha(SHOT) in text
        assert f'models_get(model_id="{mid}", file="{cover}")' in text
        assert ("GET", raw) in reads_since(size) and writes() == added
        assert manyfold.token_requests == ["read", "write upload"]

    failed, text = sdk_call(lab, "models_preview", model_id=mid, file="shot-qx9.png")
    assert not failed and text.startswith("Already attached") and "Nothing was written" in text, text
    assert writes() == added and manyfold.token_requests == ["read", "write upload"]
    failed, text = plain.call("models_preview", model_id=mid, file="../shot-qx9.png")
    assert failed
    assert writes() == added
    failed, text = sdk_call(lab, "models_verify", model_id=mid, file=SHOT_NAME, expected=sha(SHOT))
    assert not failed and text.startswith(f"VERIFIED: file {SHOT_NAME} "), text

    failed, text = sdk_call(lab, "models_preview", model_id=mid, file="replacement-qx9.png")
    assert not failed and text.startswith(f"Replaced {SHOT_NAME} on model 'Bracket QX9' [id {mid}]"), text
    assert "selected cover read back and matches" in text and sha(REPLACEMENT) in text
    updated = writes()
    assert updated[:-1] == added
    assert updated[-1] == {"method": "PUT", "path": raw, "scopes": {"write", "upload"}, "body": REPLACEMENT}
    checked = reads_since(manyfold.log.index(updated[-1]) + 1)
    assert ("GET", raw) in checked and ("GET", path) in checked
    assert manyfold.token_requests == ["read", "write upload", "write upload"]
    assert manyfold.covers[mid] == cover and files == {**before, cover: {"filename": SHOT_NAME, "data": REPLACEMENT}}

    failed, text = plain.call("models_verify", model_id=mid, file=cover, expected=sha(REPLACEMENT))
    assert not failed and text.startswith(f"VERIFIED: file {SHOT_NAME} "), text
    assert writes() == updated
    assert sorted(p.name for p in tmp_path.iterdir()) == ["replacement-qx9.png", "shot-qx9.png"]

    markers = MARKERS + [mid, cover, upload_id, SHOT_NAME, sha(SHOT), sha(REPLACEMENT)]
    lines = assert_logged_privately(capfd, caplog, markers, prometheus)
    assert [(line["tool"], line["ok"]) for line in lines if line["tool"] in NEW] == [
        ("notes_archive", True), ("models_preview", False), ("models_preview", True), ("models_preview", False),
        ("models_preview", False), ("models_preview", True), ("models_preview", True), ("models_preview", True),
        ("models_preview", False), ("models_verify", True), ("models_preview", True), ("models_verify", True)]
    disabled, = [line for line in lines if line["tool"] == "models_preview" and not line["ok"]][:1]
    assert disabled["error"] == "ToolError" and disabled.get("run") == {"failure_kind": "disabled"}
