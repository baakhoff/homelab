"""The nine 3D tools through lab-mcp's real MCP endpoint, end to end.

Every call here is JSON-RPC over HTTP to app.build_app() - the token door,
the log wrapper and the MCP server the cluster runs - and every tool reaches
its service over a real loopback socket: the pretend Sculta worker of
test_sculta.py (or a real v0.4.6 worker when SCULTA_WORKER_URL names one)
and the fake Manyfold v0.154.1 of test_models.py. Nothing in between is
replaced: not revision_outputs, not the HTTP client.

Run from images/lab-mcp:  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. uv run --no-project --python 3.13 --with-requirements requirements.txt --with pytest --with reportlab pytest -q -p no:cacheprovider

The "real worker" cases are skipped unless SCULTA_WORKER_URL is set; the
sculta image workflow sets it, with the pinned worker on loopback.
"""

import asyncio
import hashlib
import inspect
import io
import itertools
import json
import logging
import os
import re
import threading
import zipfile
from collections import Counter

import httpx
import pytest
from starlette.testclient import TestClient
from test_models import manyfold, saving  # noqa: F401  (fixtures: the fake Manyfold, and saving switched on)
from test_sculta import Worker, invariants, mesh_file, observation, png, refused, worker as fixture_worker

from lab_mcp import app, core, models, sculta, tools

NINE = ["sculta_eval", "sculta_preview", "sculta_export", "sculta_process", "sculta_inspect", "sculta_spec",
        "models_search", "models_get", "models_save"]
TOKEN = "integration-test-token-0123456789"
HEADERS = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json, text/event-stream",
           "Content-Type": "application/json"}
REAL_WORKER = os.environ.get("SCULTA_WORKER_URL", "").rstrip("/")

NAME = "Wandhalter QX7"
STEM = "wandhalter-qx7"  # models_save's file name stem for NAME
V1 = "# Wandhalter QX7, first revision (synthetic, test only)\nbracket_qx7 = box(40, 20, 10)\n"
V2 = "# Wandhalter QX7, second revision, thicker (synthetic, test only)\nbracket_qx7 = box(40, 20, 12)\n"
BROKEN = "bracket_qx7 = boxx(40, 20, 10)\n"
# What the inputs above hold. None of it may reach a log line.
PRIVATE = re.compile(r"qx7|wandhalter|boxx", re.I)
REV = r"r\d{8}T\d{6}Z-[0-9a-f]{8}"


class Mcp:
    """An MCP client's side of lab-mcp: initialize, tools/list, tools/call."""

    def __init__(self, http: TestClient):
        self.http = http
        self.ids = itertools.count(1)
        self.sent: list[tuple[int | None, str, str]] = []  # (port, method, path) of each tool request

    def rpc(self, method: str, params: dict | None = None) -> dict:
        reply = self.http.post("/mcp", headers=HEADERS, json={
            "jsonrpc": "2.0", "id": next(self.ids), "method": method, "params": params or {}})
        assert reply.status_code == 200, reply.text
        answer = reply.json()
        assert "error" not in answer, answer
        return answer["result"]

    def call(self, tool: str, **arguments) -> tuple[bool, str]:
        result = self.rpc("tools/call", {"name": tool, "arguments": arguments})
        text = "\n".join(item["text"] for item in result["content"] if item["type"] == "text")
        return bool(result.get("isError")), text


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """lab-mcp's ASGI app with a loopback-only HTTP client for its tools."""
    monkeypatch.setenv("MCP_TOKEN", TOKEN)
    monkeypatch.setattr(core, "WORK", tmp_path)
    hosts: list[str] = []
    sent: list[tuple[int | None, str, str]] = []

    async def note(request):
        hosts.append(request.url.host)
        sent.append((request.url.port, request.method, request.url.path))

    client = httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=httpx.Timeout(60, connect=5),
                               event_hooks={"request": [note]})
    core.set_client(client)
    with TestClient(app.build_app()) as http:
        mcp = Mcp(http)
        mcp.sent = sent
        mcp.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                               "clientInfo": {"name": "test", "version": "0"}})
        yield mcp
        http.portal.call(client.aclose)
    core.set_client(None)
    assert set(hosts) <= {"127.0.0.1"}


# --- the worker: pretend, or the real one ----------------------------------------

# GET /spec at v0.4.6 (crates/forma-lang/src/lib.rs): SPEC_PIPE and the scene topic begin so.
SPEC_PIPE_HEAD = "Forma-Pipe (Z-up, watertight, default m; scalars persist):"
SPEC_SCENE_HEAD = "Forma-Pipe // Multi-Object Scene Graph, Hierarchy & Instancing:"
THREEMF_UNITS = {"mm": "millimeter", "cm": "centimeter", "m": "meter", "um": "micron", "in": "inch", "ft": "foot"}
BOX = re.compile(r"(?P<name>\w+) = box\((?P<x>[\d.]+), (?P<y>[\d.]+), (?P<z>[\d.]+)\)")
LOAD = re.compile(r'(?P<name>\w+) = load\("mesh\.(?:glb|obj|stl)"\)')
CALL = re.compile(r"\w+ = (?P<fn>\w+)\(.*\)")


def box_3mf(size, unit: str) -> bytes:
    """A box as forma-core's write_3mf_bytes_with_unit writes it: corners about the origin, two triangles a side."""
    hx, hy, hz = (float(s) / 2 for s in size)
    corners = [(-hx, -hy, -hz), (hx, -hy, -hz), (hx, hy, -hz), (-hx, hy, -hz),
               (-hx, -hy, hz), (hx, -hy, hz), (hx, hy, hz), (-hx, hy, hz)]
    quads = [(0, 3, 2, 1), (4, 5, 6, 7), (0, 1, 5, 4), (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)]
    model = (f'<?xml version="1.0" encoding="UTF-8"?><model unit="{unit}" xml:lang="en-US" '
             'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources><object id="1" type="model"><mesh><vertices>'
             + "".join(f'<vertex x="{x:.6f}" y="{y:.6f}" z="{z:.6f}"/>' for x, y, z in corners)
             + "</vertices><triangles>"
             + "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/><triangle v1="{a}" v2="{c}" v3="{d}"/>' for a, b, c, d in quads)
             + '</triangles></mesh></object></resources><build><item objectid="1"/></build></model>')
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("_rels/.rels", "<Relationships/>")
        archive.writestr("3D/3dmodel.model", model)
    return out.getvalue()


def forma(seen: dict):
    """forma-server v0.4.6's answer to one request, for scripts of named box() parts or one load()."""
    method, path, request = seen["method"], seen["path"], seen["json"] or {}
    if (method, path) == ("GET", "/health"):
        return 200, "application/json; charset=utf-8", {}, json.dumps({"status": "ok", "version": "0.4.6", "workers": 2}).encode()
    if (method, path) == ("GET", "/spec"):
        topic = (seen["query"].get("topic") or [""])[0]
        if topic not in ("", "scene"):
            return refused(400, f"unknown spec topic '{topic}' (valid: deform, curves, uv, remesh, scene)")
        return 200, "text/plain; charset=utf-8", {}, f"{SPEC_SCENE_HEAD if topic else SPEC_PIPE_HEAD}\n...\n".encode()
    if (method, path) == ("POST", "/v1/process"):
        return mesh_file(request["output_format"])
    if (method, path) != ("POST", "/v1/eval"):
        return refused(404, f"unknown route {method} {path}; valid endpoints: GET /health, GET /spec, POST /v1/eval, POST /v1/process")
    parts = {}
    for number, line in enumerate(request["code"].splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        box, load = BOX.fullmatch(line), LOAD.fullmatch(line)
        if not (box or load):
            call = CALL.fullmatch(line)
            if call:  # as pipeline.rs words it: the ctx "line N: name()", then the name again
                fn = call["fn"]
                return refused(422, f"line {number}: {fn}(): unknown function '{fn}' (did you mean 'box'?); accepted: box, load")
            return refused(422, f"line {number}: not a statement this pretend worker knows")
        parts[(box or load)["name"]] = invariants(size=(float(box["x"]), float(box["y"]), float(box["z"]))) if box else invariants()
    unit, kind = request.get("unit", "m"), request.get("format", "json")
    if kind == "json":
        return observation(parts, unit=unit)
    inv = parts[request.get("part") or list(parts)[-1]]
    if kind == "3mf":
        return mesh_file(kind, body=box_3mf(inv["size"], THREEMF_UNITS[unit]))
    if kind == "png":
        return mesh_file(kind, body=png(request.get("size", 512), request.get("size", 512)))
    return mesh_file(kind)


@pytest.fixture(params=["pretend worker", "real worker"])
def worker(request, monkeypatch):
    """The pretend worker on loopback (None for the real one, at SCULTA_WORKER_URL)."""
    if request.param == "real worker":
        if not REAL_WORKER:
            pytest.skip("needs a running Sculta worker in SCULTA_WORKER_URL")
        monkeypatch.setattr(sculta, "SCULTA_URL", REAL_WORKER)
        yield None
        return
    server = Worker()
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    monkeypatch.setattr(sculta, "SCULTA_URL", f"http://127.0.0.1:{server.server_address[1]}")
    yield server
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def ask(lab: Mcp, worker, tool: str, **arguments) -> tuple[bool, str]:
    """One tools/call, with the requests it made in lab.sent."""
    lab.sent.clear()
    if worker is not None:
        worker.seen.clear()
        worker.replies[:] = [forma] * 10
    return lab.call(tool, **arguments)


def port(url: str) -> int | None:
    return httpx.URL(url).port


def measure_3mf(data: bytes) -> tuple[str, int, int, tuple[float, ...]]:
    """The declared unit, vertices, triangles and extent of a 3MF's one mesh."""
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        model = archive.read("3D/3dmodel.model").decode()
    unit = re.search(r'<model\b[^>]*\bunit="([^"]+)"', model)[1]
    points = [tuple(map(float, p)) for p in re.findall(r'<vertex x="([^"]+)" y="([^"]+)" z="([^"]+)"/>', model)]
    extent = tuple(round(max(p[i] for p in points) - min(p[i] for p in points), 6) for i in range(3))
    return unit, len(points), model.count("<triangle "), extent


def png_size(data: bytes) -> tuple[str, tuple[int, int]]:
    from PIL import Image

    with Image.open(io.BytesIO(data)) as image:
        return image.format, image.size


def revision_files(listing: str, rev: str) -> dict[str, str]:
    line = re.search(rf"^- {rev}  {STEM}: source \[file (\w+)\], mesh \[file (\w+)\], preview \[file (\w+)\]$", listing, re.M)
    assert line, listing
    return dict(zip(("source", "mesh", "preview"), line.groups()))


def source_in(text: str) -> str:
    shown = re.search(r"----- source begins on the next line -----\n(.*)----- source ended -----", text, re.S)
    assert shown, text
    return shown[1]


# --- registration and discovery -------------------------------------------------


def test_the_nine_tools_are_published_once_each_with_their_real_inputs(lab):
    listed = lab.rpc("tools/list")
    assert "nextCursor" not in listed
    published = {tool["name"]: tool for tool in listed["tools"]}
    counts = Counter(tool["name"] for tool in listed["tools"])
    assert [name for name, count in counts.items() if count > 1] == []
    assert len(listed["tools"]) == len(tools.TOOLS)
    functions = {fn.__name__: fn for fn in sculta.SCULTA_TOOLS + models.MODEL_TOOLS}
    assert sorted(functions) == sorted(NINE)
    for name in NINE:
        assert counts[name] == 1, name
        tool, fn = published[name], functions[name]
        params = inspect.signature(fn).parameters
        schema = tool["inputSchema"]
        assert list(schema["properties"]) == list(params), name
        assert sorted(schema.get("required", [])) == sorted(
            key for key, param in params.items() if param.default is inspect.Parameter.empty), name
        for key, prop in schema["properties"].items():
            assert "type" in prop or "anyOf" in prop, (name, key, prop)  # the annotation resolved
        assert tool["description"] == inspect.getdoc(fn), name


# --- each tool, called the way an agent calls it -----------------------------------


def test_each_of_the_nine_answers_over_mcp_from_its_service(lab, worker, manyfold, saving, tmp_path):
    to_worker, to_manyfold = port(sculta.SCULTA_URL), port(manyfold.url)
    calls = [
        ("sculta_spec", {}), ("sculta_eval", {"code": V1}), ("sculta_inspect", {"code": V1}),
        ("sculta_preview", {"code": V1, "save_as": "bracket.png"}),
        ("sculta_export", {"code": V1, "format": "stl", "save_as": "bracket.stl"}),
        ("sculta_process", {"file": "bracket.stl", "output_format": "3mf", "save_as": "bracket.3mf"}),
        ("models_save", {"name": NAME, "code": V1}), ("models_search", {"query": "QX7"}),
    ]
    answers, reached = {}, {}
    for name, arguments in calls:
        failed, answers[name] = ask(lab, worker, name, **arguments)
        assert not failed, (name, answers[name])
        reached[name] = {sent_port for sent_port, _, _ in lab.sent}
    model_id = re.search(r"\[id ([a-z0-9]{12})\]", answers["models_save"])[1]
    failed, answers["models_get"] = ask(lab, worker, "models_get", model_id=model_id)
    assert not failed, answers["models_get"]
    reached["models_get"] = {sent_port for sent_port, _, _ in lab.sent}

    assert set(answers) == set(NINE)
    assert all(reached[name] == {to_worker} for name in NINE[:6]), reached
    assert reached["models_save"] == {to_worker, to_manyfold}
    assert reached["models_search"] == reached["models_get"] == {to_manyfold}
    assert SPEC_PIPE_HEAD in answers["sculta_spec"]
    assert "bracket_qx7: 40 × 20 × 10 mm, volume 8000 mm³" in answers["sculta_eval"]
    assert "bracket_qx7: 40 × 20 × 10 mm" in answers["sculta_inspect"]
    assert "512 × 512" in answers["sculta_preview"] and "front, right, top and iso" in answers["sculta_preview"]
    assert "Saved bracket.stl" in answers["sculta_export"] and "Saved bracket.3mf" in answers["sculta_process"]
    assert {"bracket.png", "bracket.stl", "bracket.3mf"} <= {p.name for p in tmp_path.iterdir()}
    assert f"{NAME}  [id {model_id}]" in answers["models_search"]
    assert re.search(rf"^- {REV}  {STEM}: source \[file \w+\], mesh \[file \w+\], preview \[file \w+\]$",
                     answers["models_get"], re.M)


def test_the_spec_and_a_topic_come_from_the_worker(lab, worker):
    failed, core_text = ask(lab, worker, "sculta_spec")
    assert not failed and SPEC_PIPE_HEAD in core_text
    failed, scene = ask(lab, worker, "sculta_spec", topic="scene")
    assert not failed and SPEC_SCENE_HEAD in scene
    if worker is not None:
        assert [(s["method"], s["path"], s["query"]) for s in worker.seen] == [("GET", "/spec", {"topic": ["scene"]})]


# --- one revision's whole life ---------------------------------------------------


def test_a_revision_is_saved_found_read_back_and_followed_by_the_next(lab, worker, manyfold, saving, tmp_path,
                                                                      capfd, caplog):
    caplog.set_level(logging.INFO)

    # The first revision makes a new model: exact source, 3MF and preview, with three strict mm evaluations.
    failed, saved = ask(lab, worker, "models_save", name=NAME, code=V1)
    assert not failed, saved
    first = re.search(rf"Saved revision ({REV}) as a new model '{NAME}' \[id ([a-z0-9]{{12}})\]", saved)
    assert first, saved
    rev1, model_id = first.groups()
    if worker is not None:
        asked = {"code": V1, "unit": "mm", "strict": True, "dialect": "pipe"}
        assert [s["json"] for s in worker.seen] == [
            {**asked, "format": "json"},
            {**asked, "format": "3mf", "part": "bracket_qx7"},
            {**asked, "format": "png", "part": "bracket_qx7", "size": 512},
        ]
    files1 = [f"{STEM}.{rev1}.{end}" for end in ("sculta.txt", "3mf", "png")]
    assert manyfold.names(model_id) == sorted(files1)
    stored = {f["filename"]: f["data"] for f in manyfold.models[model_id]["files"].values()}
    assert stored[files1[0]] == V1.encode()
    assert measure_3mf(stored[files1[1]]) == ("millimeter", 8, 12, (40.0, 20.0, 10.0))
    assert png_size(stored[files1[2]]) == ("PNG", (512, 512))

    # It can be found, and read back: the exact source, and the 3MF and preview as stored.
    failed, found = ask(lab, worker, "models_search", query="QX7")
    assert not failed and f"{NAME}  [id {model_id}]" in found
    failed, listing = ask(lab, worker, "models_get", model_id=model_id)
    assert not failed, listing
    ids1 = revision_files(listing, rev1)
    failed, text = ask(lab, worker, "models_get", model_id=model_id, file=ids1["source"])
    assert not failed and source_in(text) == V1
    for role, filename in (("mesh", files1[1]), ("preview", files1[2])):
        failed, text = ask(lab, worker, "models_get", model_id=model_id, file=ids1[role])
        workspace_name = text.split("/files/", 1)[1].splitlines()[0]
        assert re.fullmatch(r"manyfold-[0-9a-f]{32}\.(?:3mf|png)", workspace_name)
        assert workspace_name.endswith("." + filename.rsplit(".", 1)[1])
        copy = (tmp_path / workspace_name).read_bytes()
        got = lab.http.get(f"/files/{workspace_name}", headers=HEADERS)
        assert got.status_code == 200 and got.content == copy
        assert not failed and copy == stored[filename] and hashlib.sha256(copy).hexdigest() in text

    # The next revision goes into the same model under new names; the first stays as it was.
    failed, again = ask(lab, worker, "models_save", name=NAME, code=V2, model_id=model_id)
    assert not failed, again
    second = re.search(rf"Saved revision ({REV}) added to the existing model '{NAME}' \[id {model_id}\]", again)
    assert second and second[1] != rev1, again
    rev2 = second[1]
    after = {f["filename"]: f["data"] for f in manyfold.models[model_id]["files"].values()}
    assert len(manyfold.models) == 1 and len(after) == 6
    assert {name: after[name] for name in files1} == stored
    assert after[f"{STEM}.{rev2}.sculta.txt"] == V2.encode()
    assert measure_3mf(after[f"{STEM}.{rev2}.3mf"]) == ("millimeter", 8, 12, (40.0, 20.0, 12.0))
    assert manyfold.requests("DELETE") == []

    # Both revisions are listed and each source comes back exactly.
    failed, listing = ask(lab, worker, "models_get", model_id=model_id)
    assert not failed and revision_files(listing, rev1) == ids1
    ids2 = revision_files(listing, rev2)
    for ids, code in ((ids1, V1), (ids2, V2)):
        failed, text = ask(lab, worker, "models_get", model_id=model_id, file=ids["source"])
        assert not failed and source_in(text) == code

    # A script the worker refuses comes back to the caller, with the worker's reason.
    failed, refusal = ask(lab, worker, "sculta_eval", code=BROKEN)
    assert failed and "could not run the code" in refusal

    # The log has one line per call with sizes and outcomes; no code, name, search or file name anywhere.
    out, err = capfd.readouterr()
    lines = [json.loads(line) for line in out.splitlines() if line.startswith('{"event": "lab-mcp"')]
    assert [(line["tool"], line["ok"]) for line in lines if line["tool"] != "http_get_file"] == [
        ("models_save", True), ("models_search", True), ("models_get", True), ("models_get", True),
        ("models_get", True), ("models_get", True), ("models_save", True), ("models_get", True),
        ("models_get", True), ("models_get", True), ("sculta_eval", False),
    ]
    assert lines[0]["args"] == {"name": f"<{len(NAME)} chars>", "code": f"<{len(V1)} chars>"}
    assert lines[0]["run"]["format"] == "3mf+png" and lines[-1]["error"] == "ToolError"
    # The INFO log is really captured: the test's own client still logs each request it makes.
    assert "HTTP Request: POST http://testserver/mcp" in caplog.text
    for captured in (out, err, caplog.text):
        assert not PRIVATE.search(captured), PRIVATE.search(captured)


def test_the_other_tools_still_log_each_request_and_failure(lab, manyfold, caplog):
    """Only the nine are kept out of those two libraries' lines; web_read's redirects, say, stay in the log."""
    caplog.set_level(logging.INFO)
    failed, text = lab.call("api_call", service="models", method="GET", path="/models")
    assert not failed, text
    assert f"HTTP Request: GET {manyfold.url}/models" in caplog.text
    failed, text = lab.call("api_call", service="no-such-service", method="GET", path="/")
    assert failed and "Tool 'api_call' failed" in caplog.text


def test_disabled_save_has_a_private_run_before_contacting_either_service(lab, capsys, monkeypatch):
    monkeypatch.delenv("MANYFOLD_SAVE_ENABLED", raising=False)
    failed, message = lab.call("models_save", name=NAME, code=V1)
    assert failed and "switched off" in message and not lab.sent
    raw = capsys.readouterr().out
    event, = [json.loads(line) for line in raw.splitlines() if line.startswith('{"event": "lab-mcp"')]
    assert not event["ok"] and event["error"] == "ToolError"
    assert re.fullmatch(r"[0-9a-f]{16}", event["run"]["run_id"])
    assert event["run"]["failure_kind"] == "disabled" and not event["run"].get("requests")
    assert not PRIVATE.search(raw)


@pytest.mark.parametrize("active", ["process", "inspect", "save"])
def test_heavy_admission_precedes_reads_and_holds_through_save_verification(
    active, fixture_worker, manyfold, saving, tmp_path, monkeypatch, capsys,
):
    (tmp_path / "fixture.stl").write_bytes(mesh_file("stl")[3])
    fixture_worker.replies[:] = [forma] * 10
    original = sculta._input_file
    reads = []

    def read_mesh(name):
        reads.append(name)
        return original(name)

    monkeypatch.setattr(sculta, "_input_file", read_mesh)
    calls = {
        "process": lambda: sculta.sculta_process(file="fixture.stl"),
        "inspect": lambda: sculta.sculta_inspect(file="fixture.stl"),
        "save": lambda: models.models_save(NAME, V1),
    }

    async def go():
        arrived, release = asyncio.Event(), asyncio.Event()
        blocked = False

        async def stall(request):
            nonlocal blocked
            assert request.url.host == "127.0.0.1"
            hold = ("/raw/" in request.url.path if active == "save"
                    else request.url.path in ("/v1/process", "/v1/eval"))
            if hold and not blocked:
                blocked = True
                arrived.set()
                await release.wait()

        async with httpx.AsyncClient(trust_env=False, event_hooks={"request": [stall]}) as http:
            monkeypatch.setattr(core, "client", lambda: http)
            first = asyncio.create_task(calls[active]())
            others = []
            try:
                await asyncio.wait_for(arrived.wait(), 3)
                if active == "save":
                    assert len(fixture_worker.seen) == 3 and len(manyfold.models) == 1
                others = [asyncio.create_task(app._logged(fn)(**args)) for fn, args in (
                    (sculta.sculta_process, {"file": "fixture.stl"}),
                    (sculta.sculta_inspect, {"file": "fixture.stl"}),
                    (models.models_save, {"name": NAME, "code": V1}),
                )]
                done, waiting = await asyncio.wait(others, timeout=0.2)
                assert reads == ([] if active == "save" else ["fixture.stl"])
                assert not waiting
                assert all(isinstance(task.exception(), core.ToolError) and "busy" in str(task.exception()) for task in done)
            finally:
                for task in others:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*others, return_exceptions=True)
                release.set()
                await asyncio.wait_for(first, 3)
            assert "Saved" in await calls["process"]()

    asyncio.run(go())
    busy = [json.loads(line)["run"] for line in capsys.readouterr().out.splitlines() if line.startswith('{"event": "lab-mcp"')]
    assert len(busy) == 3 and all(run["failure_kind"] == "busy" and not run.get("requests") for run in busy)
