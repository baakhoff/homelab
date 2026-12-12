"""Sculta: 3D models from code, on the lab's own worker.

The worker is Sculta v0.4.6's HTTP server (it still calls itself
forma-server and answers with X-Forma-* headers) at SCULTA_URL. It keeps
nothing between requests, reads no files and fetches nothing: everything it
works on comes in the request, and what it makes comes back in the answer.

These six tools are the only way lab-mcp reaches it; it is not an api_call
service. Every script runs in strict mode and in millimetres unless the
caller names another unit. A file the worker makes lands in the scratch
workspace under a new name; a workspace file is never replaced.

revision_outputs is for models_save: the same checks, and the 3MF and PNG of
one revision, in memory.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import io
import json
import math
import os
import re
import secrets
import threading
import time
import weakref
import zipfile
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn, ParamSpec, TypeVar

import httpx

from . import core
from .core import ToolError

SCULTA_URL = os.environ.get("SCULTA_URL", "http://sculta.sculta.svc.cluster.local").rstrip("/")

# The worker reads at most 16 MiB of request body (MAX_BODY_BYTES) and
# answers 413 above it. Base64 grows a file by a third, which leaves about
# 12 MiB for the file itself.
WORKER_MAX_BODY = 16 * 1024 * 1024
MAX_INPUT_BYTES = 12 * 1024 * 1024
MAX_CODE_CHARS = 100_000
MAX_RESULT_BYTES = 64 * 1024 * 1024  # one file the worker makes
MAX_REPORT_BYTES = 2 * 1024 * 1024  # a JSON report, about 1 KB a part
MAX_ERROR_BYTES = 64 * 1024  # an error answer is short
TIMEOUT = 120  # seconds for one worker request, start to end
CONCURRENCY = 2  # worker requests in flight from this pod

UNITS = {
    **dict.fromkeys(("mm", "millimeter", "millimeters", "millimetre", "millimetres"), "mm"),
    **dict.fromkeys(("cm", "centimeter", "centimeters", "centimetre", "centimetres"), "cm"),
    **dict.fromkeys(("m", "meter", "meters", "metre", "metres"), "m"),
    **dict.fromkeys(("um", "micron", "microns", "micrometer", "micrometers", "micrometre", "micrometres"), "um"),
    **dict.fromkeys(("in", "inch", "inches"), "in"),
    **dict.fromkeys(("ft", "foot", "feet"), "ft"),
}
EXPORT_FORMATS = ("3mf", "stl", "step", "glb", "obj", "svg")
MESH_INPUTS = ("glb", "obj", "stl")
PROCESS_OUTPUTS = ("3mf", "stl", "step", "glb", "obj", "png", "svg")
SPEC_TOPICS = ("deform", "curves", "uv", "normals", "remesh", "scene")
CONTENT_TYPES = {
    "glb": "model/gltf-binary", "obj": "text/plain", "stl": "model/stl", "3mf": "model/3mf",
    "step": "application/step", "png": "image/png", "svg": "image/svg+xml",
}
THREEMF_UNITS = {"mm": "millimeter", "cm": "centimeter", "m": "meter", "um": "micron", "in": "inch", "ft": "foot"}
PREVIEW_SIZE = 512

LAB_NOTES = """\
Lab notes (lab-mcp's Sculta tools):
- Scripts run in strict mode and in millimetres: lab-mcp sends unit=mm unless you pass unit=. Do not call
  units() in the code; a script that switches the unit is refused, so nothing is shown in the wrong unit.
- The worker reads no disk and no internet: load() only sees the file sculta_inspect sends (as mesh.glb,
  mesh.obj or mesh.stl). sculta_process works on a workspace file directly.
- An export or preview takes one part. Name helper shapes with a leading _ so they are not parts, or pass part=.
- sculta_eval runs and reports, sculta_inspect measures, sculta_preview renders four views, sculta_export
  writes 3MF, STL, STEP, GLB, OBJ or SVG into the workspace. Workspace files are deleted after a while.

"""

# The facts of the current call, for the log line app.py writes. None
# outside a logged call.
RUN: ContextVar[dict[str, Any] | None] = ContextVar("sculta_run", default=None)

_STATUS = re.compile(r"^(OK|ERR) \[[\d.]+ms\] parts=(\d+)(?: insts=(\d+))?(?: unit=(\w+))?\s*$")
_PNG = b"\x89PNG\r\n\x1a\n"
_GATES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()


def _note(**facts: Any) -> None:
    run = RUN.get()
    if run is not None:
        run.update({key: value for key, value in facts.items() if value is not None})


def _count(key: str, amount: float) -> None:
    run = RUN.get()
    if run is not None:
        run[key] = round(run.get(key, 0) + amount, 2)


def _fail(kind: str, message: str) -> NoReturn:
    _note(failure_kind=kind)
    raise ToolError(message)


def _gate() -> asyncio.Semaphore:
    """A limit on worker requests in flight, one per event loop."""
    loop = asyncio.get_running_loop()
    gate = _GATES.get(loop)
    if gate is None:
        gate = _GATES[loop] = asyncio.Semaphore(CONCURRENCY)
    return gate


# Separate from the worker request gate: a save can hold two outputs plus
# read-back copies across several requests. Budget for just one large chain
# in the 1 GiB process, with no waiting queue of prepared meshes or bodies.
_HEAVY = threading.Lock()
_P = ParamSpec("_P")
_T = TypeVar("_T")


def heavy_call(fn: Callable[_P, Awaitable[_T]]) -> Callable[_P, Awaitable[_T]]:
    @functools.wraps(fn)
    async def admitted(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        if not _HEAVY.acquire(blocking=False):
            _fail("busy", "Sculta tools are busy with another file or revision; try again when it finishes")
        try:
            return await fn(*args, **kwargs)
        finally:
            _HEAVY.release()

    return admitted


# --- checking what comes in ---------------------------------------------------------


def _unit(unit: str) -> str:
    found = UNITS.get(str(unit).strip().lower())
    if not found:
        _fail("invalid_input", "unit must be one of mm, cm, m, um, in, ft (or their long names); the default is mm")
    _note(unit=found)
    return found


def _code(code: str) -> str:
    if not isinstance(code, str) or not code.strip():
        _fail("invalid_input", "code is empty: pass a Sculta Pipe script, e.g. body = box(40, 20, 10)")
    if len(code) > MAX_CODE_CHARS:
        _fail("too_large", f"code is longer than {MAX_CODE_CHARS} characters")
    if "\x00" in code:
        _fail("invalid_input", "code contains a NUL character")
    _note(code_chars=len(code))
    return code


def _plain_name(name: str, what: str) -> str:
    try:
        plain = core.safe_name(name)
    except ToolError:
        plain = ""
    if plain != name:
        _fail("invalid_input", f"{what} must be a plain file name from the workspace (as files_list shows it), not {name!r}")
    return name


def _input_file(file: str) -> tuple[bytes, str]:
    """A workspace mesh, read whole: its bytes and its format."""
    _plain_name(file, "file")
    kind = Path(file).suffix.lower().lstrip(".")
    if kind not in MESH_INPUTS:
        _fail("invalid_input", "Sculta reads .glb, .obj and .stl files")
    try:
        path = core.work_path(file, must_exist=True)
    except ToolError:
        _note(failure_kind="invalid_input")
        raise
    size = path.stat().st_size
    if size > MAX_INPUT_BYTES:
        _fail("too_large", f"{file} is {size} bytes, too large for Sculta: it takes files up to {MAX_INPUT_BYTES} bytes")
    with path.open("rb") as stream:
        data = stream.read(MAX_INPUT_BYTES + 1)
    if len(data) > MAX_INPUT_BYTES:
        _fail("too_large", f"{file} is too large for Sculta: it takes files up to {MAX_INPUT_BYTES} bytes")
    _note(input_bytes=len(data), input_format=kind)
    return data, kind


def _output_path(save_as: str, kind: str) -> Path:
    """Where a new file goes. A given name must be plain, carry the format's
    extension and be free; nothing is ever replaced."""
    if not save_as:
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        return core.WORK / f"sculta-{stamp}-{secrets.token_hex(3)}.{kind}"
    _plain_name(save_as, "save_as")
    if not save_as.lower().endswith(f".{kind}"):
        _fail("invalid_input", f"save_as must end in .{kind} for a {kind} file")
    path = core.WORK / save_as
    if path.exists():
        _fail("exists", f"there is already a file named {save_as!r} in the workspace; pick another name (nothing is replaced)")
    return path


# --- the wire -------------------------------------------------------------------


@dataclass
class _Answer:
    status: int
    headers: httpx.Headers
    body: bytes


def _error_text(body: bytes) -> str:
    try:
        found = json.loads(body).get("error")
    except (ValueError, AttributeError):
        found = None
    text = str(found) if found else body.decode("utf-8", "replace")
    return " ".join(text.split())[:1500]


async def _read(response: httpx.Response, limit: int) -> bytes:
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > limit:
            _fail("too_large", f"Sculta's answer is larger than {_size(limit)}; lower the detail or the size")
        body += chunk
    return bytes(body)


async def _call(method: str, path: str, *, payload: dict[str, Any] | None = None,
                params: dict[str, str] | None = None, limit: int = MAX_ERROR_BYTES) -> _Answer:
    """One worker request, with a Content-Length (the worker refuses chunked
    bodies) and a bounded answer. Non-2xx answers become ToolErrors here."""
    content = None
    headers = {}
    if payload is not None:
        content = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        if len(content) > WORKER_MAX_BODY:
            _fail("too_large", f"the request would be {len(content)} bytes, over Sculta's request limit of "
                               f"{WORKER_MAX_BODY} bytes; use a smaller file or shorter code")
        headers["Content-Type"] = "application/json"
    try:
        async with asyncio.timeout(TIMEOUT), _gate():
            client = core.client()
            run = RUN.get()
            if run is not None:
                run.pop("worker_status", None)
                run["requests"] = run.get("requests", 0) + 1
            async with client.stream(method, SCULTA_URL + path, content=content, params=params,
                                     headers=headers, timeout=httpx.Timeout(TIMEOUT, connect=10)) as response:
                _note(worker_status=response.status_code)
                ok = response.is_success
                body = await _read(response, limit if ok else MAX_ERROR_BYTES)
                answer = _Answer(response.status_code, response.headers, body)
    except (TimeoutError, httpx.TimeoutException):
        _fail("timeout", f"Sculta did not finish in time ({TIMEOUT} s); simplify the model or lower its detail")
    except httpx.HTTPError as exc:
        _fail("unreachable", f"cannot reach Sculta ({type(exc).__name__}); the worker may be down or restarting")
    _count("worker_ms", _number(answer.headers.get("x-forma-exec-ms")) or 0)
    if answer.status < 300:
        return answer
    detail = _error_text(answer.body)
    if answer.status == 422:
        _fail("script_error", f"Sculta could not run the code: {detail}")
    if answer.status == 400:
        _fail("rejected", f"Sculta refused the request: {detail}")
    if answer.status == 413:
        _fail("too_large", "Sculta refused the request as too large (its limit is 16 MB)")
    if answer.status == 408:
        _fail("timeout", "Sculta did not receive the request in time; try again")
    if answer.status == 503:
        _fail("busy", "Sculta is busy (its queue is full); try again in a few seconds")
    if answer.status == 500:
        _fail("worker_error", "Sculta hit an internal error on this input and recovered; change the code or the file")
    _fail("worker_error", f"Sculta answered HTTP {answer.status}: {detail[:300]}")


def _size(count: int) -> str:
    return f"{count >> 20} MB" if count >= 1 << 20 else f"{count} bytes"


def _whole(raw: Any) -> int | None:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _number(raw: Any) -> float | None:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _eval_body(code: str, unit: str, fmt: str, *, strict: bool = True, part: str | None = None,
               size: int | None = None, assets: dict[str, str] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"code": code, "unit": unit, "strict": strict, "dialect": "pipe", "format": fmt}
    if part is not None:
        body["part"] = part
    if size is not None:
        body["size"] = size
    if assets:
        body["assets"] = assets
    return body


@dataclass
class _Observation:
    ok: bool
    text: str
    parts: dict[str, dict[str, Any]]
    warnings: list[str]
    instances: int


def _bad_answer(what: str) -> NoReturn:
    _fail("bad_answer", f"unexpected answer from Sculta ({what}); the worker may not be v0.4.6")


async def _observe(code: str, unit: str, *, strict: bool = True, assets: dict[str, str] | None = None) -> _Observation:
    """Run the code and read Sculta's report on it, in the asked unit."""
    answer = await _call("POST", "/v1/eval", payload=_eval_body(code, unit, "json", strict=strict, assets=assets),
                         limit=MAX_REPORT_BYTES)
    try:
        data = json.loads(answer.body)
        ok, text, parts, warnings = data["ok"], data["text"], data["parts"], data["warnings"]
    except (ValueError, KeyError, TypeError):
        _bad_answer("no observation")
    if not isinstance(text, str) or not isinstance(parts, dict) or not isinstance(warnings, list):
        _bad_answer("no observation")
    status = _STATUS.match(text.split("\n", 1)[0])
    if not status:
        _bad_answer("no status line")
    got = status.group(4) or "m"
    if got != unit:
        _fail("unit_changed", f"the code switched the unit to {got} with units(); remove units(...) and pass "
                              f"unit=\"{got}\" if that unit is meant (lab-mcp's default is mm)")
    seen = _Observation(bool(ok), text, parts, [str(w) for w in warnings], int(status.group(3) or 0))
    _note(parts=len(parts), instances=seen.instances, warnings=len(seen.warnings), checks_ok=seen.ok)
    if len(parts) == 1:
        _geometry(next(iter(parts.values())))
    return seen


def _geometry(inv: dict[str, Any]) -> None:
    size = inv.get("size") or [None, None, None]
    _note(verts=inv.get("verts"), faces=inv.get("faces"),
          watertight=bool(inv.get("watertight")) and bool(inv.get("consistent_winding")),
          non_manifold_edges=inv.get("non_manifold_edges"), components=inv.get("components"),
          size_x=size[0], size_y=size[1], size_z=size[2], volume=inv.get("volume"), surface_area=inv.get("surface_area"))


def _num(value: Any) -> str:
    number = _number(value)
    return "?" if number is None else f"{number:.6g}"


def _closed(inv: dict[str, Any]) -> bool:
    return bool(inv.get("watertight")) and bool(inv.get("consistent_winding"))


def _describe(name: str, inv: dict[str, Any], unit: str) -> str:
    sx, sy, sz = (inv.get("size") or [None, None, None])[:3]
    closed = "watertight" if _closed(inv) else "NOT watertight"
    shells = inv.get("components", "?")
    return (f"{name}: {_num(sx)} × {_num(sy)} × {_num(sz)} {unit}, volume {_num(inv.get('volume'))} {unit}³, "
            f"area {_num(inv.get('surface_area'))} {unit}², {closed}, {inv.get('non_manifold_edges', '?')} non-manifold edges, "
            f"{inv.get('boundary_edges', '?')} open edges, {shells} shell{'' if shells == 1 else 's'}, "
            f"genus {inv.get('genus', '?')}, {inv.get('verts', '?')} vertices, {inv.get('faces', '?')} faces")


def _one_part(seen: _Observation, part: str) -> str:
    """The part a file is made from, named; never a silent pick among several."""
    names = sorted(seen.parts)
    if part:
        if part not in seen.parts:
            _fail("invalid_input", f"no part named {part!r}; parts: {', '.join(names) or 'none'}")
        chosen = part
    elif len(names) == 1:
        chosen = names[0]
    elif not names:
        _fail("ambiguous_part", "the code made no named part; give the shape a name, e.g. body = box(40, 20, 10)")
    else:
        _fail("ambiguous_part", f"the code made {len(names)} parts ({', '.join(names)}); pass part= to choose one, "
                                "or join them with add() into one. Shapes named with a leading _ are helpers, not parts.")
    if seen.instances:
        _fail("ambiguous_part", f"the scene also has {seen.instances} instances, which a one-part file leaves out; "
                                "build the copies into the part (e.g. with array() or add()) instead of inst()")
    _geometry(seen.parts[chosen])
    return chosen


def _check_file(kind: str, body: bytes, headers: httpx.Headers) -> None:
    """Refuse an answer that is not the format asked for."""
    given = headers.get("content-type", "").split(";")[0].strip().lower()
    looks = {
        "3mf": body[:4] == b"PK\x03\x04", "png": body[:8] == _PNG, "glb": body[:4] == b"glTF",
        "step": body[:13] == b"ISO-10303-21;", "stl": len(body) >= 84, "obj": b"\x00" not in body[:4096],
        "svg": b"<svg" in body[:4096],
    }[kind]
    if given != CONTENT_TYPES[kind] or not looks:
        _fail("bad_answer", f"Sculta's answer is not a {kind} file")
    if kind == "png":
        _png_size(body)


def _png_size(body: bytes) -> tuple[int, int]:
    from PIL import Image

    try:
        with Image.open(io.BytesIO(body)) as image:
            image.verify()
            width, height = image.size
    except Exception:
        _fail("bad_answer", "Sculta's answer is not a png file")
    return width, height


def _worker_check(headers: httpx.Headers) -> str:
    closed = headers.get("x-forma-watertight") == "true"
    return (f"Sculta's check of the file: {'watertight' if closed else 'NOT watertight'}, "
            f"{headers.get('x-forma-nonmanifold', '?')} non-manifold edges, "
            f"{headers.get('x-forma-verts', '?')} vertices, {headers.get('x-forma-faces', '?')} faces.")


async def _save(kind: str, body: bytes, save_as: str) -> Path:
    """Write a new workspace file: to a private temporary name first, then
    linked to its name only if that name is still free."""
    path = _output_path(save_as, kind)
    core.sweep()
    temporary = core.WORK / f".sculta-{secrets.token_hex(8)}.part"
    try:
        with temporary.open("xb") as out:
            out.write(body)
        try:
            os.link(temporary, path)
        except FileExistsError:
            _fail("exists", f"there is already a file named {path.name!r} in the workspace; pick another name (nothing is replaced)")
    finally:
        temporary.unlink(missing_ok=True)
    _note(output_bytes=len(body))
    return path


def _saved(path: Path) -> str:
    return f"Saved {core.describe(path)}."


def _lifetime() -> str:
    return f"Workspace files are deleted after {core.KEEP_SECONDS // 3600} hours; download what should be kept."


# --- the tools --------------------------------------------------------------------


async def sculta_eval(code: str, unit: str = "mm") -> str:
    """Run a Sculta (Forma-Pipe) 3D modeling script and report each part: size, volume, watertightness, warnings. Strict mode, millimetres unless unit= says otherwise (mm, cm, m, um, in, ft). Saves nothing: sculta_export and sculta_preview make files. Read the language with sculta_spec first."""
    unit = _unit(unit)
    code = _code(code)
    seen = await _observe(code, unit)
    lines = [seen.text, ""]
    lines += [_describe(name, inv, unit) for name, inv in sorted(seen.parts.items())]
    lines.append("Nothing was saved; sculta_export and sculta_preview make files.")
    return "\n".join(lines)


@heavy_call
async def sculta_inspect(code: str = "", file: str = "", unit: str = "mm") -> str:
    """Measure a model: each part's size, volume, area, watertightness, open and non-manifold edges, shells, genus. Pass either code (a Sculta script, strict mode) or file (a .glb, .obj or .stl in the workspace, checked as it is). Millimetres unless unit= says otherwise."""
    unit = _unit(unit)
    if bool(code) == bool(file):
        _fail("invalid_input", "pass either code or file, not both and not neither")
    notes: list[str] = []
    if code:
        seen = await _observe(_code(code), unit)
    else:
        data, kind = _input_file(file)
        key = f"mesh.{kind}"
        # Not strict: a broken mesh is reported, not refused.
        seen = await _observe(f'mesh = load("{key}")\n', unit, strict=False,
                              assets={key: base64.b64encode(data).decode()})
        notes.append(f"{file} was read as it is, without strict checks.")
        notes.append("GLB is in metres and was converted to " + unit + "." if kind == "glb"
                     else f"STL and OBJ carry no unit; its numbers were read as {unit}.")
    lines = [_describe(name, inv, unit) for name, inv in sorted(seen.parts.items())] or ["No parts."]
    if seen.instances:
        lines.append(f"Also {seen.instances} instances (not measured here).")
    if seen.warnings:
        lines.append("Warnings: " + " | ".join(seen.warnings))
    return "\n".join(lines + notes)


@heavy_call
async def sculta_preview(code: str, unit: str = "mm", part: str = "", size: int = PREVIEW_SIZE, save_as: str = "") -> str:
    """Render a Sculta script to a PNG with four views (front, right, top, iso) into the workspace. One part: pass part= when the code makes several. size: 128 to 2048 pixels. Millimetres unless unit= says otherwise."""
    unit = _unit(unit)
    code = _code(code)
    if isinstance(size, bool) or not isinstance(size, int) or not 128 <= size <= 2048:
        _fail("invalid_input", "size must be 128 to 2048 pixels")
    _output_path(save_as, "png")
    _note(format="png")
    seen = await _observe(code, unit)
    chosen = _one_part(seen, part)
    answer = await _call("POST", "/v1/eval", payload=_eval_body(code, unit, "png", part=chosen, size=size),
                         limit=MAX_RESULT_BYTES)
    _check_file("png", answer.body, answer.headers)
    width, height = _png_size(answer.body)
    path = await _save("png", answer.body, save_as)
    lines = [_saved(path), f"{width} × {height} pixels: front, right, top and iso views.",
             _describe(chosen, seen.parts[chosen], unit)]
    if seen.warnings:
        lines.append("Warnings: " + " | ".join(seen.warnings))
    return "\n".join(lines + [_lifetime()])


@heavy_call
async def sculta_export(code: str, format: str = "3mf", unit: str = "mm", part: str = "", save_as: str = "") -> str:
    """Export a Sculta script's part as a file in the workspace: 3mf (default, carries the unit), stl, step, glb (always metres inside), obj or svg (a dimensioned drawing). One part: pass part= when the code makes several. Millimetres unless unit= says otherwise. For a picture use sculta_preview."""
    unit = _unit(unit)
    code = _code(code)
    kind = str(format).strip().lower().lstrip(".")
    if kind == "png":
        _fail("invalid_input", "for a picture use sculta_preview")
    if kind not in EXPORT_FORMATS:
        _fail("invalid_input", f"format must be one of {', '.join(EXPORT_FORMATS)}")
    _note(format=kind)
    _output_path(save_as, kind)
    seen = await _observe(code, unit)
    chosen = _one_part(seen, part)
    answer = await _call("POST", "/v1/eval", payload=_eval_body(code, unit, kind, part=chosen), limit=MAX_RESULT_BYTES)
    _check_file(kind, answer.body, answer.headers)
    path = await _save(kind, answer.body, save_as)
    lines = [_saved(path), _describe(chosen, seen.parts[chosen], unit), _worker_check(answer.headers)]
    if seen.warnings:
        lines.append("Warnings: " + " | ".join(seen.warnings))
    return "\n".join(lines + [_lifetime()])


@heavy_call
async def sculta_process(file: str, output_format: str = "3mf", unit: str = "mm", scale: float | list[float] | None = None,
                         center: bool = False, decimate: float = 0.0, target_faces: int = 0, size: int = PREVIEW_SIZE,
                         save_as: str = "") -> str:
    """Convert or clean up a mesh file in the workspace (.glb, .obj or .stl) and save the result as 3mf, stl, step, glb, obj, png or svg. Options: scale (one number or [x, y, z]), center (center it on X/Y and stand it on Z=0), decimate (keep this share of faces, 0.05 to 1), target_faces. GLB is read in metres and converted; STL and OBJ are read in unit= (default mm)."""
    data, kind = _input_file(file)
    out = str(output_format).strip().lower().lstrip(".")
    if out not in PROCESS_OUTPUTS:
        _fail("invalid_input", f"output_format must be one of {', '.join(PROCESS_OUTPUTS)}")
    unit = _unit(unit)
    body: dict[str, Any] = {"asset_base64": base64.b64encode(data).decode(), "input_format": kind,
                            "output_format": out, "unit": unit}
    if scale is not None:
        body["scale"] = _scale(scale)
    if center:
        body["center_z0"] = True
    # The worker quietly raises a share under 0.05 to 0.05; refuse it instead.
    if isinstance(decimate, bool) or _number(decimate) is None or not (decimate == 0 or 0.05 <= float(decimate) <= 1):
        _fail("invalid_input", "decimate must be a share of faces to keep, from 0.05 to 1 (0 leaves the mesh alone)")
    if decimate:
        body["decimate"] = float(decimate)
    if isinstance(target_faces, bool) or not isinstance(target_faces, int) or target_faces < 0:
        _fail("invalid_input", "target_faces must be a whole number of faces, or 0 for no target")
    if target_faces:
        body["target_faces"] = target_faces
    if out == "png":
        if isinstance(size, bool) or not isinstance(size, int) or not 128 <= size <= 2048:
            _fail("invalid_input", "size must be 128 to 2048 pixels")
        body["size"] = size
    _output_path(save_as, out)
    _note(format=out)
    answer = await _call("POST", "/v1/process", payload=body, limit=MAX_RESULT_BYTES)
    _check_file(out, answer.body, answer.headers)
    _note(verts=_whole(answer.headers.get("x-forma-verts")), faces=_whole(answer.headers.get("x-forma-faces")),
          watertight=answer.headers.get("x-forma-watertight") == "true",
          non_manifold_edges=_whole(answer.headers.get("x-forma-nonmanifold")))
    path = await _save(out, answer.body, save_as)
    read_as = ("GLB is in metres and was converted to " + unit + "." if kind == "glb"
               else f"STL and OBJ carry no unit; its numbers were read as {unit}.")
    return "\n".join([_saved(path), _worker_check(answer.headers), read_as, _lifetime()])


def _scale(scale: Any) -> float | list[float]:
    def one(value: Any) -> float:
        number = None if isinstance(value, bool) else _number(value)
        if number is None or abs(number) <= 1e-6:
            _fail("invalid_input", "scale must be a finite, non-zero number or a list of three, like [1, 1, 2]")
        return number

    if isinstance(scale, (list, tuple)):
        if len(scale) != 3:
            one(None)
        return [one(value) for value in scale]
    return one(scale)


async def sculta_spec(topic: str = "", start: int = 0, max_chars: int = core.DEFAULT_CHARS) -> str:
    """Read the Sculta (Forma-Pipe) modeling language: the core reference, or one topic: deform, curves, uv, normals, remesh, scene. Long text comes in windows; call again with start= for the rest."""
    chosen = str(topic).strip().lower()
    if chosen and chosen not in SPEC_TOPICS:
        _fail("invalid_input", f"topic must be one of {', '.join(SPEC_TOPICS)}, or empty for the core reference")
    answer = await _call("GET", "/spec", params={"topic": chosen} if chosen else None, limit=1 << 20)
    return core.clip(LAB_NOTES + answer.body.decode("utf-8", "replace"), max_chars, start)


SCULTA_TOOLS = [sculta_eval, sculta_preview, sculta_export, sculta_process, sculta_inspect, sculta_spec]


# --- for models_save ----------------------------------------------------------------


async def revision_outputs(code: str) -> tuple[bytes, bytes]:
    """The 3MF and PNG of one revision, made from the same source.
    Run three strict millimetre evaluations: inspection, 3MF and PNG.
    Compare the reported topology and check the 3MF's units and counts.
    Nothing is written here; a failed check raises before the caller writes."""
    code = _code(code)
    unit = _unit("mm")
    seen = await _observe(code, unit)
    names = sorted(seen.parts)
    if len(names) != 1:
        _fail("ambiguous_part", f"a saved model must be exactly one part; the code made {len(names)}"
                                f"{' (' + ', '.join(names) + ')' if names else ''}. Join them with add(), or name helpers with a leading _.")
    if seen.instances:
        _fail("ambiguous_part", f"a saved model must be exactly one part; the code also has {seen.instances} instances")
    name = names[0]
    inv = seen.parts[name]
    if not _closed(inv) or inv.get("non_manifold_edges") or inv.get("nan_verts") or not (_number(inv.get("volume")) or 0) > 0:
        _fail("not_printable", f"the part is not a closed solid ({_describe(name, inv, unit)})")
    if not seen.ok:
        _fail("not_printable", "Sculta's checks found problems: " + (" | ".join(seen.warnings) or "see sculta_eval"))
    _geometry(inv)

    made = await _call("POST", "/v1/eval", payload=_eval_body(code, unit, "3mf", part=name), limit=MAX_RESULT_BYTES)
    _check_file("3mf", made.body, made.headers)
    _check_matches("3MF", made.headers, inv)
    _check_3mf(made.body, inv, unit)

    shown = await _call("POST", "/v1/eval", payload=_eval_body(code, unit, "png", part=name, size=PREVIEW_SIZE),
                        limit=MAX_RESULT_BYTES)
    _check_file("png", shown.body, shown.headers)
    _check_matches("preview", shown.headers, inv)
    _note(format="3mf+png", output_bytes=len(made.body) + len(shown.body))
    return made.body, shown.body


def _check_matches(what: str, headers: httpx.Headers, inv: dict[str, Any]) -> None:
    same = (headers.get("x-forma-watertight") == "true" and headers.get("x-forma-nonmanifold") == "0"
            and headers.get("x-forma-verts") == str(inv.get("verts")) and headers.get("x-forma-faces") == str(inv.get("faces")))
    if not same:
        _fail("bad_answer", f"the {what} Sculta made does not match the checked part; nothing was saved")


def _check_3mf(body: bytes, inv: dict[str, Any], unit: str) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            info = archive.getinfo("3D/3dmodel.model")
            if info.file_size > MAX_RESULT_BYTES:
                _fail("too_large", "the 3MF model entry is too large; lower the detail and try again")
            with archive.open(info) as xml:
                model = xml.read(MAX_RESULT_BYTES + 1).decode("utf-8")
    except (zipfile.BadZipFile, KeyError, UnicodeDecodeError, OSError):
        _fail("bad_answer", "Sculta's answer is not a 3mf file")
    declared = re.search(r'<model\b[^>]*\bunit="([^"]+)"', model)
    if not declared or declared.group(1) != THREEMF_UNITS[unit]:
        _fail("bad_answer", f"the 3MF Sculta made does not declare {THREEMF_UNITS[unit]}; nothing was saved")
    if model.count("<vertex ") != inv.get("verts") or model.count("<triangle ") != inv.get("tris"):
        _fail("bad_answer", "the 3MF Sculta made does not match the checked part; nothing was saved")
