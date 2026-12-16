"""What lab-mcp logs never holds a geometry result's name.

geometry_result saves a file as geo-<the first 12 hex digits of its job
id>-<name> (lab_mcp/geometry.py). That prefix ties a file to its job, so
neither lab-mcp's own line for a download, an upload or a tool call nor
uvicorn's access and error lines may hold it: they show such a name by its
length. Other files keep their names in lab-mcp's line, as before.

The /files tests serve the real app (app.build_app()) with uvicorn on a
loopback port and send real requests: once with the options __main__
serves it with (app.SERVE), once with uvicorn's access log turned on, as a
debugging run might, and once with a download that fails inside the route.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
import threading
import time
from pathlib import Path

import httpx
import uvicorn

from lab_mcp import app, core

TOKEN = "file-logs-token-0123456789abcdef"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
JOB_PREFIX = "5e1f0c2a9b7d"
RESULT = f"geo-{JOB_PREFIX}-bracket.stl"
REPORT = f"geo-{JOB_PREFIX}.report.json"
UPLOAD = f"geo-{JOB_PREFIX}.0a1b2c-bracket.stl"
DATA = b"solid bracket\nendsolid bracket\n"
UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi")


@contextlib.contextmanager
def serving(work: Path, monkeypatch, **options):
    """app.build_app() under uvicorn on 127.0.0.1 with these options, logging as uvicorn sets it up."""
    monkeypatch.setenv("MCP_TOKEN", TOKEN)
    monkeypatch.setattr(core, "WORK", work)
    saved = {name: (lg.handlers[:], lg.level, lg.propagate, lg.disabled)
             for name, lg in ((name, logging.getLogger(name)) for name in UVICORN_LOGGERS)}
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(16)
    server = uvicorn.Server(uvicorn.Config(app.build_app(), lifespan="on", **options))
    thread = threading.Thread(target=asyncio.run, args=(server.serve(sockets=[listener]),), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 20
        while not server.started:
            assert thread.is_alive() and time.monotonic() < deadline, "lab-mcp did not start on loopback"
            time.sleep(0.01)
        with httpx.Client(base_url=f"http://127.0.0.1:{listener.getsockname()[1]}", headers=HEADERS,
                          trust_env=False, timeout=20) as client:
            yield client
    finally:
        server.should_exit = True
        thread.join(timeout=20)
        listener.close()
        for name, (handlers, level, propagate, disabled) in saved.items():
            logger = logging.getLogger(name)
            logger.handlers[:] = handlers
            logger.setLevel(level)
            logger.propagate, logger.disabled = propagate, disabled
    assert not thread.is_alive(), "lab-mcp did not stop"


def lab_lines(out: str) -> list[dict]:
    return [json.loads(line) for line in out.splitlines() if line.startswith('{"event": "lab-mcp"')]


def assert_no_geometry_name(text: str) -> None:
    assert JOB_PREFIX not in text and "geo-" not in text.lower(), text


def test_main_serves_with_the_options_these_tests_use():
    main = (Path(app.__file__).parent / "__main__.py").read_text()
    assert "**SERVE" in main and "access_log" not in main and "log_level" not in main
    assert app.SERVE == {"log_level": "warning", "access_log": False}


def test_a_download_and_an_upload_log_a_geometry_name_by_its_length(tmp_path, monkeypatch, capfd):
    (tmp_path / RESULT).write_bytes(DATA)
    (tmp_path / REPORT).write_bytes(b"{}")
    (tmp_path / "part.stl").write_bytes(DATA)
    with serving(tmp_path, monkeypatch, **app.SERVE) as client:
        got = client.get(f"/files/{RESULT}")
        assert got.status_code == 200 and got.content == DATA
        assert client.get(f"/files/{REPORT}").content == b"{}"
        assert client.put(f"/files/{UPLOAD}", content=DATA).status_code == 201
        assert client.get(f"/files/geo-{JOB_PREFIX}-gone.stl").status_code == 404
        assert client.get("/files/part.stl").content == DATA
    out, err = capfd.readouterr()
    assert_no_geometry_name(out + err)
    shown = [(line["tool"], line["args"]["name"], line["bytes"]) for line in lab_lines(out)]
    assert shown == [
        ("http_get_file", f"<{len(RESULT)} chars>", len(DATA)),
        ("http_get_file", f"<{len(REPORT)} chars>", 2),
        ("http_put_file", f"<{len(UPLOAD)} chars>", len(DATA)),
        ("http_get_file", "part.stl", len(DATA)),
    ]
    assert (tmp_path / UPLOAD).read_bytes() == DATA


def test_an_access_log_turned_on_shows_a_geometry_path_by_its_length(tmp_path, monkeypatch, capfd):
    (tmp_path / RESULT).write_bytes(DATA)
    with serving(tmp_path, monkeypatch, log_level="info", access_log=True) as client:
        assert client.get(f"/files/{RESULT}").content == DATA
        assert client.get(f"/files/{RESULT}", params={"from": f"geo-{JOB_PREFIX}"}).content == DATA
        assert client.get("/files/part.stl").status_code == 404
    out, err = capfd.readouterr()
    assert_no_geometry_name(out + err)
    access = [line for line in (out + err).splitlines() if '"GET /files/' in line]
    assert len(access) == 3, out + err
    assert f'"GET /files/<{len(RESULT)} chars> HTTP/1.1" 200' in access[0]
    assert f'"GET /files/<{len(RESULT)} chars>?from=<{len(JOB_PREFIX) + 4} chars> HTTP/1.1" 200' in access[1]
    assert '"GET /files/part.stl HTTP/1.1" 404' in access[2]


def test_a_download_that_fails_in_the_route_logs_no_geometry_path(tmp_path, monkeypatch, capfd):
    (tmp_path / RESULT).write_bytes(DATA)

    def vanished(path, filename):
        raise FileNotFoundError(2, "No such file or directory", str(path))

    monkeypatch.setattr(app, "FileResponse", vanished)
    with serving(tmp_path, monkeypatch, **app.SERVE) as client:
        assert client.get(f"/files/{RESULT}").status_code == 500
    out, err = capfd.readouterr()
    assert "Exception in ASGI application" in out + err and "FileNotFoundError" in out + err
    assert_no_geometry_name(out + err)


def test_a_tool_that_takes_a_file_name_logs_a_geometry_name_by_its_length(capsys):
    async def file_text(name: str, pages: str = "") -> str:
        if name.endswith(".json"):
            raise core.ToolError(f"{name} is not a text file")
        return "text"

    tool = app._logged(file_text)
    assert asyncio.run(tool(name=RESULT, pages="part.stl")) == "text"
    try:
        asyncio.run(tool(name=REPORT))
    except core.ToolError as exc:
        assert REPORT in str(exc), "the caller still gets the real name"
    out = capsys.readouterr().out
    assert_no_geometry_name(out)
    first, second = lab_lines(out)
    assert first["args"] == {"name": f"<{len(RESULT)} chars>", "pages": "part.stl"}
    assert second["error"] == f"ToolError: <{len(REPORT)} chars> is not a text file"


def test_only_a_geometry_name_is_hidden():
    assert app._hide_geometry_names("geo-tagged photos, geo-12.stl, /files/part.stl") == (
        "geo-tagged photos, geo-12.stl, /files/part.stl")
    assert app._hide_geometry_names(f"/files/{RESULT.upper()}?x=1") == f"/files/<{len(RESULT)} chars>?x=1"
