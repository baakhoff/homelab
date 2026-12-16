"""The geometry tools against a pretend geometry worker on a real loopback socket.

The pretend worker speaks internal protocol v1 of the geometry service:
POST /v1/jobs, GET /v1/jobs/{id}, GET /v1/jobs/{id}/result and
POST /v1/jobs/{id}/cancel, JSON answers with id, state and operation, a
report and base64 files on a finished job, and a short `error` code on a
refusal. It keeps its jobs in memory and changes their state only when a
test says so. Failures the socket cannot stage (a worker that is down or
hangs) use an httpx mock instead.

Run from images/lab-mcp:  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. uv run --no-project --python 3.13 --with-requirements requirements.txt --with pytest --with reportlab pytest -q -p no:cacheprovider tests/test_geometry.py
"""

import asyncio
import base64
import hashlib
import inspect
import json
import os
import re
import secrets
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from lab_mcp import core, geometry, sculta, tools
from lab_mcp.app import PRIVATE_TOOLS, PROJECTED_TOOLS, _logged

CONTROLS = ["geometry_submit", "geometry_status", "geometry_result", "geometry_cancel"]
MESH = ["geometry_inspect", "geometry_measure", "geometry_clearance", "geometry_collision", "geometry_assembly",
        "geometry_thickness", "geometry_printability", "geometry_compare", "geometry_reference"]
CAD = ["cad_evaluate", "cad_import", "cad_inspect", "cad_parameters", "cad_section", "cad_export"]
ART = ["blender_build", "blender_inspect", "blender_render", "blender_multiview", "blender_turntable", "blender_export"]
OPERATIONS = MESH + CAD + ART
# The minimal examples internal protocol v1 names; each tool's description shows its own.
CONTRACT_EXAMPLES = {
    "geometry_inspect": (["part.stl"], {}),
    "cad_inspect": (["part.step"], {}),
    "cad_export": ([], {"recipe": [{"op": "box", "size": [10, 20, 3]}], "formats": ["step", "stl", "3mf"]}),
    "blender_render": ([], {"objects": [{"type": "box", "size": [10, 20, 3]}], "resolution": 128, "samples": 1}),
}
# Where an engine's own page (images/geometry/{mesh,cad,art}.md) needs more than an empty or a
# plain recipe/scene: a collision needs its motion, a parameters check named parameters, a section
# a cut through the solid rather than at its face, and the renders their small minimal sizes.
_BOX = {"type": "box", "size": [10, 20, 3]}
ENGINE_EXAMPLES = {
    "geometry_collision": (["fixed.stl", "moving.stl"], {"motion": {"type": "translate", "vector": [0, 0, -10]}}),
    "geometry_reference": (["part.stl", "reference.stl"], {}),
    "cad_parameters": ([], {"parameters": {"width": 10}, "recipe": [{"op": "box", "size": [{"param": "width"}, 20, 3]}]}),
    "cad_section": ([], {"recipe": [{"op": "box", "size": [10, 20, 3]}], "axis": "z", "offset": 1}),
    "blender_multiview": ([], {"objects": [_BOX], "views": ["front"], "samples": 1}),
    "blender_turntable": ([], {"objects": [_BOX], "frames": 4, "resolution": 64, "samples": 1}),
}
EXAMPLES = {**CONTRACT_EXAMPLES, **ENGINE_EXAMPLES}
STL = b"solid cube\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 1 0 0\nvertex 0 1 0\nendloop\nendfacet\nendsolid cube\n"
ROOT = Path(__file__).resolve().parents[1]


def run(coro):
    return asyncio.run(coro)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- the pretend worker ---------------------------------------------------------


class Worker(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.jobs: dict[str, dict] = {}
        self.replies: list = []  # forced answers, (status, body) or callables, used first
        self.seen: list[dict] = []

    def finish(self, job_id: str, state: str = "succeeded", report=None, files=None, error=None) -> None:
        job = self.jobs[job_id]
        job["state"] = state
        job["report"] = {"faces": 12, "watertight": True} if report is None else report
        job["files"] = {} if files is None else files
        if error:
            job["error"] = error

    def only_job(self) -> str:
        job_id, = self.jobs
        return job_id


def info(job: dict) -> dict:
    shown = {"id": job["id"], "state": job["state"], "operation": job["operation"]}
    if job.get("error"):
        shown["error"] = job["error"]
    return shown


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 5

    def log_message(self, *args):  # quiet
        pass

    def _answer(self, status: int, body, headers: dict | None = None) -> None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def _handle(self):
        worker: Worker = self.server  # type: ignore[assignment]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        worker.seen.append({"method": self.command, "path": self.path, "length": length, "raw": raw,
                            "headers": {k.lower(): v for k, v in self.headers.items()}})
        if worker.replies:
            reply = worker.replies.pop(0)
            return self._answer(*(reply(worker) if callable(reply) else reply))
        parts = self.path.split("/")
        if self.command == "POST" and self.path == "/v1/jobs":
            payload = json.loads(raw)
            job_id = secrets.token_hex(16)
            worker.jobs[job_id] = {"id": job_id, "state": "running", "operation": payload["operation"], "payload": payload}
            return self._answer(202, info(worker.jobs[job_id]))
        if len(parts) >= 4 and parts[:3] == ["", "v1", "jobs"] and parts[3] in worker.jobs:
            job = worker.jobs[parts[3]]
            if self.command == "GET" and len(parts) == 4:
                return self._answer(200, info(job))
            if self.command == "GET" and parts[4:] == ["result"]:
                shown = info(job)
                if job["state"] == "succeeded":
                    shown["report"] = job["report"]
                    shown["files"] = {name: b64(data) for name, data in job["files"].items()}
                return self._answer(200, shown)
            if self.command == "POST" and parts[4:] == ["cancel"]:
                if job["state"] == "running":
                    job["state"] = "cancelled"
                return self._answer(200, info(job))
        return self._answer(404, {"error": "not_found"})

    do_GET = _handle
    do_POST = _handle


@pytest.fixture
def worker(tmp_path, monkeypatch):
    server = Worker()
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    monkeypatch.setattr(core, "WORK", tmp_path)
    monkeypatch.setattr(geometry, "WORKER_URL", f"http://127.0.0.1:{server.server_address[1]}")
    core.set_client(httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5)))
    yield server
    core.set_client(None)
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def workspace(tmp_path) -> list[str]:
    return sorted(p.name for p in tmp_path.iterdir())


def answer(text: str) -> dict:
    return json.loads(text)


def submitted(worker: Worker) -> dict:
    seen, = [s for s in worker.seen if s["method"] == "POST" and s["path"] == "/v1/jobs"]
    return seen


def finished_job(worker, tmp_path, files=None, report=None, operation="cad_export") -> str:
    job = answer(run(geometry.geometry_submit(operation=operation, params={})))
    worker.finish(job["id"], files=files, report=report)
    return job["id"]


# --- registration, gate and discovery ----------------------------------------------


def test_the_tools_are_the_job_controls_then_one_per_contract_operation():
    names = [fn.__name__ for fn in geometry.GEOMETRY_TOOLS]
    assert names == CONTROLS + OPERATIONS
    assert geometry.TOOL_NAMES == frozenset(names) and len(names) == 25
    assert tuple(geometry.OPERATIONS) == tuple(OPERATIONS)
    assert all(inspect.iscoroutinefunction(fn) for fn in geometry.GEOMETRY_TOOLS)


def test_every_geometry_tool_is_logged_privately_and_projected_for_the_warehouse():
    assert geometry.TOOL_NAMES <= PRIVATE_TOOLS
    assert geometry.TOOL_NAMES <= PROJECTED_TOOLS


# Builds the real app in a fresh interpreter and prints the tools its MCP server lists, in order.
_LIST_SERVED = """
import asyncio
from lab_mcp import app
made = []
class Recording(app.MCPServer):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        made.append(self)
app.MCPServer = Recording
app.build_app()
print("\\n".join(tool.name for tool in asyncio.run(made[0].list_tools())))
"""


def registered(env_value: str | None, work: Path) -> list[str]:
    env = {key: value for key, value in os.environ.items() if key != "GEOMETRY_WORKER_URL"}
    env.update(PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1", WORK_DIR=str(work), MCP_TOKEN="t" * 32)
    if env_value is not None:
        env["GEOMETRY_WORKER_URL"] = env_value
    out = subprocess.run([sys.executable, "-c", _LIST_SERVED], cwd=ROOT, env=env, capture_output=True, text=True,
                         timeout=60, check=True)
    return out.stdout.split()


@pytest.mark.parametrize("value", [None, "", "   "])
def test_an_absent_or_empty_worker_url_registers_no_geometry_tool(value, tmp_path):
    names = registered(value, tmp_path)
    assert not set(names) & geometry.TOOL_NAMES
    assert names[-6:] == [fn.__name__ for fn in sculta.SCULTA_TOOLS]


def test_a_worker_url_registers_each_geometry_tool_once_after_sculta(tmp_path):
    names = registered("http://geometry.geometry.svc.cluster.local", tmp_path)
    assert names[-25:] == CONTROLS + OPERATIONS
    assert names[-31:-25] == [fn.__name__ for fn in sculta.SCULTA_TOOLS]
    assert len(names) == len(set(names))


@pytest.mark.parametrize("tool", [geometry.geometry_inspect, geometry.cad_export])
def test_a_direct_call_without_a_worker_url_says_geometry_is_not_set_up(tool, monkeypatch, capsys):
    monkeypatch.setattr(geometry, "WORKER_URL", "")
    with pytest.raises(core.ToolError, match="not set up"):
        run(_logged(tool)(params={}))
    line = json.loads(capsys.readouterr().out)
    assert line["run"]["failure_kind"] == "disabled" and "requests" not in line["run"]


def test_a_worker_url_that_is_not_plain_http_is_refused(monkeypatch):
    monkeypatch.setattr(geometry, "WORKER_URL", "file:///etc")
    with pytest.raises(core.ToolError, match="not set up"):
        run(geometry.geometry_status(id="0" * 32))


def test_lab_services_names_the_geometry_tools_only_when_set_up(monkeypatch):
    monkeypatch.setattr(geometry, "WORKER_URL", "")
    assert "geometry_submit" not in run(tools.lab_services())
    monkeypatch.setattr(geometry, "WORKER_URL", "http://geometry.geometry.svc.cluster.local")
    text = run(tools.lab_services())
    for name in CONTROLS + ["geometry_inspect", "cad_export", "blender_render"]:
        assert name in text
    assert "mm" in text


def test_the_server_publishes_each_tool_with_its_typed_inputs_and_example():
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("lab")
    for fn in geometry.GEOMETRY_TOOLS:
        server.tool(structured_output=False)(_logged(fn))

    async def check():
        published = {tool.name: tool for tool in await server.list_tools()}
        assert sorted(published) == sorted(CONTROLS + OPERATIONS)
        for name in OPERATIONS:
            schema = published[name].input_schema
            assert list(schema["properties"]) == ["params", "files"] and "required" not in schema, name
            assert {"type": "object"} in [{"type": t["type"]} for t in schema["properties"]["params"]["anyOf"]], name
            assert any(t.get("type") == "array" and t["items"] == {"type": "string"}
                       for t in schema["properties"]["files"]["anyOf"]), name
            fn = getattr(geometry, name)
            assert published[name].description == inspect.getdoc(fn)
            assert f"Example: {name}(" in published[name].description, name
        submit = published["geometry_submit"].input_schema
        assert list(submit["properties"]) == ["operation", "params", "files"] and submit["required"] == ["operation"]
        assert submit["properties"]["operation"]["enum"] == OPERATIONS
        for name in ("geometry_status", "geometry_result", "geometry_cancel"):
            schema = published[name].input_schema
            assert list(schema["properties"]) == ["id"] and schema["required"] == ["id"], name

    run(check())


@pytest.mark.parametrize("name", sorted(EXAMPLES))
def test_the_contract_examples_are_in_the_descriptions_word_for_word(name):
    doc = inspect.getdoc(getattr(geometry, name))
    found = re.search(rf"Example: {name}\(files=(\[.*?\]), params=(\{{.*\}})\)", doc)
    assert found, doc
    assert (json.loads(found[1]), json.loads(found[2])) == EXAMPLES[name]


@pytest.mark.parametrize("name, words", [
    ("geometry_collision", ["the fixed mesh, then the moving one", "params.motion is required", "translate", "rotate"]),
    ("geometry_reference", ["the mesh, then the reference", "PNG or JPEG image or a second mesh", "params.view",
                            "silhouette.png and overlay.png"]),
    ("geometry_measure", ["params.sections", "{axis, at}", "params.points"]),
    ("cad_import", [".step or .stp", "Writes no files"]),
    ("cad_parameters", ["params.parameters", '{"param": name}']),
    ("cad_section", ["params.axis", "params.offset"]),
    ("blender_multiview", ["params.views", "params.modes"]),
])
def test_the_descriptions_name_what_the_engines_need(name, words):
    doc = inspect.getdoc(getattr(geometry, name)) or ""
    for word in words:
        assert word in doc, (name, word)
    assert "Check whether two meshes" not in doc and "other cad_* operations can modify" not in doc


def test_the_collision_description_promises_only_what_sampled_poses_show():
    """The engine samples poses: clear is not certified_clear, and a first contact
    is proven first only when no earlier interval is left uncertain."""
    doc = inspect.getdoc(geometry.geometry_collision) or ""
    for word in ("sampled poses", "clear means", "certified_clear", "uncertain_intervals", "proven_first"):
        assert word in doc, word
    assert "and find the first contact" not in doc


@pytest.mark.parametrize("name, words", [
    ("geometry_clearance", ["indeterminate", "not a fit and never passes", "params.min_gap_mm",
                            "no failed independent gap check"]),
    ("geometry_assembly", ["indeterminate on its own", "below_min_gap", "is null, not false"]),
    ("geometry_compare", ["identical is true only when verified", "null (unknown)",
                          "sampled agreement alone is not verified identity"]),
])
def test_the_pair_and_compare_descriptions_keep_unknown_apart_from_a_pass(name, words):
    """An undecided pair is not a fit, and agreeing samples are not proven identity."""
    doc = inspect.getdoc(getattr(geometry, name)) or ""
    for word in words:
        assert word in doc, (name, word)


def test_an_operation_tool_works_over_mcp_and_refuses_untyped_inputs(worker, tmp_path):
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError as SdkToolError

    (tmp_path / "part.stl").write_bytes(STL)
    server = MCPServer("lab")
    for fn in geometry.GEOMETRY_TOOLS:
        server.tool(structured_output=False)(_logged(fn))

    async def go():
        result = await server.call_tool("geometry_inspect", {"files": ["part.stl"], "params": {}})
        job = answer(result.content[0].text)
        assert job["state"] == "running" and job["operation"] == "geometry_inspect"
        with pytest.raises(SdkToolError):
            await server.call_tool("geometry_inspect", {"files": "part.stl"})
        with pytest.raises(SdkToolError):
            await server.call_tool("geometry_submit", {"operation": "sculta_eval"})

    run(go())
    assert len(worker.jobs) == 1


# --- starting a job ------------------------------------------------------------------


def test_an_operation_sends_one_job_with_the_files_in_base64_and_a_content_length(worker, tmp_path):
    (tmp_path / "part.stl").write_bytes(STL)
    job = answer(run(geometry.geometry_inspect(files=["part.stl"], params={})))
    seen = submitted(worker)
    assert seen["headers"]["content-type"] == "application/json"
    assert seen["length"] == len(seen["raw"]) and "transfer-encoding" not in seen["headers"]
    assert json.loads(seen["raw"]) == {"operation": "geometry_inspect", "params": {}, "files": {"part.stl": b64(STL)}}
    assert re.fullmatch(r"[0-9a-f]{32}", job["id"]) and job["id"] == worker.only_job()
    assert job["state"] == "running" and job["operation"] == "geometry_inspect"
    assert "geometry_status" in job["next"] and "geometry_result" in job["next"]
    assert workspace(tmp_path) == ["part.stl"]


def test_files_keep_the_order_given_and_params_are_sent_unchanged(worker, tmp_path):
    (tmp_path / "b.stl").write_bytes(b"second")
    (tmp_path / "a.stl").write_bytes(b"first")
    params = {"pairs": [["b.stl", "a.stl"]], "limit": 0.5, "nested": {"flag": True, "none": None}}
    run(geometry.geometry_clearance(files=["b.stl", "a.stl"], params=params))
    sent = json.loads(submitted(worker)["raw"])
    assert list(sent["files"]) == ["b.stl", "a.stl"]
    assert sent["params"] == params and sent["operation"] == "geometry_clearance"


@pytest.mark.parametrize("name", sorted(EXAMPLES))
def test_each_contract_example_is_sent_as_written(worker, tmp_path, name):
    files, params = EXAMPLES[name]
    for file in files:
        (tmp_path / file).write_bytes(STL)
    run(getattr(geometry, name)(files=files, params=params))
    sent = json.loads(submitted(worker)["raw"])
    assert sent == {"operation": name, "params": params, "files": {f: b64(STL) for f in files}}


def test_submit_is_the_same_job_by_operation_name(worker):
    params = CONTRACT_EXAMPLES["cad_export"][1]
    job = answer(run(geometry.geometry_submit(operation="cad_export", params=params)))
    assert job["operation"] == "cad_export"
    assert json.loads(submitted(worker)["raw"]) == {"operation": "cad_export", "params": params, "files": {}}


@pytest.mark.parametrize("operation", ["", "geometry_submit", "sculta_eval", "../v1/jobs", "Geometry_Inspect", "rm -rf /"])
def test_submit_refuses_an_operation_outside_the_contract_before_asking(worker, operation):
    with pytest.raises(core.ToolError, match="operation must be one of"):
        run(geometry.geometry_submit(operation=operation))
    assert worker.seen == []


@pytest.mark.parametrize("name", ["my part.stl", "../part.stl", ".hidden.stl", "-x.stl", "a..b.stl", "ü.stl", "a" * 121,
                                  "dir/part.stl", ""])
def test_a_file_name_the_worker_cannot_take_is_refused_before_asking(worker, tmp_path, name):
    with pytest.raises(core.ToolError, match="letters, digits"):
        run(geometry.geometry_inspect(files=[name]))
    assert worker.seen == []


@pytest.mark.parametrize("files, message", [
    (["part.stl", "part.stl"], "more than once"),
    (["part.stl", "PART.stl"], "differ only in case"),
    (["missing.stl"], "no file named"),
])
def test_repeated_aliased_or_missing_files_are_refused_before_asking(worker, tmp_path, files, message):
    (tmp_path / "part.stl").write_bytes(STL)
    with pytest.raises(core.ToolError, match=message):
        run(geometry.geometry_inspect(files=files))
    assert worker.seen == []


def test_a_link_in_the_workspace_is_not_followed(worker, tmp_path):
    outside = tmp_path.parent / f"outside-{secrets.token_hex(4)}.stl"
    outside.write_bytes(STL)
    try:
        (tmp_path / "link.stl").symlink_to(outside)
        with pytest.raises(core.ToolError, match="not a plain file"):
            run(geometry.geometry_inspect(files=["link.stl"]))
    finally:
        outside.unlink()
    assert worker.seen == []


def test_more_files_than_the_worker_takes_are_refused(worker, tmp_path):
    names = [f"p{i}.stl" for i in range(17)]
    for name in names:
        (tmp_path / name).write_bytes(STL)
    with pytest.raises(core.ToolError, match="at most 16 files"):
        run(geometry.geometry_assembly(files=names))
    assert worker.seen == []


def test_files_over_the_total_input_limit_are_refused_unread(worker, tmp_path, monkeypatch):
    monkeypatch.setattr(geometry, "MAX_INPUT_BYTES", 100)
    (tmp_path / "a.stl").write_bytes(b"x" * 60)
    (tmp_path / "b.stl").write_bytes(b"x" * 60)
    with pytest.raises(core.ToolError, match="100 bytes"):
        run(geometry.geometry_compare(files=["a.stl", "b.stl"]))
    assert worker.seen == []


@pytest.mark.parametrize("params, message", [
    ({"limit": float("nan")}, "finite JSON"),
    ({"limit": float("inf")}, "finite JSON"),
    ({"when": object()}, "finite JSON"),
    ("{}", "JSON object"),
    ([1, 2], "JSON object"),
])
def test_params_must_be_a_finite_json_object(worker, params, message):
    with pytest.raises(core.ToolError, match=message):
        run(geometry.cad_evaluate(params=params))
    assert worker.seen == []


def test_params_over_their_limit_are_refused(worker, monkeypatch):
    monkeypatch.setattr(geometry, "MAX_PARAMS_BYTES", 50)
    with pytest.raises(core.ToolError, match="params"):
        run(geometry.cad_evaluate(params={"recipe": "x" * 60}))
    assert worker.seen == []


def test_files_must_be_a_list_of_names(worker):
    with pytest.raises(core.ToolError, match="list of workspace file names"):
        run(geometry.geometry_inspect(files="part.stl"))
    assert worker.seen == []


def test_a_request_over_the_wire_limit_is_never_sent(worker, tmp_path, monkeypatch):
    monkeypatch.setattr(geometry, "MAX_REQUEST_BYTES", 200)
    (tmp_path / "part.stl").write_bytes(b"x" * 150)
    with pytest.raises(core.ToolError, match="request"):
        run(geometry.geometry_inspect(files=["part.stl"]))
    assert worker.seen == []


# --- following a job -------------------------------------------------------------------


def test_status_and_cancel_follow_the_job(worker):
    job = answer(run(geometry.blender_render(params=CONTRACT_EXAMPLES["blender_render"][1])))
    assert answer(run(geometry.geometry_status(id=job["id"])))["state"] == "running"
    cancelled = answer(run(geometry.geometry_cancel(id=job["id"])))
    assert cancelled == {**cancelled, "id": job["id"], "state": "cancelled", "operation": "blender_render"}
    cancel = worker.seen[-1]
    assert cancel["method"] == "POST" and cancel["path"] == f"/v1/jobs/{job['id']}/cancel" and json.loads(cancel["raw"]) == {}
    assert answer(run(geometry.geometry_status(id=job["id"])))["state"] == "cancelled"


@pytest.mark.parametrize("job_id", ["", "../v1/jobs", "A" * 32, "0" * 31, "0" * 33, "0" * 31 + "g", "0" * 32 + "\n"])
@pytest.mark.parametrize("tool", [geometry.geometry_status, geometry.geometry_result, geometry.geometry_cancel])
def test_a_malformed_job_id_is_refused_before_asking(worker, tool, job_id):
    with pytest.raises(core.ToolError, match="32 lowercase hex"):
        run(tool(id=job_id))
    assert worker.seen == []


@pytest.mark.parametrize("tool", [geometry.geometry_status, geometry.geometry_result, geometry.geometry_cancel])
def test_an_unknown_or_expired_job_is_named_as_such(worker, tool):
    with pytest.raises(core.ToolError, match="no job with that id"):
        run(tool(id="0" * 32))


def test_a_failed_job_reports_its_safe_code_and_writes_nothing(worker, tmp_path):
    job = answer(run(geometry.cad_evaluate(params={"recipe": []})))
    worker.finish(job["id"], state="failed", error="invalid_recipe")
    shown = answer(run(geometry.geometry_result(id=job["id"])))
    assert shown["state"] == "failed" and shown["error"] == "invalid_recipe" and "files" not in shown
    assert workspace(tmp_path) == []


def test_a_running_job_has_no_result_yet(worker, tmp_path):
    job = answer(run(geometry.cad_evaluate(params={})))
    shown = answer(run(geometry.geometry_result(id=job["id"])))
    assert shown["state"] == "running" and "files" not in shown and "geometry_status" in shown["next"]
    assert workspace(tmp_path) == []


# --- results ---------------------------------------------------------------------------


def test_a_result_saves_each_file_under_a_job_name_with_its_sha256(worker, tmp_path):
    made = {"part.step": b"ISO-10303-21;\n", "part.stl": STL, "part.3mf": b"PK\x03\x04three"}
    job_id = finished_job(worker, tmp_path, files=made, report={"volume": 600.0, "formats": ["step", "stl", "3mf"]})
    shown = answer(run(geometry.geometry_result(id=job_id)))
    assert shown["state"] == "succeeded" and shown["report"] == {"volume": 600.0, "formats": ["step", "stl", "3mf"]}
    assert [f["from"] for f in shown["files"]] == list(made)  # the worker's order
    for entry in shown["files"]:
        data = made[entry["from"]]
        assert entry["name"] == f"geo-{job_id[:12]}-{entry['from']}"
        assert (tmp_path / entry["name"]).read_bytes() == data
        assert entry["bytes"] == len(data) and entry["sha256"] == sha(data) and entry["saved"] == "new"
        assert entry["url"] == f"{core.PUBLIC_URL}/files/{entry['name']}"
        assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}", entry["name"])  # can go back to the worker
    assert sorted(workspace(tmp_path)) == sorted(f"geo-{job_id[:12]}-{name}" for name in made)


def test_a_saved_result_goes_back_to_the_worker_by_its_new_name(worker, tmp_path):
    job_id = finished_job(worker, tmp_path, files={"part.stl": STL})
    entry, = answer(run(geometry.geometry_result(id=job_id)))["files"]
    run(geometry.geometry_inspect(files=[entry["name"]]))
    sent = json.loads(worker.seen[-1]["raw"])
    assert sent == {"operation": "geometry_inspect", "params": {}, "files": {entry["name"]: b64(STL)}}


def test_asking_again_finds_the_same_files_instead_of_writing_copies(worker, tmp_path):
    job_id = finished_job(worker, tmp_path, files={"part.stl": STL})
    first = answer(run(geometry.geometry_result(id=job_id)))
    path = tmp_path / first["files"][0]["name"]
    before = path.stat()
    second = answer(run(geometry.geometry_result(id=job_id)))
    assert [(f["name"], f["sha256"]) for f in second["files"]] == [(f["name"], f["sha256"]) for f in first["files"]]
    assert second["files"][0]["saved"] == "already in the workspace"
    assert path.stat().st_ino == before.st_ino and path.stat().st_mtime_ns == before.st_mtime_ns
    assert workspace(tmp_path) == [path.name]


def test_a_different_file_in_the_way_is_never_replaced(worker, tmp_path):
    job_id = finished_job(worker, tmp_path, files={"part.stl": STL})
    theirs = tmp_path / f"geo-{job_id[:12]}-part.stl"
    theirs.write_bytes(b"someone else's file")
    first = answer(run(geometry.geometry_result(id=job_id)))
    assert theirs.read_bytes() == b"someone else's file"
    name = first["files"][0]["name"]
    assert name != theirs.name and re.fullmatch(rf"geo-{job_id[:12]}\.[0-9a-f]{{6}}-part\.stl", name)
    assert (tmp_path / name).read_bytes() == STL and first["files"][0]["sha256"] == sha(STL)
    second = answer(run(geometry.geometry_result(id=job_id)))
    assert second["files"][0]["name"] == name and second["files"][0]["saved"] == "already in the workspace"
    assert len(workspace(tmp_path)) == 2


def test_a_long_worker_name_is_shortened_to_one_the_worker_takes_back(worker, tmp_path):
    long = "a" * 110 + ".stl"
    job_id = finished_job(worker, tmp_path, files={long: STL})
    entry, = answer(run(geometry.geometry_result(id=job_id)))["files"]
    assert len(entry["name"]) <= 120 and entry["name"].startswith(f"geo-{job_id[:12]}-") and entry["name"].endswith(".stl")
    assert entry["from"] == long and (tmp_path / entry["name"]).read_bytes() == STL


def test_a_large_report_is_saved_as_a_file_instead_of_shown(worker, tmp_path, monkeypatch):
    monkeypatch.setattr(geometry, "INLINE_REPORT_CHARS", 100)
    report = {"rows": list(range(100))}
    job_id = finished_job(worker, tmp_path, report=report)
    shown = answer(run(geometry.geometry_result(id=job_id)))
    assert "report" not in shown
    saved = shown["report_file"]
    assert saved["name"] == f"geo-{job_id[:12]}.report.json"
    assert json.loads((tmp_path / saved["name"]).read_text()) == report and saved["sha256"] == sha((tmp_path / saved["name"]).read_bytes())
    again = answer(run(geometry.geometry_result(id=job_id)))
    assert again["report_file"]["name"] == saved["name"] and len(workspace(tmp_path)) == 1


def result_answer(job_id: str, **changes) -> tuple[int, dict]:
    body = {"id": job_id, "state": "succeeded", "operation": "cad_export", "report": {}, "files": {"part.stl": b64(STL)}}
    body.update(changes)
    return 200, body


@pytest.mark.parametrize("changes, message", [
    ({"files": {"../evil.stl": b64(STL)}}, "unsafe file name"),
    ({"files": {"a/b.stl": b64(STL)}}, "unsafe file name"),
    ({"files": {".x": b64(STL)}}, "unsafe file name"),
    ({"files": {"a" * 121: b64(STL)}}, "unsafe file name"),
    ({"files": {"Part.stl": b64(STL), "part.stl": b64(STL)}}, "unsafe file name"),
    ({"files": {"part.stl": "not base64!"}}, "not base64"),
    ({"files": {"part.stl": 12}}, "not base64"),
    ({"files": ["part.stl"]}, "files"),
    ({"report": ["not", "a", "dict"]}, "report"),
    ({"state": "done"}, "unexpected answer"),
    ({"operation": "sculta_eval"}, "unexpected answer"),
    ({"id": "f" * 32}, "unexpected answer"),
])
def test_a_result_that_breaks_the_protocol_writes_nothing(worker, tmp_path, changes, message):
    job_id = finished_job(worker, tmp_path)
    worker.replies.append(result_answer(job_id, **changes))
    with pytest.raises(core.ToolError, match=message):
        run(geometry.geometry_result(id=job_id))
    assert workspace(tmp_path) == []


@pytest.mark.parametrize("raw", [b'{"id": NaN}', b"[1e999]", b"not json", b'{"state": Infinity}'])
def test_an_answer_that_is_not_finite_json_is_refused(worker, tmp_path, raw):
    job_id = finished_job(worker, tmp_path)
    worker.replies.append((200, raw))
    with pytest.raises(core.ToolError, match="unexpected answer"):
        run(geometry.geometry_result(id=job_id))
    assert workspace(tmp_path) == []


@pytest.mark.parametrize("limit, files, message", [
    ("MAX_OUTPUT_FILES", {"a.stl": b"1", "b.stl": b"2", "c.stl": b"3"}, "more than 2 files"),
    ("MAX_OUTPUT_BYTES", {"a.stl": b"1" * 40, "b.stl": b"2" * 40}, "larger than"),
    ("MAX_REPORT_BYTES", {}, "report"),
    ("MAX_RESPONSE_BYTES", {"a.stl": b"1" * 400}, "larger than"),
])
def test_a_result_over_a_limit_writes_nothing(worker, tmp_path, monkeypatch, limit, files, message):
    monkeypatch.setattr(geometry, limit, {"MAX_OUTPUT_FILES": 2, "MAX_OUTPUT_BYTES": 64, "MAX_REPORT_BYTES": 10,
                                          "MAX_RESPONSE_BYTES": 300}[limit])
    job_id = finished_job(worker, tmp_path, files=files, report={"text": "x" * 20})
    with pytest.raises(core.ToolError, match=message):
        run(geometry.geometry_result(id=job_id))
    assert workspace(tmp_path) == []


def test_one_large_transfer_at_a_time_in_this_process(worker, tmp_path):
    job_id = finished_job(worker, tmp_path, files={"part.stl": STL})
    assert sculta._HEAVY.acquire(blocking=False)
    try:
        with pytest.raises(core.ToolError, match="busy"):
            run(geometry.geometry_result(id=job_id))
    finally:
        sculta._HEAVY.release()
    assert workspace(tmp_path) == []
    assert answer(run(geometry.geometry_result(id=job_id)))["files"][0]["saved"] == "new"


# --- worker failures -------------------------------------------------------------------


@pytest.mark.parametrize("status, body, message", [
    (409, {"error": "busy"}, "receiving another submission or running another job"),
    (503, {"error": "admission"}, "no room"),
    (400, {"error": "invalid_params"}, "refused the job: invalid_params"),
    (413, {"error": "too_large"}, "too large"),
    (500, {"error": "internal"}, "HTTP 500"),
    (307, {}, "HTTP 307"),
])
def test_each_worker_refusal_is_named(worker, status, body, message):
    worker.replies.append((status, body, {"Location": "http://127.0.0.1:9/elsewhere"} if status == 307 else None))
    with pytest.raises(core.ToolError, match=message):
        run(geometry.cad_evaluate(params={}))
    assert len(worker.seen) == 1  # no redirect followed, no retry


@pytest.mark.parametrize("body", [
    {"id": "a" * 32, "state": "running", "operation": "blender_render"},
    {"id": "A" * 32, "state": "running", "operation": "cad_evaluate"},
    {"id": "a" * 32, "state": "queued", "operation": "cad_evaluate"},
    ["a" * 32, "running"],
])
def test_a_started_job_must_be_the_one_asked_for(worker, body):
    worker.replies.append((202, body))
    with pytest.raises(core.ToolError, match="unexpected answer"):
        run(geometry.cad_evaluate(params={}))


def test_an_error_text_that_is_not_a_short_code_is_not_repeated(worker, capsys):
    worker.replies.append((400, {"error": "cannot read /work/Secret Model.stl: token sk-live-123"}))
    with pytest.raises(core.ToolError) as caught:
        run(_logged(geometry.cad_evaluate)(params={}))
    assert "Secret" not in str(caught.value) and "sk-live" not in str(caught.value)
    line = json.loads(capsys.readouterr().out)
    assert "worker_error" not in line["run"] and "Secret" not in json.dumps(line)


def test_a_worker_that_is_down_is_named_without_the_raw_error(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "WORK", tmp_path)

    async def go():
        async def refuse(request):
            raise httpx.ConnectError("[Errno 111] Connection refused to 10.0.0.9", request=request)

        async with httpx.AsyncClient(transport=httpx.MockTransport(refuse)) as http:
            monkeypatch.setattr(core, "client", lambda: http)
            monkeypatch.setattr(geometry, "WORKER_URL", "http://geometry.test")
            with pytest.raises(core.ToolError, match="cannot reach the geometry worker") as caught:
                await geometry.geometry_status(id="0" * 32)
            assert "10.0.0.9" not in str(caught.value)

    run(go())


def test_a_worker_that_hangs_is_cut_off(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(core, "WORK", tmp_path)

    async def go():
        async def slow(request):
            await asyncio.sleep(5)

        async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as http:
            monkeypatch.setattr(core, "client", lambda: http)
            monkeypatch.setattr(geometry, "WORKER_URL", "http://geometry.test")
            monkeypatch.setattr(geometry, "STATUS_TIMEOUT", 0.05)
            with pytest.raises(core.ToolError, match="did not answer in time"):
                await _logged(geometry.geometry_status)(id="0" * 32)

    run(go())
    assert json.loads(capsys.readouterr().out)["run"]["failure_kind"] == "timeout"


# --- what reaches the log ----------------------------------------------------------------


SECRETS = ("Secret Bracket", "secret-part", "sk-live-123", "home-address")


def test_a_logged_submit_keeps_counts_and_sizes_only(worker, tmp_path, capsys):
    (tmp_path / "secret-part.stl").write_bytes(STL)
    params = {"label": "Secret Bracket", "note": "sk-live-123 home-address"}
    job = answer(run(_logged(geometry.geometry_inspect)(files=["secret-part.stl"], params=params)))
    output = capsys.readouterr().out
    line = json.loads(output)
    assert not any(secret in output for secret in SECRETS) and job["id"] not in output
    assert line["tool"] == "geometry_inspect" and line["ok"] is True
    assert line["args"] == {"files": "<1 items>", "params": "<2 items>"}
    run_facts = line["run"]
    assert re.fullmatch(r"[0-9a-f]{16}", run_facts.pop("run_id"))
    assert run_facts.pop("job_ref") == hashlib.sha256(job["id"].encode()).hexdigest()[:16]
    sent = submitted(worker)
    assert run_facts == {
        "operation": "geometry_inspect", "state": "running", "input_files": 1, "input_bytes": len(STL),
        "params_bytes": len(json.dumps(params, ensure_ascii=False, separators=(",", ":")).encode()),
        "request_bytes": sent["length"], "requests": 1, "worker_status": 202,
    }


def test_a_logged_result_keeps_counts_and_sizes_only(worker, tmp_path, capsys):
    made = {"secret-part.stl": STL, "render.png": b"\x89PNG\r\n\x1a\nxx"}
    job_id = finished_job(worker, tmp_path, files=made, report={"label": "Secret Bracket"})
    capsys.readouterr()
    run(_logged(geometry.geometry_result)(id=job_id))
    run(_logged(geometry.geometry_result)(id=job_id))
    output = capsys.readouterr().out
    first, second = (json.loads(line) for line in output.splitlines())
    assert not any(secret in output for secret in SECRETS) and job_id not in output and sha(STL) not in output
    assert first["args"] == {"id": "<32 chars>"}
    for line in (first, second):
        facts = line["run"]
        assert facts["operation"] == "cad_export" and facts["state"] == "succeeded" and facts["worker_status"] == 200
        assert facts["output_files"] == 2 and facts["output_bytes"] == sum(map(len, made.values()))
        assert facts["report_bytes"] == len(json.dumps({"label": "Secret Bracket"}, ensure_ascii=False, separators=(",", ":")).encode())
    assert (first["run"]["saved_files"], first["run"]["reused_files"]) == (2, 0)
    assert (second["run"]["saved_files"], second["run"]["reused_files"]) == (0, 2)
    assert first["run"]["run_id"] != second["run"]["run_id"]


def test_a_logged_refusal_keeps_the_safe_code_and_kind(worker, capsys):
    worker.replies.append((400, {"error": "invalid_params"}))
    with pytest.raises(core.ToolError):
        run(_logged(geometry.blender_render)(params={"objects": [{"type": "Secret Bracket"}]}))
    line = json.loads(capsys.readouterr().out)
    assert line["error"] == "ToolError" and "Secret" not in json.dumps(line)
    assert line["run"]["failure_kind"] == "rejected" and line["run"]["worker_error"] == "invalid_params"
    assert line["run"]["worker_status"] == 400 and line["run"]["operation"] == "blender_render"


def test_run_facts_are_not_kept_outside_a_logged_call(worker):
    run(geometry.cad_evaluate(params={}))
    assert sculta.RUN.get() is None
