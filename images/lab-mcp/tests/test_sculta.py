"""The Sculta tools against a pretend worker on a real loopback socket.

The pretend worker answers in the shape of forma-server v0.4.6
(crates/forma-server/src/main.rs at that tag): the same routes, JSON
fields, content types and X-Forma-* headers, the 16 MiB body cap and the
refusal of chunked bodies. Failures the socket cannot stage (a worker that
is down) use an httpx mock instead.

Run from images/lab-mcp:  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. uv run --no-project --python 3.13 --with-requirements requirements.txt --with pytest --with reportlab pytest -q -p no:cacheprovider
"""

import asyncio
import base64
import io
import json
import math
import re
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from lab_mcp import core, geometry, knowledge, sculta, tools
from lab_mcp.app import PRIVATE_TOOLS, PROJECTED_TOOLS, _logged

SIX = ["sculta_eval", "sculta_preview", "sculta_export", "sculta_process", "sculta_inspect", "sculta_spec"]
WORKER_MAX_BODY = 16 * 1024 * 1024
CODE = 'body = box(40, 20, 10)\n'


def run(coro):
    return asyncio.run(coro)


# --- the pretend worker ---------------------------------------------------------


def invariants(size=(40.0, 20.0, 10.0), verts=8, faces=6, tris=12, watertight=True, nm=0, boundary=0):
    sx, sy, sz = size
    return {
        "verts": verts, "edges": 12, "faces": faces, "tris": tris, "euler": 2, "genus": 0,
        "watertight": watertight, "consistent_winding": watertight, "non_manifold_edges": nm,
        "non_manifold_verts": 0, "boundary_edges": boundary, "degenerate_faces": 0, "nan_verts": 0,
        "components": 1, "signed_volume": sx * sy * sz, "volume": sx * sy * sz,
        "surface_area": 2 * (sx * sy + sy * sz + sx * sz),
        "bbox_min": [-sx / 2, -sy / 2, -sz / 2], "bbox_max": [sx / 2, sy / 2, sz / 2], "size": [sx, sy, sz], "tags": {},
    }


def observation(parts=None, unit="mm", ok=True, warnings=(), insts=0):
    """/v1/eval with format=json, as Scene::observe words it."""
    parts = {"body": invariants()} if parts is None else parts
    head = f"{'OK' if ok else 'ERR'} [0.42ms] parts={len(parts)}"
    if insts:
        head += f" insts={insts}"
    if unit != "m":
        head += f" unit={unit}"
    lines = [head] + [
        f"- {name}: V={inv['verts']} F={inv['faces']} WT={'ok' if inv['watertight'] else 'BAD'} NM={inv['non_manifold_edges']} "
        f"B={inv['boundary_edges']} g=0 vol={inv['volume']:.3f} size=[{inv['size'][0]:.2f},{inv['size'][1]:.2f},{inv['size'][2]:.2f}]"
        for name, inv in parts.items()
    ]
    if warnings:
        lines.append("WARN: " + " | ".join(warnings))
    body = {"ok": ok, "elapsed_ms": 0.42, "text": "\n".join(lines), "parts": parts, "diff": "", "warnings": list(warnings)}
    return 200, "application/json; charset=utf-8", {"X-Forma-Exec-Ms": "0.42"}, json.dumps(body).encode()


CONTENT_TYPES = {"glb": "model/gltf-binary", "obj": "text/plain; charset=utf-8", "stl": "model/stl", "3mf": "model/3mf",
                 "step": "application/step", "png": "image/png", "svg": "image/svg+xml"}


def threemf(unit="millimeter", verts=8, tris=12) -> bytes:
    model = (f'<?xml version="1.0" encoding="UTF-8"?><model unit="{unit}" xml:lang="en-US" '
             'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources><object id="1" type="model"><mesh><vertices>'
             + "".join(f'<vertex x="{i}.000000" y="0.000000" z="0.000000"/>' for i in range(verts))
             + "</vertices><triangles>" + "".join('<triangle v1="0" v2="1" v3="2"/>' for _ in range(tris))
             + '</triangles></mesh></object></resources><build><item objectid="1"/></build></model>')
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as archive:
        # Use ZipInfo's fixed timestamp: two fixture calls must match byte for byte.
        archive.writestr(zipfile.ZipInfo("[Content_Types].xml"), "<Types/>")
        archive.writestr(zipfile.ZipInfo("_rels/.rels"), "<Relationships/>")
        archive.writestr(zipfile.ZipInfo("3D/3dmodel.model"), model)
    return out.getvalue()


def png(width=512, height=512) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(out, "PNG")
    return out.getvalue()


SAMPLE = {"3mf": threemf, "png": png, "glb": lambda: b"glTF\x02\x00\x00\x00" + b"\x00" * 64,
          "stl": lambda: b"\x00" * 80 + (12).to_bytes(4, "little") + b"\x00" * 50 * 12,
          "obj": lambda: b"o forma_mesh\nv 0 0 0\n", "step": lambda: b"ISO-10303-21;\nHEADER;\nENDSEC;\n",
          "svg": lambda: b'<svg xmlns="http://www.w3.org/2000/svg"></svg>'}


def mesh_file(fmt, body=None, verts=8, faces=6, watertight=True, nm=0):
    """A binary answer from /v1/eval or /v1/process, with its X-Forma-* headers."""
    headers = {"X-Forma-Exec-Ms": "1.20", "X-Forma-Watertight": str(watertight).lower(), "X-Forma-NonManifold": str(nm),
               "X-Forma-Verts": str(verts), "X-Forma-Faces": str(faces)}
    return 200, CONTENT_TYPES[fmt], headers, SAMPLE[fmt]() if body is None else body


def refused(status, error):
    return status, "application/json; charset=utf-8", {}, json.dumps({"ok": False, "error": error}).encode()


class Worker(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.replies: list = []
        self.seen: list[dict] = []
        self.timeout = 5


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 5

    def log_message(self, *args):  # quiet
        pass

    def _answer(self, status, kind, headers, body):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True

    def _handle(self):
        worker: Worker = self.server  # type: ignore[assignment]
        if len(worker.seen) >= 20:
            return self._answer(*refused(503, "worker queue saturated"))
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            return self._answer(*refused(501, "chunked transfer-encoding not supported; send Content-Length"))
        length = int(self.headers.get("Content-Length") or 0)
        if length > WORKER_MAX_BODY:
            return self._answer(*refused(413, f"payload exceeds {WORKER_MAX_BODY} bytes"))
        raw = self.rfile.read(length) if length else b""
        target = urlsplit(self.path)
        worker.seen.append({
            "method": self.command, "path": target.path, "query": parse_qs(target.query),
            "headers": {k.lower(): v for k, v in self.headers.items()}, "length": length,
            "json": json.loads(raw) if raw else None,
        })
        if not worker.replies:
            return self._answer(*refused(404, f"unknown route {self.command} {self.path}"))
        reply = worker.replies.pop(0)
        self._answer(*(reply(worker.seen[-1]) if callable(reply) else reply))

    do_GET = _handle
    do_POST = _handle


@pytest.fixture
def worker(tmp_path, monkeypatch):
    server = Worker()
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    monkeypatch.setattr(core, "WORK", tmp_path)
    monkeypatch.setattr(sculta, "SCULTA_URL", f"http://127.0.0.1:{server.server_address[1]}")
    core.set_client(httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5)))
    yield server
    core.set_client(None)
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def files(tmp_path):
    return sorted(p.name for p in tmp_path.iterdir())


# --- registration and discovery -------------------------------------------------


def test_six_tools_are_exported_and_registered_last():
    assert [fn.__name__ for fn in sculta.SCULTA_TOOLS] == SIX
    assert [fn.__name__ for fn in tools.TOOLS[-6:]] == SIX
    assert set(SIX) <= PRIVATE_TOOLS
    assert {"models_search", "models_get", "models_save"} <= PRIVATE_TOOLS


# The six tools added in 0.2.1 (tests/test_release_tools.py calls them over MCP).
NEW = ["metrics_query", "notes_backlinks", "notes_archive", "files_inspect", "models_verify", "models_preview"]


PACKAGE = {"models_package_save", "models_package_verify"}


def test_private_tools_and_conditional_registration():
    always_private = {*SIX, "models_search", "models_get", "models_save", *NEW, *PACKAGE}
    assert PRIVATE_TOOLS == always_private | geometry.TOOL_NAMES | knowledge.TOOL_NAMES
    names = [fn.__name__ for fn in tools.TOOLS]
    # The geometry and knowledge groups each have a discovery gate.
    assert len(names) == len(set(names)) and always_private <= set(names)


def test_only_the_sculta_tools_models_save_and_the_geometry_tools_note_runs_for_the_warehouse():
    # pipelines/dbt/models/ods/sculta_runs.sql keeps the log lines of the first seven;
    # the geometry tools' run fields are in README.md ("What a geometry call logs").
    assert PROJECTED_TOOLS == {*SIX, "models_save", *geometry.TOOL_NAMES}


def test_lab_services_points_at_the_sculta_and_model_tools():
    text = run(tools.lab_services())
    for name in SIX + ["models_search", "models_get", "models_save"]:
        assert name in text
    assert "mm" in text


def test_the_server_publishes_the_six_with_their_arguments():
    from mcp.server.mcpserver import MCPServer

    server = MCPServer("lab")
    for fn in sculta.SCULTA_TOOLS:
        server.tool(structured_output=False)(_logged(fn))

    async def check():
        published = {tool.name: tool for tool in await server.list_tools()}
        assert sorted(published) == sorted(SIX)
        for name in ("sculta_eval", "sculta_preview", "sculta_export"):
            assert published[name].input_schema["required"] == ["code"]
            assert published[name].input_schema["properties"]["unit"]["default"] == "mm"
        assert published["sculta_process"].input_schema["required"] == ["file"]
        assert "required" not in published["sculta_spec"].input_schema
        assert published["sculta_export"].input_schema["properties"]["format"]["default"] == "3mf"

    run(check())


# --- sculta_eval ------------------------------------------------------------------


def test_eval_sends_strict_pipe_in_mm_with_a_content_length(worker):
    worker.replies.append(observation())
    text = run(sculta.sculta_eval(CODE))
    request, = worker.seen
    assert (request["method"], request["path"]) == ("POST", "/v1/eval")
    assert request["json"] == {"code": CODE, "unit": "mm", "strict": True, "dialect": "pipe", "format": "json"}
    assert request["headers"]["content-type"] == "application/json"
    assert int(request["headers"]["content-length"]) == request["length"] > 0
    assert "transfer-encoding" not in request["headers"]
    assert "OK [0.42ms] parts=1 unit=mm" in text and "- body: V=8 F=6" in text
    assert "body: 40 × 20 × 10 mm" in text


def test_eval_takes_another_unit_when_asked(worker):
    worker.replies.append(observation(unit="in"))
    text = run(sculta.sculta_eval(CODE, unit="inch"))
    assert worker.seen[0]["json"]["unit"] == "in"
    assert "40 × 20 × 10 in" in text


def test_eval_metres_are_reported_as_metres(worker):
    worker.replies.append(observation(unit="m"))
    text = run(sculta.sculta_eval(CODE, unit="m"))
    assert worker.seen[0]["json"]["unit"] == "m"
    assert "40 × 20 × 10 m," in text and " mm" not in text


@pytest.mark.parametrize("unit", ["mmm", "", "furlong"])
def test_eval_refuses_an_unknown_unit_before_asking(worker, unit):
    with pytest.raises(core.ToolError, match="unit must be one of mm, cm, m, um, in, ft"):
        run(sculta.sculta_eval(CODE, unit=unit))
    assert not worker.seen


def test_eval_refuses_code_that_switched_the_unit(worker):
    # The code said units("m"): the worker's status line has no unit= then.
    worker.replies.append(observation(unit="m"))
    with pytest.raises(core.ToolError, match=r"switched the unit to m with units\(\)"):
        run(sculta.sculta_eval('units("m")\n' + CODE))


@pytest.mark.parametrize("code, message", [
    ("", "code is empty"),
    ("   \n", "code is empty"),
    ("body = box(1,1,1)\x00", "NUL"),
])
def test_eval_refuses_unusable_code(worker, code, message):
    with pytest.raises(core.ToolError, match=message):
        run(sculta.sculta_eval(code))
    assert not worker.seen


def test_eval_refuses_code_over_the_limit(worker, monkeypatch):
    monkeypatch.setattr(sculta, "MAX_CODE_CHARS", 50)
    with pytest.raises(core.ToolError, match="longer than 50 characters"):
        run(sculta.sculta_eval("x" * 51))
    assert not worker.seen


def test_eval_passes_the_scripts_own_error_on(worker):
    worker.replies.append(refused(422, "line 1: unknown function 'boxx' (did you mean 'box'?)"))
    with pytest.raises(core.ToolError, match=r"could not run the code: line 1: unknown function 'boxx' \(did you mean 'box'\?\)"):
        run(sculta.sculta_eval("body = boxx(1,1,1)"))


@pytest.mark.parametrize("status, message", [
    (503, "busy"),
    (500, "internal error"),
    (413, "16 MB"),
    (408, "did not receive the request in time"),
    (400, "refused the request: bad"),
])
def test_eval_names_each_worker_failure(worker, status, message):
    worker.replies.append(refused(status, "bad"))
    with pytest.raises(core.ToolError, match=message):
        run(sculta.sculta_eval(CODE))


def test_eval_says_so_when_the_answer_is_not_the_workers_shape(worker):
    worker.replies.append((200, "application/json", {}, b'{"ok": true}'))
    with pytest.raises(core.ToolError, match="unexpected answer"):
        run(sculta.sculta_eval(CODE))


def test_a_worker_that_is_down_is_named_without_the_raw_error(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "WORK", tmp_path)

    def down(request):
        raise httpx.ConnectError("connection refused to secret-host:1234")

    core.set_client(httpx.AsyncClient(transport=httpx.MockTransport(down)))
    try:
        with pytest.raises(core.ToolError) as caught:
            run(sculta.sculta_eval(CODE))
    finally:
        core.set_client(None)
    assert "cannot reach Sculta" in str(caught.value) and "secret-host" not in str(caught.value)


def test_a_worker_that_hangs_is_cut_off(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "WORK", tmp_path)

    def slow(request):
        raise httpx.ReadTimeout("timed out")

    core.set_client(httpx.AsyncClient(transport=httpx.MockTransport(slow)))
    try:
        with pytest.raises(core.ToolError, match="did not finish in time"):
            run(sculta.sculta_eval(CODE))
    finally:
        core.set_client(None)


# --- sculta_export and sculta_preview -----------------------------------------------


def test_export_checks_first_then_asks_for_the_one_part_by_name(worker, tmp_path):
    worker.replies += [observation(), mesh_file("3mf")]
    text = run(sculta.sculta_export(CODE))
    check, made = worker.seen
    assert check["json"] == {"code": CODE, "unit": "mm", "strict": True, "dialect": "pipe", "format": "json"}
    assert made["json"] == {"code": CODE, "unit": "mm", "strict": True, "dialect": "pipe", "format": "3mf", "part": "body"}
    saved, = files(tmp_path)
    assert saved.startswith("sculta-") and saved.endswith(".3mf")
    assert (tmp_path / saved).read_bytes() == threemf()
    assert f"Saved {saved}" in text and f"{core.PUBLIC_URL}/files/{saved}" in text
    assert "body: 40 × 20 × 10 mm" in text and "watertight" in text and "48 hours" in text


@pytest.mark.parametrize("fmt", ["stl", "step", "glb", "obj", "svg"])
def test_export_writes_each_format(worker, tmp_path, fmt):
    worker.replies += [observation(), mesh_file(fmt)]
    run(sculta.sculta_export(CODE, format=fmt, save_as=f"bracket.{fmt}"))
    assert worker.seen[1]["json"]["format"] == fmt
    assert files(tmp_path) == [f"bracket.{fmt}"]


def test_export_of_several_parts_asks_which(worker, tmp_path):
    worker.replies.append(observation(parts={"lid": invariants(), "base": invariants()}))
    with pytest.raises(core.ToolError, match=r"made 2 parts \(base, lid\); pass part="):
        run(sculta.sculta_export(CODE))
    assert len(worker.seen) == 1 and files(tmp_path) == []


def test_export_of_a_named_part(worker, tmp_path):
    worker.replies += [observation(parts={"lid": invariants(), "base": invariants(size=(10, 10, 2))}), mesh_file("stl")]
    text = run(sculta.sculta_export(CODE, format="stl", part="base"))
    assert worker.seen[1]["json"]["part"] == "base" and "base: 10 × 10 × 2 mm" in text


def test_export_of_a_part_that_is_not_there(worker, tmp_path):
    worker.replies.append(observation())
    with pytest.raises(core.ToolError, match=r"no part named 'lid'; parts: body"):
        run(sculta.sculta_export(CODE, part="lid"))
    assert files(tmp_path) == []


def test_export_refuses_instances_a_part_export_would_leave_out(worker, tmp_path):
    worker.replies.append(observation(insts=4))
    with pytest.raises(core.ToolError, match="4 instances"):
        run(sculta.sculta_export(CODE))
    assert files(tmp_path) == []


@pytest.mark.parametrize("kwargs, message", [
    ({"format": "blend"}, "format must be one of 3mf, stl, step, glb, obj, svg"),
    ({"format": "png"}, "sculta_preview"),
    ({"save_as": "../out.3mf"}, "a plain file name"),
    ({"save_as": "sub/out.3mf"}, "a plain file name"),
    ({"save_as": "out.stl"}, r"must end in \.3mf"),
    ({"save_as": "out"}, r"must end in \.3mf"),
])
def test_export_refuses_bad_arguments_before_asking(worker, tmp_path, kwargs, message):
    with pytest.raises(core.ToolError, match=message):
        run(sculta.sculta_export(CODE, **kwargs))
    assert not worker.seen and files(tmp_path) == []


def test_export_never_replaces_a_workspace_file(worker, tmp_path):
    (tmp_path / "keep.3mf").write_bytes(b"mine")
    with pytest.raises(core.ToolError, match="already a file named 'keep.3mf'"):
        run(sculta.sculta_export(CODE, save_as="keep.3mf"))
    assert (tmp_path / "keep.3mf").read_bytes() == b"mine" and not worker.seen


def test_export_loses_a_race_for_the_name_without_replacing(worker, tmp_path, monkeypatch):
    def taken_meanwhile(request):
        (tmp_path / "early.3mf").write_bytes(b"theirs")
        return mesh_file("3mf")

    worker.replies += [observation(), taken_meanwhile]
    with pytest.raises(core.ToolError, match="already a file named 'early.3mf'"):
        run(sculta.sculta_export(CODE, save_as="early.3mf"))
    assert files(tmp_path) == ["early.3mf"] and (tmp_path / "early.3mf").read_bytes() == b"theirs"

    # The name is taken in the last moment, after every check: the link refuses.
    monkeypatch.setattr(core, "sweep", lambda: (tmp_path / "late.3mf").write_bytes(b"theirs"))
    worker.replies += [observation(), mesh_file("3mf")]
    with pytest.raises(core.ToolError, match="already a file named 'late.3mf'"):
        run(sculta.sculta_export(CODE, save_as="late.3mf"))
    assert files(tmp_path) == ["early.3mf", "late.3mf"] and (tmp_path / "late.3mf").read_bytes() == b"theirs"


def test_export_of_an_answer_too_large_leaves_nothing(worker, tmp_path, monkeypatch):
    monkeypatch.setattr(sculta, "MAX_RESULT_BYTES", 1000)
    worker.replies += [observation(), mesh_file("stl", body=b"\x00" * 5000)]
    with pytest.raises(core.ToolError, match="larger than"):
        run(sculta.sculta_export(CODE, format="stl"))
    assert files(tmp_path) == []


def test_export_refuses_an_answer_that_is_not_the_format(worker, tmp_path):
    worker.replies += [observation(), (200, "model/3mf", {}, b"<html>proxy error</html>")]
    with pytest.raises(core.ToolError, match="not a 3mf file"):
        run(sculta.sculta_export(CODE))
    assert files(tmp_path) == []


def test_export_shows_warnings_and_a_failed_check(worker, tmp_path):
    worker.replies += [observation(ok=False, warnings=["part 'body' has 2 micro-sliver faces"]),
                       mesh_file("stl", watertight=False, nm=3)]
    text = run(sculta.sculta_export(CODE, format="stl"))
    assert "micro-sliver" in text and "NOT watertight" in text and "3 non-manifold edges" in text


def test_preview_renders_the_four_views(worker, tmp_path):
    worker.replies += [observation(), mesh_file("png", body=png(768, 768))]
    text = run(sculta.sculta_preview(CODE, size=768))
    assert worker.seen[1]["json"] == {"code": CODE, "unit": "mm", "strict": True, "dialect": "pipe",
                                      "format": "png", "part": "body", "size": 768}
    saved, = files(tmp_path)
    assert saved.endswith(".png") and "768 × 768" in text and "front, right, top and iso" in text


@pytest.mark.parametrize("size", [64, 4096])
def test_preview_refuses_a_size_out_of_range(worker, size):
    with pytest.raises(core.ToolError, match="size must be 128 to 2048"):
        run(sculta.sculta_preview(CODE, size=size))
    assert not worker.seen


def test_preview_refuses_an_answer_that_is_not_a_png(worker, tmp_path):
    worker.replies += [observation(), mesh_file("png", body=b"\x89PNG\r\n\x1a\nbroken")]
    with pytest.raises(core.ToolError, match="not a png file"):
        run(sculta.sculta_preview(CODE))
    assert files(tmp_path) == []


# --- sculta_inspect -----------------------------------------------------------------


def test_inspect_code_lists_each_parts_facts(worker):
    worker.replies.append(observation(parts={"body": invariants(), "pin": invariants(size=(3, 3, 12), watertight=False, boundary=6)}))
    text = run(sculta.sculta_inspect(code=CODE))
    assert worker.seen[0]["json"] == {"code": CODE, "unit": "mm", "strict": True, "dialect": "pipe", "format": "json"}
    assert "body: 40 × 20 × 10 mm, volume 8000 mm³, area 2800 mm²" in text
    assert "pin: 3 × 3 × 12 mm" in text and "NOT watertight" in text and "6 open edges" in text


def test_inspect_file_sends_it_as_an_asset_and_reports_honestly(worker, tmp_path):
    (tmp_path / "bracket.stl").write_bytes(b"solid x\nendsolid x\n")
    worker.replies.append(observation(parts={"mesh": invariants(watertight=False, boundary=4)}, ok=False))
    text = run(sculta.sculta_inspect(file="bracket.stl"))
    request, = worker.seen
    assert request["json"] == {
        "code": 'mesh = load("mesh.stl")\n', "unit": "mm", "strict": False, "dialect": "pipe", "format": "json",
        "assets": {"mesh.stl": base64.b64encode(b"solid x\nendsolid x\n").decode()},
    }
    assert "mesh: 40 × 20 × 10 mm" in text and "NOT watertight" in text and "STL and OBJ carry no unit" in text


def test_inspect_glb_says_it_was_converted_from_metres(worker, tmp_path):
    (tmp_path / "chair.glb").write_bytes(b"glTF" + b"\x00" * 20)
    worker.replies.append(observation(parts={"mesh": invariants()}))
    text = run(sculta.sculta_inspect(file="chair.glb"))
    assert worker.seen[0]["json"]["code"] == 'mesh = load("mesh.glb")\n'
    assert "GLB is in metres" in text


@pytest.mark.parametrize("kwargs, message", [
    ({}, "either code or file"),
    ({"code": CODE, "file": "a.stl"}, "either code or file"),
    ({"file": "missing.stl"}, "no file named 'missing.stl'"),
    ({"file": "../a.stl"}, "a plain file name"),
    ({"file": "notes.txt"}, r"reads \.glb, \.obj and \.stl"),
])
def test_inspect_refuses_bad_arguments(worker, tmp_path, kwargs, message):
    (tmp_path / "notes.txt").write_text("x")
    with pytest.raises(core.ToolError, match=message):
        run(sculta.sculta_inspect(**kwargs))
    assert not worker.seen


def test_inspect_refuses_a_file_too_large_for_the_worker(worker, tmp_path, monkeypatch):
    monkeypatch.setattr(sculta, "MAX_INPUT_BYTES", 100)
    (tmp_path / "big.stl").write_bytes(b"\x00" * 101)
    with pytest.raises(core.ToolError, match="too large for Sculta"):
        run(sculta.sculta_inspect(file="big.stl"))
    assert not worker.seen


def test_a_request_over_the_workers_body_cap_is_never_sent(worker, tmp_path, monkeypatch):
    monkeypatch.setattr(sculta, "WORKER_MAX_BODY", 200)
    (tmp_path / "part.stl").write_bytes(b"\x00" * 150)
    with pytest.raises(core.ToolError, match="Sculta's request limit"):
        run(sculta.sculta_inspect(file="part.stl"))
    assert not worker.seen


# --- sculta_process ---------------------------------------------------------------


def test_process_sends_the_file_and_each_option(worker, tmp_path):
    (tmp_path / "scan.glb").write_bytes(b"glTF-bytes")
    worker.replies.append(mesh_file("stl", verts=100, faces=196))
    text = run(sculta.sculta_process("scan.glb", output_format="stl", scale=[1, 1, 2], center=True, decimate=0.5))
    request, = worker.seen
    assert (request["method"], request["path"]) == ("POST", "/v1/process")
    assert request["json"] == {
        "asset_base64": base64.b64encode(b"glTF-bytes").decode(), "input_format": "glb", "output_format": "stl",
        "unit": "mm", "scale": [1.0, 1.0, 2.0], "center_z0": True, "decimate": 0.5,
    }
    saved, = [name for name in files(tmp_path) if name != "scan.glb"]
    assert saved.endswith(".stl") and "100 vertices, 196 faces" in text and "GLB is in metres" in text


def test_process_logs_the_workers_check_as_whole_numbers(worker, tmp_path, capsys):
    (tmp_path / "scan.stl").write_bytes(b"solid")
    worker.replies.append(mesh_file("stl", verts=100, faces=196, watertight=False, nm=2))
    run(_logged(sculta.sculta_process)(file="scan.stl", output_format="stl"))
    facts = json.loads(capsys.readouterr().out)["run"]
    assert {key: facts[key] for key in ("verts", "faces", "watertight", "non_manifold_edges")} == {
        "verts": 100, "faces": 196, "watertight": False, "non_manifold_edges": 2}
    assert all(type(facts[key]) is int for key in ("verts", "faces", "non_manifold_edges"))
    assert facts["input_format"] == "stl" and facts["input_bytes"] == 5 and "size_x" not in facts


def test_process_with_defaults_sends_only_what_is_needed(worker, tmp_path):
    (tmp_path / "part.stl").write_bytes(b"solid")
    worker.replies.append(mesh_file("3mf"))
    run(sculta.sculta_process("part.stl", save_as="part-out.3mf"))
    assert worker.seen[0]["json"] == {"asset_base64": base64.b64encode(b"solid").decode(), "input_format": "stl",
                                      "output_format": "3mf", "unit": "mm"}
    assert "part-out.3mf" in files(tmp_path)


def test_process_png_takes_a_size(worker, tmp_path):
    (tmp_path / "part.obj").write_bytes(b"v 0 0 0\n")
    worker.replies.append(mesh_file("png"))
    run(sculta.sculta_process("part.obj", output_format="png", size=256, target_faces=500, scale=2))
    assert worker.seen[0]["json"]["size"] == 256 and worker.seen[0]["json"]["target_faces"] == 500
    assert worker.seen[0]["json"]["scale"] == 2.0


@pytest.mark.parametrize("kwargs, message", [
    ({"file": "part.step"}, r"reads \.glb, \.obj and \.stl"),
    ({"file": "part.stl", "output_format": "blend"}, "output_format must be one of"),
    ({"file": "part.stl", "scale": 0}, "scale must be"),
    ({"file": "part.stl", "scale": math.nan}, "scale must be"),
    ({"file": "part.stl", "scale": [1, 2]}, "scale must be"),
    ({"file": "part.stl", "decimate": 1.5}, "decimate must be"),
    ({"file": "part.stl", "decimate": -0.1}, "decimate must be"),
    ({"file": "part.stl", "decimate": 0.01}, "decimate must be"),  # the worker would quietly use 0.05
    ({"file": "part.stl", "target_faces": -3}, "target_faces must be"),
    ({"file": "part.stl", "unit": "parsec"}, "unit must be one of"),
    ({"file": "part.stl", "save_as": "x.glb"}, r"must end in \.3mf"),
])
def test_process_refuses_bad_arguments(worker, tmp_path, kwargs, message):
    (tmp_path / "part.stl").write_bytes(b"solid")
    (tmp_path / "part.step").write_bytes(b"ISO")
    with pytest.raises(core.ToolError, match=message):
        run(sculta.sculta_process(**kwargs))
    assert not worker.seen


def test_process_passes_the_workers_import_error_on(worker, tmp_path):
    (tmp_path / "part.stl").write_bytes(b"junk")
    worker.replies.append(refused(422, "stl: truncated binary STL"))
    with pytest.raises(core.ToolError, match="truncated binary STL"):
        run(sculta.sculta_process("part.stl"))
    assert files(tmp_path) == ["part.stl"]


# --- sculta_spec ------------------------------------------------------------------


def test_spec_reads_the_language_with_lab_notes(worker):
    worker.replies.append((200, "text/plain; charset=utf-8", {}, b"Forma-Pipe (Z-up, watertight, default m; scalars persist):\nbox(sx,sy,sz)"))
    text = run(sculta.sculta_spec())
    request, = worker.seen
    assert (request["method"], request["path"], request["query"]) == ("GET", "/spec", {})
    assert "Forma-Pipe" in text and "unit=mm" in text and "sculta_inspect" in text


def test_spec_topic_and_paging(worker):
    worker.replies.append((200, "text/plain; charset=utf-8", {}, ("scene " * 400).encode()))
    text = run(sculta.sculta_spec(topic="Scene", max_chars=300))
    assert worker.seen[0]["query"] == {"topic": ["scene"]}
    assert "more characters; call again with start=300" in text


def test_spec_refuses_an_unknown_topic(worker):
    with pytest.raises(core.ToolError, match="topic must be one of deform, curves, uv, normals, remesh, scene"):
        run(sculta.sculta_spec(topic="../../etc"))
    assert not worker.seen


# --- revision_outputs, the export models_save uses --------------------------------


def test_revision_outputs_makes_a_matched_3mf_and_png_and_writes_nothing(worker, tmp_path):
    worker.replies += [observation(), mesh_file("3mf"), mesh_file("png")]
    model, picture = run(sculta.revision_outputs(CODE))
    check, made, shown = worker.seen
    assert check["json"]["format"] == "json" and check["json"]["strict"] is True and check["json"]["unit"] == "mm"
    assert made["json"] == {**check["json"], "format": "3mf", "part": "body"}
    assert shown["json"] == {**check["json"], "format": "png", "part": "body", "size": 512}
    assert model == threemf() and picture == png()
    assert files(tmp_path) == []


@pytest.mark.parametrize("replies, message", [
    ([observation(parts={"a": invariants(), "b": invariants()})], "exactly one part"),
    ([observation(insts=2)], "instances"),
    ([observation(parts={})], "exactly one part"),
    ([observation(parts={"body": invariants(watertight=False, boundary=4)}, ok=False)], "not a closed solid"),
    ([observation(unit="m")], "switched the unit"),
    ([observation(), mesh_file("3mf", body=threemf(unit="meter"))], "millimeter"),
    ([observation(), mesh_file("3mf", body=threemf(verts=9))], "does not match"),
    ([observation(), mesh_file("3mf", watertight=False)], "does not match"),
    ([observation(), mesh_file("3mf"), mesh_file("png", faces=7)], "does not match"),
    ([observation(), mesh_file("3mf"), mesh_file("png", body=b"\x89PNG\r\n\x1a\nbad")], "not a png file"),
    ([observation(), refused(422, "cannot export empty mesh to 3MF")], "cannot export empty mesh"),
])
def test_revision_outputs_fails_before_anything_is_kept(worker, tmp_path, replies, message):
    worker.replies += replies
    with pytest.raises(core.ToolError, match=message):
        run(sculta.revision_outputs(CODE))
    assert files(tmp_path) == []


def test_revision_outputs_refuses_bad_code_without_asking(worker):
    with pytest.raises(core.ToolError, match="code is empty"):
        run(sculta.revision_outputs(" "))
    assert not worker.seen


# --- what reaches the log -----------------------------------------------------------


SECRETS = ("SECRET-CODE", "secret-name.stl", "My Private Model", "sk-live-123")


@pytest.mark.parametrize("name", sorted(PRIVATE_TOOLS))
def test_the_private_tools_log_sizes_and_kinds_only(name, capsys):
    async def failing(**kwargs):
        raise core.ToolError(f"no part named {kwargs['code']!r} in {kwargs['file']} for {kwargs['name']}")

    failing.__name__ = name
    with pytest.raises(core.ToolError):
        run(_logged(failing)(code="SECRET-CODE", file="secret-name.stl", name="My Private Model", size=512,
                             center=True, scale=[1, 2, 3], token="sk-live-123"))
    output = capsys.readouterr().out
    line = json.loads(output)
    assert not any(secret in output for secret in SECRETS)
    assert line["tool"] == name and line["ok"] is False and line["error"] == "ToolError"
    if name in knowledge.TOOL_NAMES:
        assert set(line) == {"event", "tool", "ok", "ms", "error"}
    else:
        assert line["args"] == {"code": "<11 chars>", "file": "<15 chars>", "name": "<16 chars>", "size": 512,
                                "center": True, "scale": "<3 items>", "token": "<11 chars>"}


@pytest.mark.parametrize("name", sorted(PRIVATE_TOOLS))
def test_the_private_tools_hide_an_unexpected_errors_text(name, capsys):
    async def crashing(**kwargs):
        raise ValueError("SECRET-CODE leaked from sk-live-123")

    crashing.__name__ = name
    with pytest.raises(core.ToolError) as caught:
        run(_logged(crashing)(code="x"))
    assert str(caught.value) == f"{name} failed: ValueError"
    output = capsys.readouterr().out
    assert "SECRET" not in output and "sk-live" not in output
    assert json.loads(output)["error"] == "ValueError"


def test_other_tools_log_as_before(capsys):
    async def notes_search(query: str = ""):
        raise core.ToolError("nothing found for boiler")

    with pytest.raises(core.ToolError):
        run(_logged(notes_search)(query="boiler"))
    line = json.loads(capsys.readouterr().out)
    assert line["args"] == {"query": "boiler"} and line["error"] == "ToolError: nothing found for boiler"
    assert "run" not in line


def test_a_sculta_call_logs_its_run_facts_once(worker, tmp_path, capsys):
    worker.replies += [observation(), mesh_file("3mf")]
    run(_logged(sculta.sculta_export)(code=CODE, save_as="part.3mf"))
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    line, = lines
    assert line["tool"] == "sculta_export" and line["ok"] is True
    assert line["args"] == {"code": f"<{len(CODE)} chars>", "save_as": "<8 chars>"}
    assert re.fullmatch(r"[0-9a-f]{16}", line["run"].pop("run_id"))
    assert line["run"] == {
        "unit": "mm", "format": "3mf", "code_chars": len(CODE), "requests": 2, "worker_status": 200,
        "worker_ms": pytest.approx(1.62), "parts": 1, "instances": 0, "warnings": 0, "checks_ok": True,
        "verts": 8, "faces": 6, "watertight": True, "non_manifold_edges": 0, "components": 1,
        "size_x": 40.0, "size_y": 20.0, "size_z": 10.0, "volume": 8000.0, "surface_area": 2800.0,
        "output_bytes": len(threemf()),
    }
    assert "body" not in json.dumps(line) and "box(" not in json.dumps(line) and "part.3mf" not in json.dumps(line)


def test_a_failed_sculta_call_logs_its_kind_not_its_text(worker, capsys):
    worker.replies.append(refused(422, "line 1: unknown function 'secretfn'"))
    with pytest.raises(core.ToolError):
        run(_logged(sculta.sculta_eval)(code="x = secretfn()"))
    output = capsys.readouterr().out
    assert "secretfn" not in output
    line = json.loads(output)
    assert line["error"] == "ToolError" and line["run"]["failure_kind"] == "script_error"
    assert line["run"]["worker_status"] == 422


@pytest.mark.parametrize("sent", [False, True])
def test_worker_timeout_counts_dispatch_not_gate_wait(monkeypatch, capsys, sent):
    seen = []

    async def reply(request):
        seen.append(request.url.path)
        raise httpx.ReadTimeout("synthetic timeout before headers", request=request)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
            monkeypatch.setattr(core, "client", lambda: http)
            monkeypatch.setattr(sculta, "SCULTA_URL", "http://127.0.0.1")
            monkeypatch.setattr(sculta, "TIMEOUT", 0.02)
            gate = asyncio.Semaphore(int(sent))
            monkeypatch.setattr(sculta, "_gate", lambda: gate)
            with pytest.raises(core.ToolError, match="did not finish in time"):
                await _logged(sculta.sculta_eval)(code=CODE)

    run(go())
    event = json.loads(capsys.readouterr().out)
    assert event["run"]["failure_kind"] == "timeout"
    assert "worker_status" not in event["run"]
    assert event["run"].get("requests", 0) == len(seen) == int(sent)


def test_each_call_has_its_own_run_id_so_the_warehouse_counts_it_once(worker, capsys):
    worker.replies += [observation(), observation()]
    run(_logged(sculta.sculta_eval)(code=CODE))
    run(_logged(sculta.sculta_eval)(code=CODE))
    first, second = (json.loads(line)["run"]["run_id"] for line in capsys.readouterr().out.splitlines())
    assert first != second


def test_a_saved_revision_refuses_an_oversized_3mf_model_entry(worker, monkeypatch):
    monkeypatch.setattr(sculta, "MAX_RESULT_BYTES", 4096)
    blob = io.BytesIO()
    with zipfile.ZipFile(blob, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        with zipfile.ZipFile(io.BytesIO(threemf())) as valid:
            model = valid.read("3D/3dmodel.model")
        archive.writestr("3D/3dmodel.model", model + b" " * 4096)
    assert len(blob.getvalue()) < sculta.MAX_RESULT_BYTES
    worker.replies += [observation(), mesh_file("3mf", body=blob.getvalue()), mesh_file("png")]
    with pytest.raises(core.ToolError, match="3MF model entry is too large"):
        run(sculta.revision_outputs(CODE))
    assert len(worker.seen) == 2


def test_models_save_logs_the_revision_run_it_made(worker, capsys):
    async def models_save(name: str, code: str, model_id: str = ""):
        model, picture = await sculta.revision_outputs(code)
        return f"saved {len(model)} and {len(picture)} bytes"

    worker.replies += [observation(), mesh_file("3mf"), mesh_file("png")]
    run(_logged(models_save)(name="Secret Bracket", code=CODE))
    line = json.loads(capsys.readouterr().out)
    assert line["tool"] == "models_save" and line["args"] == {"name": "<14 chars>", "code": f"<{len(CODE)} chars>"}
    assert line["run"]["format"] == "3mf+png" and line["run"]["requests"] == 3 and line["run"]["unit"] == "mm"
    assert line["run"]["output_bytes"] == len(threemf()) + len(png())
    assert "Secret" not in json.dumps(line)


def test_run_facts_are_not_kept_outside_a_logged_call(worker):
    worker.replies.append(observation())
    run(sculta.sculta_eval(CODE))
    assert sculta.RUN.get() is None
