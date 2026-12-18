"""server_checks.py against the real app on loopback: passes when every gate is off, fails otherwise."""
from __future__ import annotations

import importlib.util
import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import uvicorn

from knowledge import api
from knowledge.config import Settings
from knowledge.deps import Deps

SCRIPT = Path(__file__).resolve().parent / "server_checks.py"
TOKEN = "C" * 32


def load():
    spec = importlib.util.spec_from_file_location("server_checks", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextmanager
def serving(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(api.server_config(app, host="127.0.0.1", port=sock.getsockname()[1]))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()


def app_with(env):
    return api.create_app(Settings.from_env({"KNOWLEDGE_TOKEN": TOKEN, **env}), Deps(None, None, None, None))


def test_a_server_with_every_gate_off_passes(monkeypatch, capsys):
    monkeypatch.setenv("KNOWLEDGE_TOKEN", TOKEN)
    with serving(app_with({})) as url:
        assert load().main([url, "--startup-timeout", "5"]) == 0
    assert "passed" in capsys.readouterr().out


def test_a_server_with_its_gates_open_fails(monkeypatch, capsys):
    monkeypatch.setenv("KNOWLEDGE_TOKEN", TOKEN)
    with serving(app_with({"KNOWLEDGE_SOURCES": "outline", "KNOWLEDGE_ZDR_VERIFIED": "true"})) as url:
        assert load().main([url, "--startup-timeout", "5"]) == 1
    err = capsys.readouterr().err
    assert "no sources: unexpected answer" in err and "search disabled: unexpected answer" in err


def test_the_wrong_token_fails_the_checks(monkeypatch, capsys):
    monkeypatch.setenv("KNOWLEDGE_TOKEN", "D" * 32)
    with serving(app_with({})) as url:
        assert load().main([url, "--startup-timeout", "5"]) == 1
    err = capsys.readouterr().err
    assert "no sources: unexpected answer (HTTP 401)" in err and TOKEN not in err


def test_no_server_fails_after_the_timeout(monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_TOKEN", TOKEN)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    assert load().main([f"http://127.0.0.1:{port}", "--startup-timeout", "1"]) == 1
