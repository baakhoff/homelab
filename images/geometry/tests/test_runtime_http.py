"""The HTTP protocol over the wire: `python -m geometry_worker` on a loopback port, two clients.

The server runs as its own process from a throwaway package copy whose
engines are runtime_fake_engine.py, with fixture memory files, exactly as an
operator would start it with explicit settings.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
import threading

import pytest

import runtime_support as rs

MIB = rs.MIB
MARKER = "PRIVATE-WIRE-MARKER-91c2"


@pytest.fixture(scope="module")
def package_root(tmp_path_factory):
    return rs.build_package(tmp_path_factory.mktemp("package"))


class Server:
    def __init__(self, tmp: pathlib.Path, package_root: pathlib.Path, **overrides: str):
        self.tmp = tmp
        env = rs.settings_env(tmp, **overrides)
        env["PATH"] = os.environ.get("PATH", "/usr/bin:/bin")
        env["PYTHONPATH"] = str(package_root)
        env["GEOMETRY_TEST_PRIVATE"] = MARKER
        self.process = subprocess.Popen(
            [sys.executable, "-B", "-m", "geometry_worker"],
            cwd=package_root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        assert self.process.stdout is not None
        first = json.loads(self.process.stdout.readline())
        assert first["event"] == "listening", first
        self.port = first["port"]
        self.lines: list[str] = [json.dumps(first)]
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        assert self.process.stdout is not None
        for line in self.process.stdout:
            self.lines.append(line.rstrip("\n"))

    def call(self, method: str, path: str, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        try:
            data = json.dumps(body).encode() if isinstance(body, (dict, list)) else body
            connection.request(method, path, body=data, headers=headers or {})
            response = connection.getresponse()
            payload = response.read()
            return response.status, dict(response.getheaders()), payload
        finally:
            connection.close()

    def json(self, method: str, path: str, body=None, headers=None):
        status, headers, payload = self.call(method, path, body, headers)
        return status, json.loads(payload)

    def submit(self, operation="geometry_inspect", params=None, files=None):
        return self.json("POST", "/v1/jobs", rs.job_body(operation, params, files), {"Content-Type": "application/json"})

    def wait_final(self, job_id: str, timeout: float = 30) -> dict:
        def final():
            status, info = self.json("GET", f"/v1/jobs/{job_id}")
            assert status == 200
            return info if info["state"] != "running" else None

        return rs.wait_until(final, timeout=timeout, interval=0.05, what=f"job {job_id}")

    def raw(self, data: bytes) -> bytes:
        with socket.create_connection(("127.0.0.1", self.port), timeout=30) as conn:
            conn.sendall(data)
            chunks = []
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        return b"".join(chunks)

    def stop(self, sig=signal.SIGTERM) -> int:
        if self.process.poll() is None:
            self.process.send_signal(sig)
        code = self.process.wait(timeout=20)
        self.reader.join(timeout=5)
        return code


@pytest.fixture
def server(tmp_path, package_root):
    instance = Server(tmp_path, package_root, GEOMETRY_RETAINED_JOBS="4")
    yield instance
    assert instance.stop() == 0
    storage = tmp_path / "storage"
    assert [p.name for p in storage.iterdir() if p.name.startswith("run-")] == []


def sleeping(server, tmp, operation="geometry_inspect"):
    pid_dir = tmp / f"pids-{os.urandom(4).hex()}"
    pid_dir.mkdir()
    status, info = server.submit(
        operation, {"mode": "sleep", "seconds": 60, "grandchild": True, "pid_dir": str(pid_dir)}
    )
    assert status == 202, info
    child = rs.wait_until(lambda: rs.read_pid(pid_dir / "child.pid"), what="child pid")
    grandchild = rs.wait_until(lambda: rs.read_pid(pid_dir / "grandchild.pid"), what="grandchild pid")
    return info, child, grandchild


def assert_gone(*pids):
    for pid in pids:
        rs.wait_until(lambda pid=pid: not rs.pid_alive(pid), timeout=10, what=f"pid {pid} to exit")


def test_health(server):
    status, headers, payload = server.call("GET", "/health")
    assert status == 200
    assert headers["Content-Type"] == "application/json"
    assert json.loads(payload) == {"status": "ok", "version": "0.1.0"}


def test_submit_poll_and_fetch_result(server):
    files = {"second.stl": b"solid second\n", "first.stl": bytes(range(256))}
    outputs = {"out.stl": {"text": "solid out\n"}, "z.bin": {"size": 4, "byte": 1}}
    status, info = server.submit("geometry_compare", {"mode": "echo", "outputs": outputs}, files)
    assert status == 202
    assert info == {"id": info["id"], "state": "running", "operation": "geometry_compare"}
    assert len(info["id"]) == 32 and info["id"] == info["id"].lower()
    final = server.wait_final(info["id"])
    assert final == {"id": info["id"], "state": "succeeded", "operation": "geometry_compare"}
    status, headers, payload = server.call("GET", f"/v1/jobs/{info['id']}/result")
    assert status == 200
    assert int(headers["Content-Length"]) == len(payload)
    document = json.loads(payload)
    assert set(document) == {"id", "state", "operation", "report", "files"}
    assert [i["name"] for i in document["report"]["inputs"]] == ["second.stl", "first.stl"]
    assert document["report"]["inputs"][1]["sha256"] == hashlib.sha256(bytes(range(256))).hexdigest()
    assert MARKER not in json.dumps(document["report"]["env"])
    assert "GEOMETRY_TEST_PRIVATE" not in document["report"]["env_keys"]
    assert {name: base64.b64decode(data) for name, data in document["files"].items()} == {
        "out.stl": b"solid out\n",
        "z.bin": b"\x01" * 4,
    }


def test_two_clients_busy_cancel_and_resume(server, tmp_path):
    info, child, grandchild = sleeping(server, tmp_path)
    results: dict[str, tuple] = {}

    def client_b():
        results["submit"] = server.submit(params={"mode": "echo"})
        results["status"] = server.json("GET", f"/v1/jobs/{info['id']}")
        results["result"] = server.json("GET", f"/v1/jobs/{info['id']}/result")
        results["cancel"] = server.json("POST", f"/v1/jobs/{info['id']}/cancel", {})

    thread = threading.Thread(target=client_b)
    thread.start()
    thread.join(timeout=30)
    assert results["submit"] == (409, {"error": "busy"})
    assert results["status"] == (200, {"id": info["id"], "state": "running", "operation": "geometry_inspect"})
    assert results["result"] == results["status"]
    cancelled = {"id": info["id"], "state": "cancelled", "operation": "geometry_inspect", "error": "cancelled"}
    assert results["cancel"] == (200, cancelled)
    assert server.json("GET", f"/v1/jobs/{info['id']}") == (200, cancelled)
    assert server.json("GET", f"/v1/jobs/{info['id']}/result") == (200, cancelled)
    assert server.json("POST", f"/v1/jobs/{info['id']}/cancel", {}) == (200, cancelled)
    assert_gone(child, grandchild)
    status, again = server.submit(params={"mode": "echo"})
    assert status == 202
    assert server.wait_final(again["id"])["state"] == "succeeded"


def test_concurrent_submits_admit_exactly_one(server):
    barrier = threading.Barrier(6)
    statuses: list[tuple[int, dict]] = []
    lock = threading.Lock()

    def submit():
        barrier.wait()
        outcome = server.submit(params={"mode": "sleep", "seconds": 60})
        with lock:
            statuses.append(outcome)

    threads = [threading.Thread(target=submit) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    accepted = [info for status, info in statuses if status == 202]
    assert len(statuses) == 6
    assert len(accepted) == 1
    assert sorted(info["error"] for status, info in statuses if status != 202) == ["busy"] * 5
    assert all(status == 409 for status, info in statuses if status != 202)
    assert server.json("POST", f"/v1/jobs/{accepted[0]['id']}/cancel", b"")[1]["state"] == "cancelled"


def test_busy_answer_arrives_cleanly_after_a_large_body(server, tmp_path):
    info, child, grandchild = sleeping(server, tmp_path)
    body = rs.job_body("geometry_inspect", {"mode": "echo"}, {"big.stl": b"\x00" * (8 * MIB)})
    status, document = server.json("POST", "/v1/jobs", body)
    assert (status, document) == (409, {"error": "busy"})
    server.json("POST", f"/v1/jobs/{info['id']}/cancel", {})
    assert_gone(child, grandchild)


def test_error_statuses(server):
    missing = "0" * 32
    assert server.json("GET", f"/v1/jobs/{missing}") == (404, {"error": "not_found"})
    assert server.json("GET", f"/v1/jobs/{missing}/result") == (404, {"error": "not_found"})
    assert server.json("POST", f"/v1/jobs/{missing}/cancel", {}) == (404, {"error": "not_found"})
    assert server.json("GET", "/v1/jobs/ABC")[0] == 404
    assert server.json("GET", "/v1/jobs/" + "A" * 32)[0] == 404
    assert server.json("GET", "/nothing")[0] == 404
    assert server.json("GET", "/v1/jobs") == (405, {"error": "method_not_allowed"})
    assert server.json("PUT", "/v1/jobs", {}) == (405, {"error": "method_not_allowed"})
    assert server.json("DELETE", f"/v1/jobs/{missing}") == (405, {"error": "method_not_allowed"})
    assert server.json("POST", "/health", {}) == (405, {"error": "method_not_allowed"})
    assert server.json("POST", "/v1/jobs", b"{not json") == (400, {"error": "invalid_json"})
    assert server.json("POST", "/v1/jobs", {"operation": "nope"}) == (400, {"error": "unknown_operation"})
    assert server.json("POST", "/v1/jobs", {"operation": "geometry_inspect", "files": {"../x": ""}}) == (
        400,
        {"error": "invalid_file_name"},
    )
    assert server.json("GET", "/health?x=1") == (400, {"error": "invalid_request"})
    params = {"s": "x" * (MIB + 1)}
    assert server.json("POST", "/v1/jobs", {"operation": "geometry_inspect", "params": params}) == (
        413,
        {"error": "params_too_large"},
    )


def test_cancel_body_must_be_an_empty_object(server, tmp_path):
    info, child, grandchild = sleeping(server, tmp_path)
    path = f"/v1/jobs/{info['id']}/cancel"
    assert server.json("POST", path, {"force": True}) == (400, {"error": "invalid_request"})
    assert server.json("POST", path, b"[]") == (400, {"error": "invalid_request"})
    assert server.json("POST", path, b"{nope") == (400, {"error": "invalid_json"})
    assert server.json("GET", f"/v1/jobs/{info['id']}")[1]["state"] == "running"
    assert server.json("POST", path, b"{}")[1]["state"] == "cancelled"
    assert_gone(child, grandchild)


def test_wire_limits_are_enforced_before_reading(server):
    too_big = 48 * MIB + 1
    response = server.raw(
        f"POST /v1/jobs HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\nContent-Length: {too_big}\r\n\r\n".encode()
    )
    head, _, payload = response.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 413")
    assert json.loads(payload) == {"error": "request_too_large"}
    response = server.raw(b"POST /v1/jobs HTTP/1.1\r\nHost: x\r\n\r\n")
    head, _, payload = response.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 400")
    assert json.loads(payload) == {"error": "length_required"}
    response = server.raw(
        b"POST /v1/jobs HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n"
    )
    assert response.startswith(b"HTTP/1.1 400")


def test_admission_is_read_on_every_submit(server, tmp_path):
    rs.write_memory_fixture(tmp_path / "memory", available_mib=1024)
    assert server.submit(params={"mode": "echo"}) == (503, {"error": "insufficient_memory"})
    (tmp_path / "memory" / "cgroup" / "memory.max").unlink()
    assert server.submit(params={"mode": "echo"}) == (503, {"error": "memory_unknown"})
    rs.write_memory_fixture(tmp_path / "memory")
    status, info = server.submit(params={"mode": "echo"})
    assert status == 202
    assert server.wait_final(info["id"])["state"] == "succeeded"


def test_largest_request_and_response_round_trip(server):
    half_in = 16 * MIB
    files = {"a.bin": b"\x01" * half_in, "b.bin": b"\x02" * half_in}
    half_out = 24 * MIB
    outputs = {"x.bin": {"size": half_out, "byte": 3}, "y.bin": {"size": half_out, "byte": 4}}
    status, info = server.submit("geometry_compare", {"mode": "echo", "outputs": outputs}, files)
    assert status == 202
    assert server.wait_final(info["id"], timeout=60)["state"] == "succeeded"
    status, headers, payload = server.call("GET", f"/v1/jobs/{info['id']}/result")
    assert status == 200
    assert len(payload) == int(headers["Content-Length"]) <= 68 * MIB
    document = json.loads(payload)
    assert [i["size"] for i in document["report"]["inputs"]] == [half_in, half_in]
    assert base64.b64decode(document["files"]["x.bin"]) == b"\x03" * half_out
    assert base64.b64decode(document["files"]["y.bin"]) == b"\x04" * half_out


def test_logs_are_utc_json_metadata_only(server, tmp_path):
    files = {f"{MARKER}.stl": MARKER.encode() * 3}
    status, info = server.submit(params={"mode": "echo", "note": MARKER}, files=files)
    server.wait_final(info["id"])
    status, info = server.submit(params={"mode": "raise_value", "note": MARKER}, files=files)
    server.wait_final(info["id"])
    server.json("POST", "/v1/jobs", b"{bad")
    assert server.stop() == 0
    events = [json.loads(line) for line in server.lines if line]
    assert all(event["ts"].endswith("Z") for event in events)
    names = [event["event"] for event in events]
    assert names[0] == "listening"
    assert names.count("job_started") == 2 and names.count("job_finished") == 2
    assert names[-1] == "stopped"
    text = "\n".join(server.lines)
    assert MARKER not in text
    assert base64.b64encode(MARKER.encode()).decode()[:12] not in text
    assert "synthetic" not in text


def test_sigterm_kills_the_running_job_and_cleans_up(tmp_path, package_root):
    instance = Server(tmp_path, package_root)
    _, child, grandchild = sleeping(instance, tmp_path)
    assert instance.stop(signal.SIGTERM) == 0
    assert_gone(child, grandchild)
    assert [p.name for p in (tmp_path / "storage").iterdir() if p.name.startswith("run-")] == []


def test_bad_setting_refuses_to_start(tmp_path, package_root):
    env = rs.settings_env(tmp_path, GEOMETRY_MESH_MEMORY_MIB="lots")
    env["PYTHONPATH"] = str(package_root)
    completed = subprocess.run(
        [sys.executable, "-B", "-m", "geometry_worker"],
        cwd=package_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 2
    event = json.loads(completed.stdout.splitlines()[-1])
    assert event["event"] == "config_error"
    assert event["variable"] == "GEOMETRY_MESH_MEMORY_MIB"
    assert "lots" not in completed.stdout + completed.stderr


def test_version_flag(package_root):
    completed = subprocess.run(
        [sys.executable, "-B", "-m", "geometry_worker", "--version"],
        cwd=package_root,
        env={"PYTHONPATH": str(package_root), "PATH": os.environ.get("PATH", "")},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 0
    assert completed.stdout.strip() == "0.1.0"
