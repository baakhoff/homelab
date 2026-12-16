"""The request schema and its limits: geometry_worker.protocol, no process, no network."""

from __future__ import annotations

import base64
import json
import math

import pytest

import runtime_support as rs
from geometry_worker import config, protocol
from geometry_worker.protocol import ApiError

MIB = rs.MIB


def parse(document) -> protocol.JobRequest:
    body = document if isinstance(document, bytes) else json.dumps(document).encode("utf-8")
    return protocol.parse_job_request(body)


def rejects(document, status: int, code: str) -> None:
    with pytest.raises(ApiError) as caught:
        parse(document)
    assert (caught.value.status, caught.value.code) == (status, code)


def test_limits_are_the_contract_numbers():
    assert protocol.MAX_INPUT_FILES == 16
    assert protocol.MAX_INPUT_BYTES == 32 * MIB
    assert protocol.MAX_PARAMS_BYTES == 1 * MIB
    assert protocol.MAX_REQUEST_BYTES == 48 * MIB
    assert protocol.MAX_OUTPUT_FILES == 32
    assert protocol.MAX_OUTPUT_BYTES == 48 * MIB
    assert protocol.MAX_REPORT_BYTES == 256 * 1024
    assert protocol.MAX_RESPONSE_BYTES == 68 * MIB


def test_valid_request_keeps_file_order_and_bytes():
    files = {"z-last.stl": b"\x00\x01", "a-first.stl": b"", "M.3mf": bytes(range(256))}
    request = parse(
        {
            "operation": "geometry_compare",
            "params": {"tolerance": 0.25, "nested": {"list": [1, 2, None, True]}},
            "files": {name: rs.b64(data) for name, data in files.items()},
        }
    )
    assert request.operation == "geometry_compare"
    assert request.params == {"tolerance": 0.25, "nested": {"list": [1, 2, None, True]}}
    assert [name for name, _ in request.files] == ["z-last.stl", "a-first.stl", "M.3mf"]
    assert dict(request.files) == files
    assert json.loads(request.params_json) == request.params


def test_params_and_files_default_to_empty():
    request = parse({"operation": "geometry_inspect"})
    assert request.params == {}
    assert request.files == []


@pytest.mark.parametrize(
    "name",
    ["a", "A", "0", "part.stl", "Part_2-final.v3.STL", "x" * 120, "a.b.c", "9-._x"],
)
def test_good_names(name):
    assert protocol.check_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "",
        ".hidden",
        "-dash",
        "_under",
        "x" * 121,
        "a..b",
        "..",
        "a/b",
        "a\\b",
        "with space.stl",
        "caf\u00e9.stl",
        "nul\x00.stl",
        "new\nline",
        "colon:stl",
    ],
)
def test_bad_names(name):
    assert not protocol.check_name(name)
    rejects({"operation": "geometry_inspect", "files": {name: ""}}, 400, "invalid_file_name")


def test_names_that_alias_by_case_are_rejected():
    rejects(
        {"operation": "geometry_compare", "files": {"Part.stl": "", "part.STL": ""}},
        400,
        "invalid_file_name",
    )


@pytest.mark.parametrize(
    "body",
    [
        b'{"operation": "geometry_inspect", "operation": "geometry_measure"}',
        b'{"operation": "geometry_inspect", "params": {"a": 1, "a": 2}}',
        b'{"operation": "geometry_inspect", "params": {"x": NaN}}',
        b'{"operation": "geometry_inspect", "params": {"x": Infinity}}',
        b'{"operation": "geometry_inspect", "params": {"x": -Infinity}}',
        b'{"operation": "geometry_inspect", "params": {"x": 1e999}}',
        b'{"operation": "geometry_inspect"',
        b"\xef\xbb\xbf{}",
        b'{"operation": "geometry_\xff"}',
        b"",
        b'{"operation": "geometry_inspect", "params": {"n": 1' + b"0" * 5000 + b"}}",
        b"[" * 100000 + b"]" * 100000,
    ],
)
def test_malformed_or_non_finite_json_is_invalid_json(body):
    rejects(body, 400, "invalid_json")


@pytest.mark.parametrize(
    "document, code",
    [
        ([], "invalid_request"),
        ("text", "invalid_request"),
        ({}, "invalid_request"),
        ({"operation": 5}, "invalid_request"),
        ({"operation": "geometry_inspect", "extra": 1}, "invalid_request"),
        ({"operation": "geometry_inspect", "files": []}, "invalid_request"),
        ({"operation": "geometry_inspect", "files": {"a.stl": 5}}, "invalid_base64"),
        ({"operation": "no_such_operation"}, "unknown_operation"),
        ({"operation": "GEOMETRY_INSPECT"}, "unknown_operation"),
        ({"operation": "geometry_inspect", "params": []}, "invalid_params"),
        ({"operation": "geometry_inspect", "params": "x"}, "invalid_params"),
    ],
)
def test_schema_errors(document, code):
    rejects(document, 400, code)


def test_lone_surrogate_in_params_is_rejected():
    rejects(b'{"operation": "geometry_inspect", "params": {"s": "\\ud800"}}', 400, "invalid_params")


def test_params_nesting_is_bounded():
    deep: dict = {}
    node = deep
    for _ in range(protocol.MAX_PARAMS_DEPTH + 1):
        node["n"] = {}
        node = node["n"]
    rejects({"operation": "geometry_inspect", "params": deep}, 400, "invalid_params")
    shallow: dict = {}
    node = shallow
    for _ in range(protocol.MAX_PARAMS_DEPTH - 1):
        node["n"] = {}
        node = node["n"]
    assert parse({"operation": "geometry_inspect", "params": shallow}).params == shallow


@pytest.mark.parametrize(
    "value",
    [
        "AAA",  # length not a multiple of four
        "AA==AA==",  # padding in the middle
        "A-_A",  # the URL-safe alphabet
        "AAAA\n",  # whitespace
        "AA AA",
        "====",
        "\u00e9AAA",
    ],
)
def test_non_standard_base64_is_rejected(value):
    rejects({"operation": "geometry_inspect", "files": {"a.stl": value}}, 400, "invalid_base64")


def test_params_size_limit_is_exact():
    overhead = len(json.dumps({"s": ""}, separators=(",", ":")).encode())
    at_limit = {"s": "x" * (protocol.MAX_PARAMS_BYTES - overhead)}
    assert parse({"operation": "geometry_inspect", "params": at_limit}).params == at_limit
    over = {"s": "x" * (protocol.MAX_PARAMS_BYTES - overhead + 1)}
    rejects({"operation": "geometry_inspect", "params": over}, 413, "params_too_large")


def test_params_size_counts_utf8_bytes():
    overhead = len(json.dumps({"s": ""}, separators=(",", ":")).encode())
    # Two bytes per character in UTF-8: half the characters reach the limit.
    count = (protocol.MAX_PARAMS_BYTES - overhead) // 2 + 1
    rejects({"operation": "geometry_inspect", "params": {"s": "\u00e9" * count}}, 413, "params_too_large")


def test_too_many_files():
    files = {f"f{i}.stl": "" for i in range(protocol.MAX_INPUT_FILES + 1)}
    rejects({"operation": "geometry_inspect", "files": files}, 413, "too_many_files")
    files.pop("f0.stl")
    assert len(parse({"operation": "geometry_inspect", "files": files}).files) == 16


def test_input_total_is_bounded_before_decoding():
    half = protocol.MAX_INPUT_BYTES // 2
    exactly = {"a.stl": rs.b64(b"\x00" * half), "b.stl": rs.b64(b"\x00" * half)}
    request = parse({"operation": "geometry_compare", "files": exactly})
    assert sum(len(data) for _, data in request.files) == protocol.MAX_INPUT_BYTES
    over = dict(exactly)
    over["c.stl"] = rs.b64(b"\x00")
    rejects({"operation": "geometry_compare", "files": over}, 413, "files_too_large")


def test_request_wire_limit():
    body = b" " * (protocol.MAX_REQUEST_BYTES + 1)
    with pytest.raises(ApiError) as caught:
        protocol.parse_job_request(body)
    assert (caught.value.status, caught.value.code) == (413, "request_too_large")


def test_structure_beyond_the_params_cap_is_refused_before_parsing(monkeypatch):
    # More "," "[" "{" than a 1 MiB params could hold: refused before any JSON
    # value is built, so a small body cannot make millions of objects.
    def not_parsed(_text):
        raise AssertionError("the body was parsed")

    monkeypatch.setattr(protocol, "loads_strict", not_parsed)
    count = protocol.MAX_PARAMS_BYTES + protocol.MAX_INPUT_FILES + 9
    for params in ("[" + "0," * count + "0]", "[" + "[]," * count + "[]]", '{"s":"' + "," * count + '"}'):
        body = b'{"operation":"geometry_inspect","params":{"a":' + params.encode() + b"}}"
        assert len(body) < protocol.MAX_REQUEST_BYTES
        with pytest.raises(ApiError) as caught:
            protocol.parse_job_request(body)
        assert (caught.value.status, caught.value.code) == (413, "params_too_large")


def test_structure_within_the_params_cap_is_parsed():
    # A params at its cap made only of separators, next to 16 files, still passes.
    overhead = len(json.dumps({"s": ""}, separators=(",", ":")).encode())
    params = {"s": ",[{" * ((protocol.MAX_PARAMS_BYTES - overhead) // 3)}
    files = {f"f{i}.stl": "" for i in range(protocol.MAX_INPUT_FILES)}
    request = parse({"operation": "geometry_inspect", "params": params, "files": files})
    assert request.params == params and len(request.files) == 16
    values = {"a": [0] * ((protocol.MAX_PARAMS_BYTES - 16) // 2)}
    assert parse({"operation": "geometry_inspect", "params": values}).params == values


def test_loads_strict_and_finite_check():
    assert protocol.loads_strict('{"a": [1, 2.5, "x", null, true]}') == {"a": [1, 2.5, "x", None, True]}
    with pytest.raises(ValueError):
        protocol.loads_strict('{"a": 1, "a": 1}')
    protocol.check_json_value({"a": [1, 2.5, {"b": None}], "t": (1, 2)})
    for bad in ({"a": math.inf}, {"a": math.nan}, {1: "int key"}, {"a": object()}, {"a": b"bytes"}, {"a": {1, 2}}):
        with pytest.raises(ValueError):
            protocol.check_json_value(bad)


def test_every_contract_operation_is_known_and_routed():
    expected = {
        "mesh": [
            "geometry_inspect",
            "geometry_measure",
            "geometry_clearance",
            "geometry_collision",
            "geometry_assembly",
            "geometry_thickness",
            "geometry_printability",
            "geometry_compare",
            "geometry_reference",
        ],
        "cad": ["cad_evaluate", "cad_import", "cad_inspect", "cad_parameters", "cad_section", "cad_export"],
        "art": [
            "blender_build",
            "blender_inspect",
            "blender_render",
            "blender_multiview",
            "blender_turntable",
            "blender_export",
        ],
    }
    routed = {op: route.engine for op, route in config.OPERATIONS.items()}
    assert routed == {op: engine for engine, ops in expected.items() for op in ops}
    profiles = {op: route.profile for op, route in config.OPERATIONS.items()}
    assert {op for op, p in profiles.items() if p == "render"} == {
        "blender_render",
        "blender_multiview",
        "blender_turntable",
    }
    assert {op for op, p in profiles.items() if p == "blender"} == {
        "blender_build",
        "blender_inspect",
        "blender_export",
    }
    assert all(profiles[op] == "mesh" for op in expected["mesh"])
    assert all(profiles[op] == "cad" for op in expected["cad"])


def test_base64_round_trip_of_all_byte_values():
    data = bytes(range(256)) * 3 + b"\x00"
    request = parse({"operation": "geometry_inspect", "files": {"all.bin": base64.b64encode(data).decode()}})
    assert request.files == [("all.bin", data)]
