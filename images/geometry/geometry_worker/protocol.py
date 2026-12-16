"""The wire protocol: limits, strict JSON, file names and the job request schema.

Standard library only, imported by the supervisor and by each job's child.
"""

from __future__ import annotations

import binascii
import dataclasses
import json
import math
import re
from typing import Any

from . import config

MIB = 1024 * 1024

MAX_INPUT_FILES = 16
MAX_INPUT_BYTES = 32 * MIB
MAX_PARAMS_BYTES = 1 * MIB
MAX_REQUEST_BYTES = 48 * MIB
MAX_OUTPUT_FILES = 32
MAX_OUTPUT_BYTES = 48 * MIB
MAX_REPORT_BYTES = 256 * 1024
MAX_RESPONSE_BYTES = 68 * MIB
MAX_PARAMS_DEPTH = 64
# Each "," "[" "{" in a valid request is one byte of its params or one of the
# few its envelope needs (the outer object, three members, the files object
# and its 16 entries), so a body with more is refused before it is parsed.
MAX_STRUCTURE = MAX_PARAMS_BYTES + MAX_INPUT_FILES + 3

NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}")
ERROR_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,47}")
JOB_ID_RE = re.compile(r"[0-9a-f]{32}")

REQUEST_KEYS = frozenset({"operation", "params", "files"})


class ApiError(Exception):
    """An answer to the caller: an HTTP status and a short code, nothing else."""

    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


@dataclasses.dataclass(frozen=True)
class JobRequest:
    operation: str
    params: dict
    params_json: bytes  # compact UTF-8 JSON, exactly what the child reads back
    files: list[tuple[str, bytes]]  # in the order the request listed them


def check_name(name: object) -> bool:
    """A file name the worker accepts, for inputs and outputs alike."""
    return isinstance(name, str) and NAME_RE.fullmatch(name) is not None and ".." not in name


def names_alias(names: list[str]) -> bool:
    """True when two names differ only by letter case."""
    folded = [name.casefold() for name in names]
    return len(set(folded)) != len(folded)


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _no_constant(name: str) -> Any:
    raise ValueError("non-finite number")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite number")
    return value


def loads_strict(text: str | bytes) -> Any:
    """json.loads that refuses duplicate keys, NaN, Infinity and overflowing floats."""
    return json.loads(
        text,
        object_pairs_hook=_no_duplicates,
        parse_constant=_no_constant,
        parse_float=_finite_float,
    )


def dumps(value: Any) -> bytes:
    """Compact UTF-8 JSON; refuses non-finite numbers and unpaired surrogates."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def check_json_value(value: Any, max_depth: int = MAX_PARAMS_DEPTH) -> None:
    """Raise ValueError unless value is plain, finite JSON data with string keys.

    Tuples are accepted as lists. Checked iteratively, so depth is bounded
    without recursion.
    """
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if depth > max_depth:
            raise ValueError("too deeply nested")
        if item is None or isinstance(item, (bool, int, str)):
            continue
        if isinstance(item, float):
            if not math.isfinite(item):
                raise ValueError("non-finite number")
            continue
        if isinstance(item, dict):
            for key, child in item.items():
                if not isinstance(key, str):
                    raise ValueError("non-string key")
                stack.append((child, depth + 1))
            continue
        if isinstance(item, (list, tuple)):
            stack.extend((child, depth + 1) for child in item)
            continue
        raise ValueError("not JSON data")


def _decoded_length(text: str) -> int:
    if len(text) % 4:
        raise ApiError(400, "invalid_base64")
    return len(text) // 4 * 3 - len(text[-2:]) + len(text[-2:].rstrip("="))


def parse_job_request(body: bytes) -> JobRequest:
    """Validate a POST /v1/jobs body. Raises ApiError with the status to answer."""
    if len(body) > MAX_REQUEST_BYTES:
        raise ApiError(413, "request_too_large")
    if body.count(b",") + body.count(b"[") + body.count(b"{") > MAX_STRUCTURE:
        raise ApiError(413, "params_too_large")  # not one JSON value is built for it
    try:
        document = loads_strict(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ApiError(400, "invalid_json") from None
    if not isinstance(document, dict) or not set(document) <= REQUEST_KEYS:
        raise ApiError(400, "invalid_request")
    operation = document.get("operation")
    if not isinstance(operation, str):
        raise ApiError(400, "invalid_request")
    if operation not in config.OPERATIONS:
        raise ApiError(400, "unknown_operation")

    params = document.get("params", {})
    if not isinstance(params, dict):
        raise ApiError(400, "invalid_params")
    try:
        check_json_value(params)
        params_json = dumps(params)
    except (ValueError, UnicodeEncodeError):
        raise ApiError(400, "invalid_params") from None
    if len(params_json) > MAX_PARAMS_BYTES:
        raise ApiError(413, "params_too_large")

    files = document.get("files", {})
    if not isinstance(files, dict):
        raise ApiError(400, "invalid_request")
    if len(files) > MAX_INPUT_FILES:
        raise ApiError(413, "too_many_files")
    names = list(files)
    if not all(check_name(name) for name in names) or names_alias(names):
        raise ApiError(400, "invalid_file_name")
    total = 0
    for value in files.values():
        if not isinstance(value, str) or not value.isascii():
            raise ApiError(400, "invalid_base64")
        total += _decoded_length(value)
    if total > MAX_INPUT_BYTES:
        raise ApiError(413, "files_too_large")
    decoded: list[tuple[str, bytes]] = []
    for name, value in files.items():
        try:
            data = binascii.a2b_base64(value.encode("ascii"), strict_mode=True)
        except (binascii.Error, ValueError):
            raise ApiError(400, "invalid_base64") from None
        decoded.append((name, data))
    return JobRequest(operation=operation, params=params, params_json=params_json, files=decoded)
