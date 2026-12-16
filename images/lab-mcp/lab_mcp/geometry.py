"""Geometry: mesh checks, CAD solids and Blender scenes on the lab's geometry worker.

The worker is the geometry service (images/geometry, internal protocol v1)
at GEOMETRY_WORKER_URL. With that absent or empty none of these tools is
registered, and a direct call answers that geometry is not set up. The
worker runs one job at a time in a short-lived process, reads no disk and
fetches nothing: every input file comes in the request, and every file it
makes comes back in the job's result, which it keeps for a while.

One tool per operation starts a job and gives its id; geometry_submit does
the same by operation name. geometry_status, geometry_result and
geometry_cancel follow a job by id. geometry_result writes the job's files
into the scratch workspace under names made from the job id, never over
another file; asked again, it finds the same files instead of writing
copies.

Like the Sculta tools, these are not an api_call service: the address is
fixed, the operation is one of the contract's and a job id is 32 hex
digits, so no caller-chosen address, path or code reaches the worker. A
large transfer (a submit with files, any result) holds the same one-at-a-time
slot as Sculta's heavy calls, so the process holds one large chain at most.

The examples in the descriptions are the contract's minimal ones where it
names one (geometry_inspect, cad_inspect, cad_export, blender_render); the
others show the shape of the inputs. The worker refuses a job it cannot run
with a short code, which the tools pass on; a log line keeps it only when it
is one of the protocol's own codes.

A submit is sent once. When its answer is lost or cannot be used, the tool
says the job may have started without its id; it neither sends it again nor
points at geometry_status, which needs that id. Every answer is asked for and
read uncompressed, its size bounded on the bytes that come over the wire, and
parsed as strict UTF-8 JSON only once its structure and nesting are known to
fit what protocol v1 writes.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import hashlib
import json
import math
import os
import re
import secrets
import stat
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Literal, NoReturn

import httpx

from . import core
from .core import ToolError
from .sculta import _HEAVY, RUN, _note

WORKER_URL = os.environ.get("GEOMETRY_WORKER_URL", "").strip().rstrip("/")

# Internal protocol v1's limits. A job takes 16 input files, 32 MiB
# together, and params up to 1 MiB as JSON, in a request of up to 48 MiB;
# its result has up to 32 files, 48 MiB together, a report up to 256 KiB
# and comes in an answer of up to 68 MiB.
MAX_INPUT_FILES = 16
MAX_INPUT_BYTES = 32 * 1024 * 1024
MAX_PARAMS_BYTES = 1024 * 1024
MAX_REQUEST_BYTES = 48 * 1024 * 1024
MAX_OUTPUT_FILES = 32
MAX_OUTPUT_BYTES = 48 * 1024 * 1024
MAX_REPORT_BYTES = 256 * 1024
MAX_RESPONSE_BYTES = 68 * 1024 * 1024
MAX_STATUS_BYTES = 64 * 1024  # job info and refusals are short
INLINE_REPORT_CHARS = core.DEFAULT_CHARS  # a longer report is saved as a workspace file
TIMEOUT = 120  # seconds for a request that carries files: a submit or a result
STATUS_TIMEOUT = 30  # seconds for a status or a cancel

STATES = ("running", "succeeded", "failed", "timed_out", "cancelled")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}")
_JOB_ID = re.compile(r"[0-9a-f]{32}")
_CODE = re.compile(r"[a-z][a-z0-9_.-]{0,63}")  # an error text short enough to pass on to the caller
# Internal protocol v1's error codes: the refusals it answers to a request,
# then the errors a job ends with. Only these reach a log line; any other text
# in an error field, though it has a code's shape, may be a file name or a key,
# and goes to the caller alone.
WORKER_ERRORS = frozenset({
    "invalid_json", "invalid_request", "length_required", "unknown_operation", "invalid_params", "invalid_file_name",
    "invalid_base64", "not_found", "method_not_allowed", "busy", "request_too_large", "params_too_large",
    "too_many_files", "files_too_large", "result_unavailable", "insufficient_memory", "memory_unknown",
    "start_failed", "shutting_down",
    "invalid_input", "engine_error", "engine_unavailable", "engine_crashed", "killed", "memory_limit",
    "invalid_report", "invalid_output", "output_too_large", "internal_error", "timeout", "cancelled",
})
_SAVED = "nothing was saved"
# What a submit says once it may have reached the worker but its answer is lost or cannot be used.
_LOST = ("the job may have started, but the job's id never came back, so it cannot be followed or fetched; nothing "
         "was retried. While such a job runs, the worker refuses a new one as busy.")

_JOB_NOTE = (
    "Starts a job on the lab's geometry worker and gives its id at once; then geometry_status(id) until it is "
    "not running, and geometry_result(id) for the report and the files it made (saved in the workspace). "
    "files: workspace file names (files_list), sent in the order given: ASCII letters, digits, _ . - only. "
    "params: a JSON object. Units are mm. A refused job names the problem with a short code."
)
_BOX_RECIPE = {"recipe": [{"op": "box", "size": [10, 20, 3]}]}
_BOX_SCENE = {"objects": [{"type": "box", "size": [10, 20, 3]}]}

# operation: (what it does, example files, example params)
OPERATIONS: dict[str, tuple[str, list[str], dict[str, Any]]] = {
    "geometry_inspect": ("Inspect one mesh (STL, OBJ, GLB or 3MF, with its build transforms and units): size, volume, "
                         "surface area, watertightness and components.", ["part.stl"], {}),
    "geometry_measure": ("Measure one mesh in mm: bounding box, size, volume, surface area and centre; params.sections "
                         "(each {axis, at}) adds cuts, params.points distances to the surface.", ["part.stl"], {}),
    "geometry_clearance": ("Measure the clearance between two meshes, in file order: state separated, contact, "
                           "interfering or indeterminate, the smallest gap, the overlap volume and whether one is "
                           "inside the other. indeterminate means the checks disagree or cannot decide (gap, volume "
                           "and containment null): it is not a fit and never passes. passes needs separated or "
                           "contact, a gap of at least params.min_gap_mm and no failed independent gap check in "
                           "controls.", ["a.stl", "b.stl"], {}),
    "geometry_collision": ("Move one mesh past another along a path, in file order (the fixed mesh, then the moving "
                           "one), and look for the first contact among sampled poses. params.motion is required: a "
                           "translate by a vector, or a rotate about an axis by an angle. clear means no checked pose "
                           "touched; only certified_clear proves the whole path free of contact. first_contact "
                           "brackets the first touching pose found, and its proven_first is false while an earlier "
                           "interval is left in uncertain_intervals.", ["fixed.stl", "moving.stl"],
                           {"motion": {"type": "translate", "vector": [0, 0, -10]}}),
    "geometry_assembly": ("Check meshes placed together as an assembly, in file order: each pair's state (separated, "
                          "contact, interfering or indeterminate), gap and overlap, and a summary counting each "
                          "state, indeterminate on its own. An indeterminate pair is not a fit: its below_min_gap "
                          "(against params.min_gap_mm) is null, not false.", ["base.stl", "lid.stl"], {}),
    "geometry_thickness": ("Sample the wall thickness of one mesh: the thinnest walls and where they are.",
                           ["part.stl"], {}),
    "geometry_printability": ("Check one mesh for 3D printing: bed contact, thin walls and overhangs, as findings.",
                              ["part.stl"], {}),
    "geometry_compare": ("Compare two revisions of a mesh, in file order (old, then new): what changed in size, volume "
                         "and shape. identical is true only when verified (every triangle of each mesh has a match "
                         "in the other within params.tolerance_mm), false when a measured deviation exceeds it, and "
                         "null (unknown) otherwise: sampled agreement alone is not verified identity.",
                         ["old.stl", "new.stl"], {}),
    "geometry_reference": ("Compare a mesh with a reference by their silhouettes, in file order (the mesh, then the "
                           "reference). The reference is a PNG or JPEG image or a second mesh; params.view picks the "
                           "side (front by default). Writes silhouette.png and overlay.png.",
                           ["part.stl", "reference.stl"], {}),
    "cad_evaluate": ("Build a parameterised CAD solid (CadQuery) from a JSON recipe of steps (boxes, holes, fillets, "
                     "booleans, transforms, profile extrusions) and report its size and volume.", [], _BOX_RECIPE),
    "cad_import": ("Read one STEP file (.step or .stp) alone and report its solid: size, volume, faces. Writes no "
                   "files; to change a STEP, send it with a recipe to another cad_* operation, where it is the "
                   "starting solid.", ["part.step"], {}),
    "cad_inspect": ("Inspect a CAD solid, from a recipe or a STEP file alone: size, volume, faces.", ["part.step"], {}),
    "cad_parameters": ("Check a recipe and list its named parameters (params.parameters, used in the recipe as "
                       "{\"param\": name}) with their values.", [],
                       {"parameters": {"width": 10}, "recipe": [{"op": "box", "size": [{"param": "width"}, 20, 3]}]}),
    "cad_section": ("Cut a CAD solid with a plane across an axis (params.axis, z by default) at params.offset mm (0 by "
                    "default) and report the section.", [], {**_BOX_RECIPE, "axis": "z", "offset": 1}),
    "cad_export": ("Export a CAD solid as STEP, STL and 3MF files.", [],
                   {"recipe": [{"op": "box", "size": [10, 20, 3]}], "formats": ["step", "stl", "3mf"]}),
    "blender_build": ("Build a Blender scene (.blend) from an editable JSON scene graph: meshes, curves, transforms, "
                      "modifiers, materials, cameras and lights.", [], _BOX_SCENE),
    "blender_inspect": ("Inspect a scene graph's geometry in Blender: objects, sizes, vertices and materials.", [],
                        _BOX_SCENE),
    "blender_render": ("Render a scene graph to a PNG with Cycles on the CPU.", [],
                       {"objects": [{"type": "box", "size": [10, 20, 3]}], "resolution": 128, "samples": 1}),
    "blender_multiview": ("Render views of a scene graph (params.views: front, right, top and iso by default; also "
                          "back and left) in each of params.modes (color, clay and wireframe by default), one PNG "
                          "each.", [], {**_BOX_SCENE, "views": ["front"], "samples": 1}),
    "blender_turntable": ("Render turntable frames around a scene graph (params.frames, 8 by default).", [],
                          {**_BOX_SCENE, "frames": 4, "resolution": 64, "samples": 1}),
    "blender_export": ("Export a scene graph as BLEND, GLB, OBJ or STL.", [], _BOX_SCENE),
}
Operation = Literal[tuple(OPERATIONS)]  # type: ignore[valid-type]

SERVICE_NOTE = (
    "Geometry (the lab's geometry worker, one job at a time): " + ", ".join(n for n in OPERATIONS if n.startswith("geometry_"))
    + " check meshes; " + ", ".join(n for n in OPERATIONS if n.startswith("cad_"))
    + " build, read, cut and export CAD solids (STEP, STL, 3MF); " + ", ".join(n for n in OPERATIONS if n.startswith("blender_"))
    + " build, inspect, render and export Blender scenes from a JSON scene graph. Each starts a job and gives its id; "
    "geometry_status, geometry_result (the report, and the files saved in the workspace with their sha256) and "
    "geometry_cancel follow it, and geometry_submit starts any of them by operation name. Inputs are workspace files "
    "and a params object; units are mm."
)


def enabled() -> bool:
    return bool(WORKER_URL)


def _fail(kind: str, message: str) -> NoReturn:
    _note(failure_kind=kind)
    raise ToolError(message)


def _size(count: int) -> str:
    return f"{count >> 20} MB" if count >= 1 << 20 else f"{count} bytes"


def _worker() -> str:
    """The worker's base address, or a refusal when the server has none."""
    url = WORKER_URL
    try:
        parsed = httpx.URL(url) if url else None
    except (httpx.InvalidURL, TypeError, ValueError):
        parsed = None
    if (parsed is None or parsed.scheme not in ("http", "https") or not parsed.host or parsed.userinfo
            or parsed.query or parsed.fragment):
        _fail("disabled", "geometry is not set up on this server (GEOMETRY_WORKER_URL is empty or not an http address)")
    return url


@contextlib.contextmanager
def _heavy(needed: bool = True) -> Iterator[None]:
    """The one large-transfer slot this process shares with Sculta's heavy calls."""
    if not needed:
        yield
        return
    if not _HEAVY.acquire(blocking=False):
        _fail("busy", "lab-mcp is busy moving another large file (a Sculta or geometry job); try again when it finishes")
    try:
        yield
    finally:
        _HEAVY.release()


# --- checking what goes out --------------------------------------------------------


def _plain(name: Any) -> bool:
    """A flat name the worker takes, and one the workspace keeps as it is."""
    if not isinstance(name, str) or not _NAME.fullmatch(name) or ".." in name:
        return False
    try:
        return core.safe_name(name) == name
    except ToolError:
        return False


def _job_id(job_id: Any) -> str:
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
        _fail("invalid_input", "id must be the job id a geometry tool gave: 32 lowercase hex digits")
    _note(job_ref=_ref(job_id))
    return job_id


def _ref(job_id: str) -> str:
    """What the log keeps of a job id: enough to join one job's lines, not enough to fetch its result."""
    return hashlib.sha256(job_id.encode()).hexdigest()[:16]


def _params(params: Any) -> bytes:
    if params is None:
        params = {}
    if not isinstance(params, dict):
        _fail("invalid_input", 'params must be a JSON object, e.g. {} or {"recipe": [...]}')
    try:
        data = json.dumps(params, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    except (TypeError, ValueError, RecursionError):
        _fail("invalid_input", "params must be finite JSON: numbers, text, true/false, null, lists and objects "
                               "(no NaN or infinity)")
    if len(data) > MAX_PARAMS_BYTES:
        _fail("too_large", f"params come to {len(data)} bytes as JSON, over the {_size(MAX_PARAMS_BYTES)} a job takes")
    _note(params_bytes=len(data))
    return data


def _inputs(files: Any) -> list[tuple[str, Path]]:
    """The workspace files to send, checked before any is read."""
    if files is None:
        files = []
    if not isinstance(files, (list, tuple)) or not all(isinstance(name, str) for name in files):
        _fail("invalid_input", 'files must be a list of workspace file names, e.g. ["part.stl"]')
    if len(files) > MAX_INPUT_FILES:
        _fail("too_large", f"a job takes at most {MAX_INPUT_FILES} files")
    folded: dict[str, str] = {}
    staged: list[tuple[str, Path]] = []
    total = 0
    for name in files:
        if not _plain(name):
            _fail("invalid_input", "file names for the geometry worker are 1 to 120 ASCII letters, digits, _ . or -, "
                                   f"starting with a letter or digit and without '..'; {name!r} is not one")
        if name in folded.values():
            _fail("invalid_input", f"{name!r} is listed more than once")
        if name.casefold() in folded:
            _fail("invalid_input", f"{folded[name.casefold()]!r} and {name!r} differ only in case; the worker would "
                                   "take them for one file")
        folded[name.casefold()] = name
        try:
            path = core.work_path(name, must_exist=True)
        except ToolError:
            _note(failure_kind="invalid_input")
            raise
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode):
            _fail("invalid_input", f"{name} is not a plain file in the workspace")
        total += info.st_size
        if total > MAX_INPUT_BYTES:
            _fail("too_large", f"the files come to more than {_size(MAX_INPUT_BYTES)}, the most one job takes")
        staged.append((name, path))
    return staged


def _read_input(name: str, path: Path, budget: int) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        _fail("invalid_input", f"{name} is not a plain file in the workspace")
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            _fail("invalid_input", f"{name} is not a plain file in the workspace")
        data = stream.read(budget + 1)
    if len(data) > budget:
        _fail("too_large", f"the files come to more than {_size(MAX_INPUT_BYTES)}, the most one job takes")
    return data


def _request_body(operation: str, params: bytes, inputs: list[tuple[str, Path]]) -> bytes:
    """POST /v1/jobs's body, built one file at a time: each is read, encoded and
    added, so only the body and one file are in memory at once."""
    parts = [b'{"operation":', json.dumps(operation).encode(), b',"params":', params, b',"files":{']
    size = sum(map(len, parts)) + 2
    read = 0
    for index, (name, path) in enumerate(inputs):
        data = _read_input(name, path, MAX_INPUT_BYTES - read)
        read += len(data)
        encoded = base64.b64encode(data)
        del data
        entry = [b"," if index else b"", json.dumps(name).encode(), b':"', encoded, b'"']
        size += sum(map(len, entry))
        if size > MAX_REQUEST_BYTES:
            _fail("too_large", f"the request would be over the geometry worker's limit of {_size(MAX_REQUEST_BYTES)}; "
                               "send fewer or smaller files")
        parts += entry
    parts.append(b"}}")
    _note(input_files=len(inputs), input_bytes=read)
    return b"".join(parts)


# --- the wire -------------------------------------------------------------------------


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(f"not finite: {name}")


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"not finite: {text}")
    return value


class _Repeated(ValueError):
    """An object with a key twice: the worker never writes one."""


class _TooMuch(ValueError):
    """More JSON structure than any answer of protocol v1 holds."""


class _TooDeep(ValueError):
    """JSON nested deeper than any answer of protocol v1."""


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            raise _Repeated("a key is repeated")
        found[key] = value
    return found


_DECODER = json.JSONDecoder(object_pairs_hook=_unique, parse_constant=_reject_constant, parse_float=_finite)
# One JSON string with its escapes (an unterminated one runs to the end, so no
# start is tried twice), or one structural character. Possessive, so linear.
_ITEM = re.compile(rb'"[^"\\]*+(?:\\.[^"\\]*+)*+(?:"|\\?\Z)|[\[\]{},:]', re.DOTALL)
_OPEN, _CLOSE = frozenset(b"[{"), frozenset(b"]}")
# The worker refuses a report nested deeper than this (protocol MAX_PARAMS_DEPTH,
# the report itself at depth 1); an answer holds the report one level down.
MAX_REPORT_DEPTH = 64


def _shape(data: bytes | bytearray) -> None:
    """Refuse, before anything is parsed, an answer with more strings and
    structural characters, or deeper nesting, than protocol v1 writes. Each
    of these items takes at least one byte of the worker's compact report or
    is part of the answer's frame (its fields, and four per file), so a valid
    answer always passes, whatever it holds in its strings."""
    budget = MAX_REPORT_BYTES + 64 + 4 * MAX_OUTPUT_FILES
    depth = 0
    for count, item in enumerate(_ITEM.finditer(data), 1):
        if count > budget:
            raise _TooMuch("more JSON structure than protocol v1 allows")
        first = data[item.start()]
        if first in _OPEN:
            depth += 1
            if depth > MAX_REPORT_DEPTH + 1:
                raise _TooDeep("nested deeper than protocol v1 allows")
        elif first in _CLOSE:
            depth -= 1


def _decode(data: bytes | bytearray) -> Any:
    """An answer as protocol v1 writes it: strict UTF-8 JSON, no key twice,
    finite numbers, its structure bounded before it is parsed."""
    _shape(data)
    return _DECODER.decode(data.decode("utf-8"))


def _bad_answer(what: str, then: str = _SAVED) -> NoReturn:
    _fail("bad_answer", f"unexpected answer from the geometry worker: {what}; {then}")


def _json(data: bytes | bytearray, then: str = _SAVED) -> Any:
    try:
        return _decode(data)
    except _TooMuch:
        _fail("too_large", f"the geometry worker's answer holds more JSON structure than protocol v1 allows; {then}")
    except _TooDeep:
        _bad_answer("it is nested deeper than protocol v1 allows", then)
    except UnicodeDecodeError:
        _bad_answer("it is not UTF-8", then)
    except _Repeated:
        _bad_answer("it is not strict JSON: a key is repeated", then)
    except (ValueError, RecursionError):
        _bad_answer("it is not finite JSON", then)


def _code(data: bytes | bytearray) -> str | None:
    """The worker's error text, when it is short enough to pass on to the caller."""
    try:
        found = _decode(data)
    except (ValueError, RecursionError):
        return None
    code = found.get("error") if isinstance(found, dict) else None
    return code if isinstance(code, str) and _CODE.fullmatch(code) else None


def _logged_code(code: Any) -> str | None:
    """What a log line keeps of a worker's error: one of the protocol's codes, or nothing."""
    return code if isinstance(code, str) and code in WORKER_ERRORS else None


def _identity(response: httpx.Response) -> bool:
    """Whether the answer's body is sent as it is, the only form every request asks for."""
    codings = [part.strip().lower() for value in response.headers.get_list("content-encoding")
               for part in value.split(",")]
    return all(coding in ("", "identity") for coding in codings)


async def _read(response: httpx.Response, limit: int, strict: bool, then: str = _SAVED) -> bytearray:
    """The body as it came over the wire, up to limit bytes: never unpacked, so
    the bound holds on what is read. Over the limit, a strict read refuses
    the answer and any other keeps the start of it."""
    declared = response.headers.get("content-length", "")
    if strict and declared.isdigit() and int(declared) > limit:
        _fail("too_large", f"the geometry worker's answer is larger than {_size(limit)}; {then}")
    body = bytearray()
    try:
        async for chunk in response.aiter_raw():  # leaving the stream's context closes it
            body += chunk
            if len(body) > limit:
                break
    except httpx.StreamConsumed:
        # An answer an in-memory test transport made is read whole as it is built.
        body = bytearray(response.content)
    if len(body) > limit:
        if strict:
            _fail("too_large", f"the geometry worker's answer is larger than {_size(limit)}; {then}")
        del body[limit:]
    return body


# A request that failed with one of these never reached the worker.
_UNSENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, httpx.UnsupportedProtocol)


def _unanswered(exc: BaseException, timeout: float, starts: bool) -> NoReturn:
    """A request whose answer never came, or broke off before it was whole."""
    timed_out = isinstance(exc, (TimeoutError, httpx.TimeoutException))
    kind = "timeout" if timed_out else "unreachable"
    if timed_out:
        said = f"the geometry worker did not answer in time ({timeout} s)"
    else:
        said = f"cannot reach the geometry worker ({type(exc).__name__}); it may be down or restarting"
    if not starts:
        _fail(kind, said + ("; geometry_status tells whether the job still runs" if timed_out else ""))
    if isinstance(exc, _UNSENT):
        _fail(kind, f"{said}; the job did not start")
    if not timed_out:
        said = f"the connection to the geometry worker broke ({type(exc).__name__})"
    _fail(kind, f"{said}: {_LOST}")


async def _call(method: str, path: str, *, body: bytes | None = None, limit: int | None = None,
                timeout: float | None = None, job: bool = True, starts: bool = False) -> Any:
    """One worker request with a Content-Length, no redirects and a bounded,
    uncompressed answer. A refusal becomes a ToolError here; an answer is
    decoded JSON. starts: the request starts a job, so an answer that is lost
    or cannot be used once the request may have reached the worker says the
    job may have started. Nothing is sent twice."""
    base = _worker()
    limit = MAX_STATUS_BYTES if limit is None else limit
    timeout = STATUS_TIMEOUT if timeout is None else timeout
    then = _LOST if starts else _SAVED
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    run = RUN.get()
    if run is not None:
        run.pop("worker_status", None)
        run["requests"] = run.get("requests", 0) + 1
    status: int | None = None
    ok = False
    data = bytearray()
    try:
        async with asyncio.timeout(timeout):
            async with core.client().stream(method, base + path, content=body, headers=headers, follow_redirects=False,
                                             timeout=httpx.Timeout(timeout, connect=10)) as response:
                status = response.status_code
                _note(worker_status=status)
                ok = 200 <= status < 300
                if ok:
                    if not _identity(response):
                        _bad_answer("it is compressed, though an uncompressed answer was asked for", then)
                    data = await _read(response, limit, strict=True, then=then)
                elif _identity(response):
                    data = await _read(response, MAX_STATUS_BYTES, strict=False)
    except (TimeoutError, httpx.HTTPError) as exc:
        if status is None or ok:
            _unanswered(exc, timeout, starts)
        # A refusal whose explanation broke off or came late is still a refusal, without its code.
    if ok:
        return _json(data, then)
    code = _code(data)
    _note(worker_error=_logged_code(code))
    said = f": {code}" if code else ""
    if status == 404 and job:
        _fail("not_found", "no job with that id on the geometry worker: the id is wrong, or the job's result has expired")
    if status == 409:
        _fail("busy", "the geometry worker is busy receiving another submission or running another job (it takes one "
                      "at a time); try again when that is done")
    if status == 503:
        _fail("admission", "the geometry worker has no room for this job right now (memory or disk); try again later "
                           "or with smaller files")
    if status == 413:
        _fail("too_large", f"the geometry worker refused the job as too large (files up to {_size(MAX_INPUT_BYTES)} "
                           f"together, params up to {_size(MAX_PARAMS_BYTES)})")
    if status == 400:
        _fail("rejected", f"the geometry worker refused the job{said}")
    _fail("worker_error", f"the geometry worker answered HTTP {status}{said}")


def _job(data: Any, *, job_id: str | None = None, operation: str | None = None, then: str = _SAVED) -> dict[str, Any]:
    """The id, state and operation of a job answer, checked against what was asked."""
    if not isinstance(data, dict):
        _bad_answer("it is not a job", then)
    found, state, op = data.get("id"), data.get("state"), data.get("operation")
    if not isinstance(found, str) or not _JOB_ID.fullmatch(found) or (job_id is not None and found != job_id):
        _bad_answer("the job id is not the one asked for", then)
    if not isinstance(state, str) or state not in STATES:
        _bad_answer("the job state is not one of " + ", ".join(STATES), then)
    if not isinstance(op, str) or op not in OPERATIONS or (operation is not None and op != operation):
        _bad_answer("the job's operation is not the one asked for", then)
    _note(job_ref=_ref(found), operation=op, state=state)
    shown: dict[str, Any] = {"id": found, "state": state, "operation": op}
    error = data.get("error")
    if isinstance(error, str) and _CODE.fullmatch(error):
        _note(worker_error=_logged_code(error))
        shown["error"] = error
    return shown


def _next(job: dict[str, Any]) -> str:
    quoted = json.dumps(job["id"])
    if job["state"] == "running":
        return (f"geometry_status(id={quoted}) until the state is not running, then geometry_result(id={quoted}); "
                f"geometry_cancel(id={quoted}) stops it.")
    if job["state"] == "succeeded":
        return f"geometry_result(id={quoted}) shows the report and saves the files in the workspace."
    if job["state"] == "timed_out":
        return "The job ran out of time and made no result; try smaller inputs or lighter params in a new job."
    return "The job made no result; change the files or params and start a new job."


def _text(shown: dict[str, Any]) -> str:
    return json.dumps(shown, ensure_ascii=False)


# --- results ----------------------------------------------------------------------------


def _result_parts(data: dict[str, Any]) -> tuple[dict[str, Any], bytes, list[tuple[str, bytes]]]:
    """A finished job's report and files, every one checked and decoded before
    anything is written: a bad answer leaves the workspace as it was."""
    report = data.get("report")
    if not isinstance(report, dict):
        _bad_answer("its report is not a JSON object")
    try:
        report_json = json.dumps(report, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    except UnicodeEncodeError:  # a lone surrogate escape, which the worker never writes
        _bad_answer("its report is not UTF-8 text")
    if len(report_json) > MAX_REPORT_BYTES:
        _fail("too_large", f"the job's report is larger than {_size(MAX_REPORT_BYTES)}; nothing was saved")
    _note(report_bytes=len(report_json))
    files = data.get("files")
    if not isinstance(files, dict):
        _bad_answer("its files are not a map of names to base64")
    if len(files) > MAX_OUTPUT_FILES:
        _fail("too_large", f"the job made more than {MAX_OUTPUT_FILES} files; nothing was saved")
    folded: set[str] = set()
    estimate = 0
    for name, encoded in files.items():
        if not _plain(name) or name.casefold() in folded:
            _bad_answer("an unsafe file name")
        folded.add(name.casefold())
        if not isinstance(encoded, str):
            _bad_answer("a file that is not base64")
        estimate += len(encoded) // 4 * 3 - encoded[-2:].count("=")
    if estimate > MAX_OUTPUT_BYTES:
        _fail("too_large", f"the job's files are larger than {_size(MAX_OUTPUT_BYTES)} together; nothing was saved")
    outputs: list[tuple[str, bytes]] = []
    total = 0
    for name in list(files):
        try:
            blob = base64.b64decode(files.pop(name), validate=True)
        except (binascii.Error, ValueError):
            _bad_answer("a file that is not base64")
        total += len(blob)
        if total > MAX_OUTPUT_BYTES:
            _fail("too_large", f"the job's files are larger than {_size(MAX_OUTPUT_BYTES)} together; nothing was saved")
        outputs.append((name, blob))
    _note(output_files=len(outputs), output_bytes=total)
    return report, report_json, outputs


def _fit(prefix: str, name: str) -> str:
    """prefix + name, when that fits the 120 characters the worker takes back
    as an input name. A longer name is shortened to prefix + "_" + 12 hex of
    the whole name's sha256 + "-" + the name's end (its extension): names that
    end alike stay apart, each is named the same on every fetch, and none
    meets a name that fits, as a worker name never starts with "_"."""
    if len(prefix) + len(name) <= 120:
        return prefix + name
    head = f"{prefix}_{hashlib.sha256(name.encode()).hexdigest()[:12]}-"
    return head + name[len(head) - 120:]


def _same(path: Path, blob: bytes, digest: str) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_size != len(blob):
        return False
    found = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            found.update(chunk)
    return found.hexdigest() == digest


def _keep(primary: str, alternate: Callable[[str], str], blob: bytes) -> tuple[Path, str, bool]:
    """A workspace file holding blob: the one already there under the job's
    name or an alternate, or a new one linked into a free name. Nothing is
    replaced. Returns the path, the sha256 and whether it was written now."""
    digest = hashlib.sha256(blob).hexdigest()
    target = core.WORK / primary
    if _same(target, blob, digest):
        return target, digest, False
    shape = re.compile(re.escape(alternate("@@@@@@")).replace("@@@@@@", "[0-9a-f]{6}"))
    for other in sorted(core.WORK.iterdir()):
        if shape.fullmatch(other.name) and _same(other, blob, digest):
            return other, digest, False
    temporary = core.WORK / f".geometry-{secrets.token_hex(8)}.part"
    try:
        with temporary.open("xb") as out:
            out.write(blob)
        for name in [primary] + [alternate(secrets.token_hex(3)) for _ in range(8)]:
            path = core.WORK / name
            try:
                os.link(temporary, path)
            except FileExistsError:
                if _same(path, blob, digest):
                    return path, digest, False
                continue
            return path, digest, True
    except OSError as exc:
        _fail("workspace_error", f"could not write the job's files into the workspace ({type(exc).__name__})")
    finally:
        temporary.unlink(missing_ok=True)
    _fail("exists", "every name for this file is taken in the workspace; nothing was replaced")


def _entry(path: Path, digest: str, new: bool, **extra: Any) -> dict[str, Any]:
    return {"name": path.name, **extra, "bytes": path.stat().st_size, "sha256": digest,
            "saved": "new" if new else "already in the workspace", "url": f"{core.PUBLIC_URL}/files/{path.name}"}


# --- the tools ----------------------------------------------------------------------------


async def _submit(operation: Any, params: Any, files: Any) -> str:
    _worker()
    if not isinstance(operation, str) or operation not in OPERATIONS:
        _fail("invalid_input", "operation must be one of: " + ", ".join(OPERATIONS))
    _note(operation=operation)
    params_json = _params(params)
    inputs = _inputs(files)
    with _heavy(bool(inputs)):
        body = _request_body(operation, params_json, inputs)
        _note(request_bytes=len(body))
        data = await _call("POST", "/v1/jobs", body=body, timeout=TIMEOUT, job=False, starts=True)
        del body
    job = _job(data, operation=operation, then=_LOST)
    return _text({**job, "next": _next(job)})


async def geometry_submit(operation: Operation, params: dict[str, Any] | None = None, files: list[str] | None = None) -> str:
    """Start a job on the lab's geometry worker by operation name: any geometry_*, cad_* or blender_* operation, the same as calling that tool. files: workspace file names, sent in the order given; params: a JSON object. Gives the job's id, state and operation; then geometry_status(id) and geometry_result(id). Example: geometry_submit(operation="cad_export", params={"recipe":[{"op":"box","size":[10,20,3]}],"formats":["step","stl","3mf"]})."""
    return await _submit(operation, params, files)


async def geometry_status(id: str) -> str:
    """The state of a geometry job by its id: running, succeeded, failed (with a short error code), timed_out or cancelled. Safe to repeat. Example: geometry_status(id="<the 32 hex digits the starting tool gave>")."""
    _worker()
    job_id = _job_id(id)
    job = _job(await _call("GET", f"/v1/jobs/{job_id}"), job_id=job_id)
    return _text({**job, "next": _next(job)})


async def geometry_result(id: str) -> str:
    """The result of a finished geometry job by its id: its report and its files, saved in the workspace under names made from the job id, each with its size and sha256. Nothing in the workspace is replaced, and asking again finds the same files instead of writing copies. A running job has no result yet; the worker keeps results for a while only. Example: geometry_result(id="<the 32 hex digits the starting tool gave>")."""
    _worker()
    job_id = _job_id(id)
    with _heavy():
        data = await _call("GET", f"/v1/jobs/{job_id}/result", limit=MAX_RESPONSE_BYTES, timeout=TIMEOUT)
        job = _job(data, job_id=job_id)
        if job["state"] != "succeeded":
            return _text({**job, "next": _next(job)})
        report, report_json, outputs = _result_parts(data)
        del data
        core.sweep()
        stem = f"geo-{job_id[:12]}"
        files, saved, reused = [], 0, 0
        for name, blob in outputs:
            path, digest, new = _keep(_fit(f"{stem}-", name), lambda token, n=name: _fit(f"{stem}.{token}-", n), blob)
            saved, reused = saved + new, reused + (not new)
            files.append(_entry(path, digest, new, **{"from": name}))
        _note(saved_files=saved, reused_files=reused)
        shown: dict[str, Any] = {**job, "files": files}
        if len(report_json.decode()) <= INLINE_REPORT_CHARS:
            shown["report"] = report
        else:
            path, digest, new = _keep(f"{stem}.report.json", lambda token: f"{stem}.{token}.report.json", report_json)
            shown["report_file"] = _entry(path, digest, new)
    shown["next"] = (f"The files are in the workspace (files_list) and are deleted after {core.KEEP_SECONDS // 3600} "
                     "hours; download what should be kept. Geometry tools take them back as inputs by these names.")
    return _text(shown)


async def geometry_cancel(id: str) -> str:
    """Stop a running geometry job by its id and give its state afterwards; a finished job stays as it is. Example: geometry_cancel(id="<the 32 hex digits the starting tool gave>")."""
    _worker()
    job_id = _job_id(id)
    job = _job(await _call("POST", f"/v1/jobs/{job_id}/cancel", body=b"{}"), job_id=job_id)
    return _text({**job, "next": _next(job)})


def _operation_tool(operation: str) -> Callable[..., Any]:
    summary, files, params = OPERATIONS[operation]

    async def start(params: dict[str, Any] | None = None, files: list[str] | None = None) -> str:
        return await _submit(operation, params, files)

    example = f"Example: {operation}(files={json.dumps(files)}, params={json.dumps(params, separators=(',', ':'))})."
    start.__name__ = start.__qualname__ = operation
    start.__doc__ = f"{summary} {_JOB_NOTE} {example}"
    return start


geometry_inspect = _operation_tool("geometry_inspect")
geometry_measure = _operation_tool("geometry_measure")
geometry_clearance = _operation_tool("geometry_clearance")
geometry_collision = _operation_tool("geometry_collision")
geometry_assembly = _operation_tool("geometry_assembly")
geometry_thickness = _operation_tool("geometry_thickness")
geometry_printability = _operation_tool("geometry_printability")
geometry_compare = _operation_tool("geometry_compare")
geometry_reference = _operation_tool("geometry_reference")
cad_evaluate = _operation_tool("cad_evaluate")
cad_import = _operation_tool("cad_import")
cad_inspect = _operation_tool("cad_inspect")
cad_parameters = _operation_tool("cad_parameters")
cad_section = _operation_tool("cad_section")
cad_export = _operation_tool("cad_export")
blender_build = _operation_tool("blender_build")
blender_inspect = _operation_tool("blender_inspect")
blender_render = _operation_tool("blender_render")
blender_multiview = _operation_tool("blender_multiview")
blender_turntable = _operation_tool("blender_turntable")
blender_export = _operation_tool("blender_export")

GEOMETRY_TOOLS = [
    geometry_submit, geometry_status, geometry_result, geometry_cancel,
    geometry_inspect, geometry_measure, geometry_clearance, geometry_collision, geometry_assembly, geometry_thickness,
    geometry_printability, geometry_compare, geometry_reference,
    cad_evaluate, cad_import, cad_inspect, cad_parameters, cad_section, cad_export,
    blender_build, blender_inspect, blender_render, blender_multiview, blender_turntable, blender_export,
]
TOOL_NAMES = frozenset(fn.__name__ for fn in GEOMETRY_TOOLS)


def registered_tools() -> list[Callable[..., Any]]:
    """The tools to register: all of them with a worker address, none without."""
    return list(GEOMETRY_TOOLS) if enabled() else []
