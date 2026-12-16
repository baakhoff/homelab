"""A submission holds the worker's single slot from before its body is read.

An in-process server on a loopback port with a real supervisor (fake engines
from a throwaway package copy) and real clients on raw sockets. The hooks
only report how far a request has got, or hold it there; tiny bodies, no load.
"""

from __future__ import annotations

import json
import queue
import socket
import threading

import pytest

import runtime_support as rs
from geometry_worker import protocol, server, supervisor

WAIT = 5  # seconds one step may take; a passing run never waits this long
BUSY = (409, {"error": "busy"})
MISSING = "0" * 32


@pytest.fixture(scope="module")
def package_root(tmp_path_factory):
    return rs.build_package(tmp_path_factory.mktemp("package"))


class Events:
    """The worker's log as a list, with a way to wait for one line."""

    def __init__(self):
        self.lines: list[dict] = []
        self.changed = threading.Condition()

    def __call__(self, event: str, **fields) -> None:
        with self.changed:
            self.lines.append({"event": event, **fields})
            self.changed.notify_all()

    def wait_for(self, predicate) -> None:
        with self.changed:
            assert self.changed.wait_for(lambda: any(predicate(line) for line in self.lines), timeout=WAIT)


class Worker:
    def __init__(self, tmp, package_root):
        self.tmp = tmp
        self.events = Events()
        settings = rs.make_settings(tmp, package_root)
        self.supervisor = supervisor.Supervisor(settings, log=self.events)
        self.server = server.make_server(settings, self.supervisor, self.events)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.supervisor.close()
        self.thread.join(WAIT)


@pytest.fixture
def worker(tmp_path, package_root):
    instance = Worker(tmp_path, package_root)
    yield instance
    instance.close()


@pytest.fixture
def reading(monkeypatch):
    """One item per submission whose handler has started to read its body."""
    started: queue.Queue = queue.Queue()
    original = server.Handler._read_body

    def spy(self, limit):
        if self._route == "submit":
            started.put(True)
        return original(self, limit)

    monkeypatch.setattr(server.Handler, "_read_body", spy)
    return started


def open_post(port: int, body: bytes, sent: int | None = None) -> socket.socket:
    """A client that has sent a submission's headers and `sent` bytes of its body (all by default)."""
    conn = socket.create_connection(("127.0.0.1", port), timeout=WAIT)
    head = f"POST /v1/jobs HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
    conn.sendall(head.encode() + body[: len(body) if sent is None else sent])
    return conn


def answer(conn: socket.socket) -> tuple[int, dict]:
    """The status and JSON on conn, read to its end; closes conn."""
    with conn:
        chunks = []
        while chunk := conn.recv(65536):
            chunks.append(chunk)
    head, _, payload = b"".join(chunks).partition(b"\r\n\r\n")
    return int(head.split()[1]), json.loads(payload)


def call(port: int, method: str, path: str, body: bytes = b"") -> tuple[int, dict]:
    conn = socket.create_connection(("127.0.0.1", port), timeout=WAIT)
    conn.sendall(f"{method} {path} HTTP/1.1\r\nHost: x\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body)
    return answer(conn)


def echo() -> bytes:
    return rs.job_body("geometry_inspect", {"mode": "echo"})


def assert_runs(worker: Worker) -> None:
    status, info = answer(open_post(worker.port, echo()))
    assert status == 202, info
    assert worker.supervisor.wait(info["id"], WAIT)["state"] == "succeeded"


def test_a_submission_mid_upload_holds_the_slot_until_it_disconnects(worker, reading):
    first = open_post(worker.port, echo(), sent=5)
    reading.get(timeout=WAIT)  # its handler now waits for the rest of the body
    assert answer(open_post(worker.port, echo())) == BUSY
    assert answer(open_post(worker.port, echo(), sent=0)) == BUSY  # answered before its own body
    assert call(worker.port, "GET", "/health")[0] == 200
    assert call(worker.port, "GET", f"/v1/jobs/{MISSING}") == (404, {"error": "not_found"})
    assert call(worker.port, "POST", f"/v1/jobs/{MISSING}/cancel", b"{}") == (404, {"error": "not_found"})
    first.close()  # gone mid-upload
    worker.events.wait_for(lambda line: line.get("route") == "submit" and line.get("status") == 499)
    assert_runs(worker)


def test_a_submission_being_parsed_holds_the_slot_then_hands_it_to_its_job(worker, monkeypatch):
    parsing, go = threading.Event(), threading.Event()
    parse = protocol.parse_job_request

    def held(body):
        parsing.set()
        assert go.wait(WAIT)
        return parse(body)

    monkeypatch.setattr(protocol, "parse_job_request", held)
    first = open_post(worker.port, rs.job_body("geometry_inspect", {"mode": "sleep", "seconds": 60}))
    assert parsing.wait(WAIT)
    assert answer(open_post(worker.port, echo())) == BUSY
    go.set()
    status, info = answer(first)
    assert status == 202, info
    # The job holds the slot now: busy at once, even before the body is sent.
    assert answer(open_post(worker.port, echo(), sent=0)) == BUSY
    assert call(worker.port, "GET", f"/v1/jobs/{info['id']}")[1]["state"] == "running"
    assert call(worker.port, "POST", f"/v1/jobs/{info['id']}/cancel", b"{}")[1]["state"] == "cancelled"
    assert_runs(worker)


def test_every_refused_submission_releases_the_slot(worker, tmp_path):
    port = worker.port
    assert call(port, "POST", "/v1/jobs", b"{not json") == (400, {"error": "invalid_json"})
    assert call(port, "POST", "/v1/jobs", b'{"operation":"nope"}') == (400, {"error": "unknown_operation"})
    many = b'{"operation":"geometry_inspect","params":{"a":[' + b"0," * (2 * protocol.MAX_PARAMS_BYTES) + b"0]}}"
    assert call(port, "POST", "/v1/jobs", many) == (413, {"error": "params_too_large"})
    conn = socket.create_connection(("127.0.0.1", port), timeout=WAIT)
    conn.sendall(f"POST /v1/jobs HTTP/1.1\r\nHost: x\r\nContent-Length: {protocol.MAX_REQUEST_BYTES + 1}\r\n\r\n".encode())
    assert answer(conn) == (413, {"error": "request_too_large"})
    conn = socket.create_connection(("127.0.0.1", port), timeout=WAIT)
    conn.sendall(b"POST /v1/jobs HTTP/1.1\r\nHost: x\r\n\r\n")
    assert answer(conn) == (400, {"error": "length_required"})
    rs.write_memory_fixture(tmp_path / "memory", available_mib=1024)
    assert answer(open_post(port, echo())) == (503, {"error": "insufficient_memory"})
    rs.write_memory_fixture(tmp_path / "memory")
    assert_runs(worker)
    assert_runs(worker)
