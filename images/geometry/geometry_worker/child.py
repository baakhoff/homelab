"""The child side of one job: limits, the engine call, and the result file.

The supervisor starts this in a fresh process (see supervisor.child_command)
with a scrubbed environment, the job's work directory as its cwd, and a new
session, so the job and everything it starts form one process group. The
child reads request.json, written by the supervisor, imports the one engine
the operation names, and writes result.json:

    {"ok": true, "report": {...}}
    {"ok": false, "error": "<code>", "exception": "<type name>"}

Engines are imported by fixed names only; nothing is imported by a name
taken from a request.
"""

from __future__ import annotations

import os
import pathlib
import re
import resource

from . import protocol

FILE_SIZE_LIMIT = 512 * 1024 * 1024
OPEN_FILES_LIMIT = 1024
TYPE_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")


def _engine(name: str):
    if name == "mesh":
        from . import mesh as module
    elif name == "cad":
        from . import cad as module
    elif name == "art":
        from . import art as module
    else:
        raise LookupError("unknown engine")
    return module


def _lower(kind: int, value: int) -> None:
    soft, hard = resource.getrlimit(kind)
    if hard != resource.RLIM_INFINITY:
        value = min(value, hard)
    resource.setrlimit(kind, (value, value))


def apply_limits(limits: dict) -> None:
    """Per-process bounds that back up the supervisor's watchdog."""
    cpus = int(limits["cpus"])
    cpu_seconds = int(limits["timeout_seconds"]) * cpus + 5
    _lower(resource.RLIMIT_CORE, 0)
    _lower(resource.RLIMIT_CPU, cpu_seconds)
    _lower(resource.RLIMIT_FSIZE, FILE_SIZE_LIMIT)
    _lower(resource.RLIMIT_NOFILE, OPEN_FILES_LIMIT)


def _type_name(exc: BaseException) -> str:
    name = type(exc).__name__
    return name if TYPE_NAME_RE.fullmatch(name) else "Exception"


def _failure(code: str, exc: BaseException | None = None) -> dict:
    document: dict = {"ok": False, "error": code}
    if exc is not None:
        document["exception"] = _type_name(exc)
    return document


def _run(job: pathlib.Path, spec: dict) -> dict:
    try:
        engine = _engine(spec["engine"])
    except ImportError as exc:
        return _failure("engine_unavailable", exc)
    inputs = {name: job / "in" / name for name in spec["inputs"]}
    try:
        report = engine.run(spec["operation"], spec["params"], inputs, job / "out")
    except ValueError as exc:
        return _failure("invalid_input", exc)
    except MemoryError as exc:
        return _failure("memory_limit", exc)
    except ImportError as exc:
        return _failure("engine_unavailable", exc)
    except BaseException as exc:  # noqa: BLE001 - any engine failure becomes a code
        return _failure("engine_error", exc)
    if not isinstance(report, dict):
        return _failure("invalid_report")
    try:
        protocol.check_json_value(report)
        size = len(protocol.dumps(report))
    except (ValueError, UnicodeEncodeError) as exc:
        return _failure("invalid_report", exc)
    if size > protocol.MAX_REPORT_BYTES:
        return _failure("invalid_report")
    return {"ok": True, "report": report}


def _write_result(job: pathlib.Path, document: dict) -> None:
    data = protocol.dumps(document)
    temporary = job / "result.json.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
    os.replace(temporary, job / "result.json")


def main(job_dir: str) -> int:
    job = pathlib.Path(job_dir)
    with open(job / "request.json", "rb") as handle:
        spec = protocol.loads_strict(handle.read())
    apply_limits(spec["limits"])
    document = _run(job, spec)
    _write_result(job, document)
    return 0
