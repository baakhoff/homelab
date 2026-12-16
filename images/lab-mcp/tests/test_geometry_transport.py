"""The geometry tools' transfers at their edges, against a pretend worker on a real loopback socket.

What this file proves about lab_mcp/geometry.py:

- a submit whose answer is lost (dropped, late or unusable) says the job may
  have started and that its id never came back, sends the job once only, and
  does not point at geometry_status, which needs that id; a submit that never
  left says the job did not start; a refusal stays a refusal;
- every request asks for an uncompressed answer, a compressed one is refused
  unread, and the size limits hold on the bytes that come over the wire,
  chunked or with a Content-Length, and on answers a test transport makes in
  memory;
- long result names that end alike are saved as distinct files, named the
  same on every fetch, never sharing a file because their bytes are equal;
- only internal protocol v1's own error codes reach the log line; any other
  text in an error field still reaches the caller;
- an answer's JSON is strict (UTF-8, no repeated keys) and its structure and
  depth are bounded before it is parsed, while every document the worker
  writes, up to a full 256 KiB report in UTF-8 and base64 files, comes
  through byte for byte.

The pretend worker keeps its jobs in memory like the one in test_geometry.py,
and a test can hand it a reply that writes the answer itself: none, late,
cut short, chunked or compressed. Answers made in memory use httpx's mock
transport.

Run from images/lab-mcp:  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. uv run --no-project --python 3.13 --with-requirements requirements.txt --with pytest --with reportlab pytest -q -p no:cacheprovider tests/test_geometry_transport.py
"""

import asyncio
import base64
import gzip
import json
import re
import secrets
import socket
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from lab_mcp import core, geometry
from lab_mcp.app import _logged

STL = b"solid t\nfacet normal 0 0 1\nouter loop\nvertex 0 0 0\nvertex 1 0 0\nvertex 0 1 0\nendloop\nendfacet\nendsolid t\n"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}")
LOST = "may have started"
UNKNOWN_ID = "the job's id never came back"
# Error texts of the short-code shape that are not the protocol's codes: a
# file name, a place, a key, a code no worker version gives.
PRIVATE = ["secret-part.stl", "home-address", "sk-live-123", "invalid_recipe"]


def run(coro):
    return asyncio.run(coro)


def parsed(text: str) -> dict:
    return json.loads(text)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


# --- the pretend worker ---------------------------------------------------------


class Worker(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.jobs: dict[str, dict] = {}
        self.replies: list = []  # callables that write the next answer themselves, used first
        self.seen: list[dict] = []
        self.release = threading.Event()  # lets a held-back answer end when the test does

    def start(self, payload: dict) -> dict:
        job_id = secrets.token_hex(16)
        self.jobs[job_id] = {"id": job_id, "state": "running", "operation": payload["operation"]}
        return info(self.jobs[job_id])

    def finish(self, job_id: str, state: str = "succeeded", report=None, files=None, error=None) -> None:
        job = self.jobs[job_id]
        job.update(state=state, report={"faces": 12} if report is None else report, files=files or {})
        if error:
            job["error"] = error

    def document(self, job_id: str) -> dict:
        job = self.jobs[job_id]
        shown = info(job)
        if job["state"] == "succeeded":
            shown["report"] = job["report"]
            shown["files"] = {name: b64(data) for name, data in job["files"].items()}
        return shown


def info(job: dict) -> dict:
    shown = {"id": job["id"], "state": job["state"], "operation": job["operation"]}
    if job.get("error"):
        shown["error"] = job["error"]
    return shown


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 10

    def log_message(self, *args):  # quiet
        pass

    def send(self, status: int, body, headers: dict | None = None, chunk: int | None = None) -> None:
        """An answer: with a Content-Length (the true one unless headers name
        another), or chunked in pieces of `chunk` bytes."""
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        headers = dict(headers or {})
        if chunk:
            headers["Transfer-Encoding"] = "chunked"
        else:
            headers.setdefault("Content-Length", str(len(data)))
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Connection", "close")
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if chunk:
            for start in range(0, len(data), chunk):
                piece = data[start:start + chunk]
                self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
            self.wfile.write(b"0\r\n\r\n")
        else:
            self.wfile.write(data)
        self.close_connection = True

    def _handle(self):
        worker: Worker = self.server  # type: ignore[assignment]
        length = int(self.headers.get("Content-Length") or 0)
        self.raw = self.rfile.read(length) if length else b""
        worker.seen.append({"method": self.command, "path": self.path, "length": length, "raw": self.raw,
                            "headers": {k.lower(): v for k, v in self.headers.items()}})
        if worker.replies:
            return worker.replies.pop(0)(self)
        parts = self.path.split("/")
        if self.command == "POST" and self.path == "/v1/jobs":
            return self.send(202, worker.start(json.loads(self.raw)))
        if len(parts) >= 4 and parts[:3] == ["", "v1", "jobs"] and parts[3] in worker.jobs:
            job = worker.jobs[parts[3]]
            if self.command == "GET" and len(parts) == 4:
                return self.send(200, info(job))
            if self.command == "GET" and parts[4:] == ["result"]:
                return self.send(200, worker.document(job["id"]))
            if self.command == "POST" and parts[4:] == ["cancel"]:
                if job["state"] == "running":
                    job["state"] = "cancelled"
                return self.send(200, info(job))
        return self.send(404, {"error": "not_found"})

    do_GET = _handle
    do_POST = _handle


def started(then):
    """A reply that starts the job as the worker does, then lets `then` decide what goes back."""
    def reply(handler: Handler) -> None:
        then(handler, handler.server.start(json.loads(handler.raw)))
    return reply


def dropped(handler: Handler, job: dict) -> None:
    handler.close_connection = True  # the connection closes with no answer at all


def held(handler: Handler, job=None) -> None:
    handler.server.release.wait(10)  # no answer until the test is over
    handler.close_connection = True


@pytest.fixture
def worker(tmp_path, monkeypatch):
    server = Worker()
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    monkeypatch.setattr(core, "WORK", tmp_path)
    monkeypatch.setattr(geometry, "WORKER_URL", f"http://127.0.0.1:{server.server_address[1]}")
    core.set_client(httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5)))
    yield server
    server.release.set()
    core.set_client(None)
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def workspace(tmp_path) -> list[str]:
    return sorted(p.name for p in tmp_path.iterdir())


def start(worker: Worker) -> str:
    return parsed(run(geometry.cad_export(params={})))["id"]


def finished(worker: Worker, files: dict[str, bytes], report=None) -> str:
    job_id = start(worker)
    worker.finish(job_id, files=files, report=report)
    return job_id


def stem(job_id: str) -> str:
    return f"geo-{job_id[:12]}"


def result(job_id: str) -> dict:
    return parsed(run(geometry.geometry_result(id=job_id)))


def logged_line(capsys) -> tuple[str, dict]:
    output = capsys.readouterr().out
    line, = (json.loads(text) for text in output.splitlines())
    return output, line


# --- a submit whose answer is lost -------------------------------------------------


def test_a_submit_whose_answer_is_dropped_says_the_job_may_have_started(worker, capsys):
    worker.replies.append(started(dropped))
    with pytest.raises(core.ToolError) as caught:
        run(_logged(geometry.cad_evaluate)(params={"recipe": []}))
    text = str(caught.value)
    assert LOST in text and UNKNOWN_ID in text and "nothing was retried" in text
    assert "geometry_status" not in text  # it needs the id the caller never got
    assert len(worker.seen) == 1 and len(worker.jobs) == 1  # the job did start, and was sent once
    output, line = logged_line(capsys)
    assert line["run"]["failure_kind"] == "unreachable" and line["run"]["requests"] == 1
    assert next(iter(worker.jobs)) not in output


def test_a_submit_whose_answer_comes_too_late_says_the_job_may_have_started(worker, monkeypatch, capsys):
    monkeypatch.setattr(geometry, "TIMEOUT", 0.5)
    worker.replies.append(started(held))
    with pytest.raises(core.ToolError) as caught:
        run(_logged(geometry.cad_evaluate)(params={}))
    text = str(caught.value)
    assert "did not answer in time" in text and LOST in text and UNKNOWN_ID in text
    assert "geometry_status" not in text
    assert len(worker.seen) == 1 and len(worker.jobs) == 1
    output, line = logged_line(capsys)
    assert line["run"]["failure_kind"] == "timeout" and next(iter(worker.jobs)) not in output


def test_a_submit_with_files_whose_answer_is_lost_frees_the_large_transfer_slot(worker, tmp_path):
    (tmp_path / "part.stl").write_bytes(STL)
    worker.replies.append(started(dropped))
    with pytest.raises(core.ToolError, match=LOST):
        run(geometry.geometry_inspect(files=["part.stl"]))
    assert parsed(run(geometry.geometry_inspect(files=["part.stl"])))["state"] == "running"
    assert len(worker.seen) == 2 and len(worker.jobs) == 2


def test_a_submit_that_cannot_reach_the_worker_says_the_job_did_not_start(tmp_path, monkeypatch, capsys):
    # A bound socket that does not listen: every connection to it is refused.
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        monkeypatch.setattr(core, "WORK", tmp_path)
        monkeypatch.setattr(geometry, "WORKER_URL", f"http://127.0.0.1:{closed.getsockname()[1]}")
        core.set_client(httpx.AsyncClient(timeout=httpx.Timeout(5, connect=5)))
        try:
            with pytest.raises(core.ToolError) as caught:
                run(_logged(geometry.cad_evaluate)(params={}))
        finally:
            core.set_client(None)
    text = str(caught.value)
    assert "cannot reach the geometry worker" in text and "did not start" in text and LOST not in text
    assert logged_line(capsys)[1]["run"]["failure_kind"] == "unreachable"


@pytest.mark.parametrize("reply, what", [
    (started(lambda h, job: h.send(202, {**job, "id": "A" * 32})), "unexpected answer"),
    (started(lambda h, job: h.send(202, {**job, "state": "queued"})), "unexpected answer"),
    (started(lambda h, job: h.send(202, b"not json")), "unexpected answer"),
    (started(lambda h, job: h.send(202, json.dumps(job).encode() + b" " * (64 * 1024))), "larger than"),
    (started(lambda h, job: h.send(202, json.dumps(job).encode() + b" " * (64 * 1024), chunk=4096)), "larger than"),
    (started(lambda h, job: h.send(202, gzip.compress(json.dumps(job).encode()), {"Content-Encoding": "gzip"})),
     "compressed"),
], ids=["wrong-id", "wrong-state", "not-json", "declared-too-large", "chunked-too-large", "compressed"])
def test_a_submit_whose_answer_is_unusable_says_the_job_may_have_started(worker, reply, what):
    worker.replies.append(reply)
    with pytest.raises(core.ToolError) as caught:
        run(geometry.cad_evaluate(params={}))
    text = str(caught.value)
    assert what in text and LOST in text and UNKNOWN_ID in text and "geometry_status" not in text
    assert len(worker.seen) == 1 and len(worker.jobs) == 1


@pytest.mark.parametrize("status, code, message", [
    (409, "busy", "receiving another submission or running another job"),
    (503, "insufficient_memory", "no room"),
    (400, "invalid_params", "refused the job: invalid_params"),
    (413, "files_too_large", "too large"),
])
def test_a_refused_submit_is_a_refusal_not_a_lost_job(worker, status, code, message):
    worker.replies.append(lambda h: h.send(status, {"error": code}))
    with pytest.raises(core.ToolError, match=message) as caught:
        run(geometry.cad_evaluate(params={}))
    assert LOST not in str(caught.value) and worker.jobs == {} and len(worker.seen) == 1


def test_a_refusal_whose_body_breaks_off_is_still_a_refusal(worker):
    # 409 with a Content-Length of 100, then 9 bytes and the connection closes.
    worker.replies.append(lambda h: h.send(409, b'{"error":', {"Content-Length": "100"}))
    with pytest.raises(core.ToolError, match="receiving another submission or running another job") as caught:
        run(geometry.cad_evaluate(params={}))
    assert LOST not in str(caught.value)


def test_a_status_that_comes_too_late_still_points_to_geometry_status(worker, monkeypatch):
    job_id = start(worker)
    monkeypatch.setattr(geometry, "STATUS_TIMEOUT", 0.5)
    worker.replies.append(held)
    with pytest.raises(core.ToolError, match="did not answer in time") as caught:
        run(geometry.geometry_status(id=job_id))
    assert "geometry_status" in str(caught.value) and LOST not in str(caught.value)


# --- answers: uncompressed and bounded on the wire ---------------------------------------


def test_every_request_asks_for_an_uncompressed_answer_and_sends_a_content_length(worker, tmp_path):
    (tmp_path / "part.stl").write_bytes(STL)
    job_id = parsed(run(geometry.geometry_inspect(files=["part.stl"])))["id"]
    run(geometry.geometry_status(id=job_id))
    run(geometry.geometry_cancel(id=job_id))
    run(geometry.geometry_result(id=job_id))
    assert [seen["headers"].get("accept-encoding") for seen in worker.seen] == ["identity"] * 4
    for seen in (worker.seen[0], worker.seen[2]):  # the submit and the cancel carry a body
        assert seen["length"] == len(seen["raw"]) > 0 and "transfer-encoding" not in seen["headers"]
    assert json.loads(worker.seen[0]["raw"])["files"] == {"part.stl": b64(STL)}
    assert json.loads(worker.seen[2]["raw"]) == {}


@pytest.mark.parametrize("coding, pack", [
    ("gzip", gzip.compress),
    ("deflate", zlib.compress),
    ("identity, gzip", gzip.compress),
    ("x-unknown", lambda data: data),
])
def test_a_compressed_status_is_refused(worker, coding, pack):
    job_id = start(worker)
    worker.replies.append(lambda h: h.send(200, pack(json.dumps(info(h.server.jobs[job_id])).encode()),
                                           {"Content-Encoding": coding}))
    with pytest.raises(core.ToolError, match="compressed") as caught:
        run(geometry.geometry_status(id=job_id))
    assert "unexpected answer" in str(caught.value)


def test_an_answer_marked_identity_is_read(worker):
    job_id = start(worker)
    worker.replies.append(lambda h: h.send(200, info(h.server.jobs[job_id]), {"Content-Encoding": "identity"}))
    assert parsed(run(geometry.geometry_status(id=job_id)))["state"] == "running"


def test_a_compressed_result_writes_nothing(worker, tmp_path, monkeypatch):
    # Small on the wire, far over the answer limit once unpacked.
    monkeypatch.setattr(geometry, "MAX_RESPONSE_BYTES", 64 * 1024)
    job_id = finished(worker, files={"part.stl": STL}, report={"pad": " " * (1 << 20)})
    worker.replies.append(lambda h: h.send(200, gzip.compress(json.dumps(h.server.document(job_id)).encode()),
                                           {"Content-Encoding": "gzip"}))
    with pytest.raises(core.ToolError, match="compressed"):
        run(geometry.geometry_result(id=job_id))
    assert workspace(tmp_path) == []


def test_a_chunked_result_is_read_from_the_wire_and_saved(worker, tmp_path):
    made = {"part.step": b"ISO-10303-21;\n", "part.stl": STL * 40}
    job_id = finished(worker, files=made)
    worker.replies.append(lambda h: h.send(200, h.server.document(job_id), chunk=97))
    shown = result(job_id)
    assert {entry["from"]: (tmp_path / entry["name"]).read_bytes() for entry in shown["files"]} == made
    assert "transfer-encoding" not in worker.seen[-1]["headers"]  # the request, not the answer


def test_a_chunked_result_over_the_limit_is_refused_and_writes_nothing(worker, tmp_path, monkeypatch):
    monkeypatch.setattr(geometry, "MAX_RESPONSE_BYTES", 1000)
    job_id = finished(worker, files={"part.stl": b"x" * 2000})
    worker.replies.append(lambda h: h.send(200, h.server.document(job_id), chunk=256))
    with pytest.raises(core.ToolError, match="larger than 1000 bytes"):
        run(geometry.geometry_result(id=job_id))
    assert workspace(tmp_path) == []


def test_a_status_declared_over_the_limit_is_refused(worker):
    job_id = start(worker)
    worker.replies.append(lambda h: h.send(200, json.dumps(info(h.server.jobs[job_id])).encode() + b" " * (64 * 1024)))
    with pytest.raises(core.ToolError, match="larger than"):
        run(geometry.geometry_status(id=job_id))


def test_a_long_chunked_refusal_is_cut_and_still_a_refusal(worker):
    worker.replies.append(lambda h: h.send(400, {"error": "invalid_params", "pad": "x" * (200 * 1024)}, chunk=8192))
    with pytest.raises(core.ToolError, match="refused the job"):
        run(geometry.cad_evaluate(params={}))


# --- answers made in memory (httpx's mock transport) --------------------------------------


JOB_ID = "ab" * 16


def in_memory(monkeypatch, tmp_path, respond, call):
    monkeypatch.setattr(core, "WORK", tmp_path)
    monkeypatch.setattr(geometry, "WORKER_URL", "http://geometry.test")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            monkeypatch.setattr(core, "client", lambda: http)
            return await call()

    return run(go())


def test_an_in_memory_answer_is_read(tmp_path, monkeypatch):
    seen = []

    def respond(request):
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(202, json={"id": JOB_ID, "state": "running", "operation": "cad_export"})
        return httpx.Response(200, json={"id": JOB_ID, "state": "succeeded", "operation": "cad_export",
                                         "report": {"volume": 600.0}, "files": {"part.stl": b64(STL)}})

    job = parsed(in_memory(monkeypatch, tmp_path, respond, lambda: geometry.cad_export(params={})))
    assert job["id"] == JOB_ID and job["state"] == "running"
    shown = parsed(in_memory(monkeypatch, tmp_path, respond, lambda: geometry.geometry_result(id=JOB_ID)))
    assert shown["report"] == {"volume": 600.0}
    assert (tmp_path / shown["files"][0]["name"]).read_bytes() == STL
    assert all(request.headers["accept-encoding"] == "identity" for request in seen)


def test_an_in_memory_compressed_answer_is_refused(tmp_path, monkeypatch):
    # httpx unpacks an answer made in memory as it is built; the header still says what it was.
    body = gzip.compress(json.dumps({"id": JOB_ID, "state": "running", "operation": "cad_export"}).encode())

    def respond(request):
        return httpx.Response(200, content=body, headers={"Content-Encoding": "gzip"})

    with pytest.raises(core.ToolError, match="compressed"):
        in_memory(monkeypatch, tmp_path, respond, lambda: geometry.geometry_status(id=JOB_ID))


def test_an_in_memory_answer_over_the_limit_without_a_length_is_refused(tmp_path, monkeypatch):
    def respond(request):
        answer = httpx.Response(200, content=json.dumps({"id": JOB_ID, "state": "running", "operation": "cad_export"})
                                .encode() + b" " * (64 * 1024))
        del answer.headers["Content-Length"]
        return answer

    with pytest.raises(core.ToolError, match="larger than"):
        in_memory(monkeypatch, tmp_path, respond, lambda: geometry.geometry_status(id=JOB_ID))


def test_an_in_memory_refusal_over_the_limit_is_still_a_refusal(tmp_path, monkeypatch):
    def respond(request):
        return httpx.Response(409, json={"error": "busy", "pad": "x" * (200 * 1024)})

    with pytest.raises(core.ToolError, match="receiving another submission or running another job"):
        in_memory(monkeypatch, tmp_path, respond, lambda: geometry.cad_evaluate(params={}))


# --- JSON answers: strict, and bounded before they are parsed -------------------------------


def compact(value) -> bytes:
    """JSON as the worker's protocol.dumps writes it."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def worker_result(job_id: str, report: bytes, files: dict[str, bytes], operation: str = "cad_export") -> bytes:
    """A succeeded job's result document byte for byte as the worker's supervisor streams it."""
    parts = [compact({"id": job_id, "state": "succeeded", "operation": operation})[:-1], b',"report":', report,
             b',"files":{']
    for index, (name, data) in enumerate(files.items()):
        parts += [b"," if index else b"", b'"', name.encode("ascii"), b'":"', base64.b64encode(data), b'"']
    parts.append(b"}}")
    return b"".join(parts)


def nested(levels: int) -> dict:
    """A report of `levels` containers, itself included, the innermost empty."""
    value: list = []
    for _ in range(levels - 2):
        value = [value]
    return {"a": value}


@pytest.fixture
def parses(monkeypatch) -> list[int]:
    """The length of every answer the client parses as JSON."""
    seen: list[int] = []
    real = geometry._DECODER

    class Recording:
        def decode(self, text: str):
            seen.append(len(text))
            return real.decode(text)

    monkeypatch.setattr(geometry, "_DECODER", Recording())
    return seen


def send_raw(worker: Worker, raw: bytes, status: int = 200) -> None:
    worker.replies.append(lambda h: h.send(status, raw))


def refused_result(worker, capsys, raw: bytes, match: str) -> dict:
    send_raw(worker, raw)
    capsys.readouterr()
    with pytest.raises(core.ToolError, match=match):
        run(_logged(geometry.geometry_result)(id=JOB_ID))
    return logged_line(capsys)[1]["run"]


def test_a_full_size_report_of_the_densest_structure_comes_through_byte_for_byte(worker, tmp_path, parses):
    # "[[],[],...]" is structure in every byte, the most a 256 KiB report can hold; the strings
    # around it carry UTF-8, escapes and structural characters that are text, not structure.
    report = {"text": "é🙂\n\"\\ ,:[]{}", "tail": "ends in a backslash\\", "d": [], "pad": ""}
    report["d"] = [[]] * ((geometry.MAX_REPORT_BYTES - len(compact(report))) // 3)
    report["pad"] = "," * (geometry.MAX_REPORT_BYTES - len(compact(report)))
    report_bytes = compact(report)
    assert len(report_bytes) == geometry.MAX_REPORT_BYTES == 256 * 1024
    made = {f"f{index:02d}.bin": bytes(range(index % 7)) for index in range(geometry.MAX_OUTPUT_FILES)}
    made["f31.bin"] = bytes(range(256)) * 9
    send_raw(worker, worker_result(JOB_ID, report_bytes, made))
    shown = result(JOB_ID)
    assert (tmp_path / shown["report_file"]["name"]).read_bytes() == report_bytes
    assert {entry["from"]: (tmp_path / entry["name"]).read_bytes() for entry in shown["files"]} == made
    assert len(parses) == 1


def test_a_report_nested_as_deep_as_the_worker_allows_comes_through(worker, tmp_path, parses):
    report = nested(64)
    send_raw(worker, worker_result(JOB_ID, compact(report), {"part.stl": STL}))
    shown = result(JOB_ID)
    assert shown["report"] == report and len(parses) == 1


def test_a_report_nested_deeper_is_refused_before_it_is_parsed(worker, tmp_path, parses, capsys):
    run_facts = refused_result(worker, capsys, worker_result(JOB_ID, compact(nested(65)), {"part.stl": STL}),
                               "unexpected answer.*deeper")
    assert run_facts["failure_kind"] == "bad_answer" and parses == [] and workspace(tmp_path) == []


@pytest.mark.parametrize("report", [
    b'{"d":[' + b",".join([b"0"] * 400) + b"]}",
    b'{"d":[' + b",".join([b"[]"] * 400) + b"]}",
    b'{"d":[' + b",".join([b"{}"] * 400) + b"]}",
    b'{"d":[' + b",".join([b'""'] * 400) + b"]}",
    b"{" + b",".join(b'"k%d":0' % index for index in range(400)) + b"}",
], ids=["numbers", "lists", "objects", "strings", "keys"])
def test_more_structure_than_a_report_holds_is_refused_before_it_is_parsed(worker, tmp_path, parses, capsys,
                                                                            monkeypatch, report):
    # With a 64-byte report, a valid answer holds a few hundred items at most; these hold over a thousand.
    monkeypatch.setattr(geometry, "MAX_REPORT_BYTES", 64)
    raw = worker_result(JOB_ID, report, {"part.stl": STL})
    run_facts = refused_result(worker, capsys, raw, "more JSON structure than protocol v1 allows")
    assert run_facts["failure_kind"] == "too_large" and parses == [] and workspace(tmp_path) == []


def test_an_unterminated_string_is_refused(worker, tmp_path, capsys):
    raw = worker_result(JOB_ID, compact({"a": 1}), {"part.stl": STL})[:-4] + b'\\"' * 64
    run_facts = refused_result(worker, capsys, raw, "unexpected answer")
    assert run_facts["failure_kind"] == "bad_answer" and workspace(tmp_path) == []


def test_a_report_at_a_scaled_limit_still_comes_through_and_one_over_it_is_refused_after_parsing(
        worker, tmp_path, parses, monkeypatch):
    monkeypatch.setattr(geometry, "MAX_REPORT_BYTES", 64)
    exact = {"d": "," * (64 - len(compact({"d": ""})))}
    send_raw(worker, worker_result(JOB_ID, compact(exact), {"part.stl": STL}))
    assert result(JOB_ID)["report"] == exact
    over = {"d": "," * 65}
    send_raw(worker, worker_result(JOB_ID, compact(over), {}))
    with pytest.raises(core.ToolError, match="report is larger than"):
        run(geometry.geometry_result(id=JOB_ID))
    assert len(parses) == 2 and len(workspace(tmp_path)) == 1


def test_a_submit_answer_with_too_much_structure_is_lost_not_parsed(worker, parses, monkeypatch):
    monkeypatch.setattr(geometry, "MAX_REPORT_BYTES", 64)
    worker.replies.append(started(lambda h, job: h.send(202, {**job, "pad": [0] * 400})))
    with pytest.raises(core.ToolError) as caught:
        run(geometry.cad_evaluate(params={}))
    text = str(caught.value)
    assert "more JSON structure" in text and LOST in text and UNKNOWN_ID in text and "geometry_status" not in text
    assert parses == [] and len(worker.seen) == 1 and len(worker.jobs) == 1


@pytest.mark.parametrize("raw", [
    b'{"id":"%s","state":"succeeded","operation":"cad_export","report":{},"files":{"a.stl":"MQ=="},'
    b'"files":{"b.stl":"Mg=="}}' % JOB_ID.encode(),
    b'{"id":"%s","state":"succeeded","operation":"cad_export","report":{},"files":{"a.stl":"MQ==","a.stl":"Mg=="}}'
    % JOB_ID.encode(),
    b'{"id":"%s","state":"succeeded","operation":"cad_export","report":{"v":1,"v":2},"files":{}}' % JOB_ID.encode(),
    b'{"id":"%s","state":"failed","state":"succeeded","operation":"cad_export","report":{},"files":{}}'
    % JOB_ID.encode(),
], ids=["files-twice", "file-twice", "report-key-twice", "state-twice"])
def test_a_result_with_a_repeated_key_is_refused_and_writes_nothing(worker, tmp_path, capsys, raw):
    run_facts = refused_result(worker, capsys, raw, "unexpected answer.*strict JSON")
    assert run_facts["failure_kind"] == "bad_answer" and workspace(tmp_path) == []


def test_a_status_with_a_repeated_key_is_refused(worker):
    send_raw(worker, b'{"id":"%s","state":"running","operation":"cad_export","state":"succeeded"}' % JOB_ID.encode())
    with pytest.raises(core.ToolError, match="unexpected answer.*strict JSON"):
        run(geometry.geometry_status(id=JOB_ID))


def test_a_submit_answer_with_a_repeated_key_says_the_job_may_have_started(worker):
    worker.replies.append(started(lambda h, job: h.send(202, compact(job)[:-1] + b',"id":"%s"}' % JOB_ID.encode())))
    with pytest.raises(core.ToolError) as caught:
        run(geometry.cad_evaluate(params={}))
    text = str(caught.value)
    assert "strict JSON" in text and LOST in text and UNKNOWN_ID in text and len(worker.jobs) == 1


def test_a_refusal_with_a_repeated_key_is_still_a_refusal_without_its_code(worker, capsys):
    send_raw(worker, b'{"error":"busy","error":"invalid_params"}', status=400)
    with pytest.raises(core.ToolError) as caught:
        run(_logged(geometry.cad_evaluate)(params={}))
    assert str(caught.value) == "the geometry worker refused the job"
    run_facts = logged_line(capsys)[1]["run"]
    assert run_facts["failure_kind"] == "rejected" and "worker_error" not in run_facts


@pytest.mark.parametrize("encode", [
    lambda raw: raw.replace(b"caf\xc3\xa9", b"caf\xff"),  # not UTF-8
    lambda raw: raw.replace(b"caf\xc3\xa9", b"caf\xed\xa0\x80"),  # a surrogate written as UTF-8 bytes
    lambda raw: b"\xef\xbb\xbf" + raw,  # a byte order mark
    lambda raw: raw.decode("utf-8").encode("utf-16"),
    lambda raw: raw.decode("utf-8").encode("utf-16-le"),
    lambda raw: raw.decode("utf-8").encode("utf-32"),
], ids=["invalid-utf8", "utf8-surrogate", "bom", "utf16", "utf16le", "utf32"])
def test_an_answer_that_is_not_utf8_is_refused_and_writes_nothing(worker, tmp_path, capsys, encode):
    raw = worker_result(JOB_ID, compact({"name": "café"}), {"part.stl": STL})
    run_facts = refused_result(worker, capsys, encode(raw), "unexpected answer")
    assert run_facts["failure_kind"] == "bad_answer" and workspace(tmp_path) == []


def test_a_report_with_an_unpaired_surrogate_escape_is_refused_and_writes_nothing(worker, tmp_path, capsys):
    raw = worker_result(JOB_ID, b'{"name":"\\ud800"}', {"part.stl": STL})
    run_facts = refused_result(worker, capsys, raw, "unexpected answer.*UTF-8")
    assert run_facts["failure_kind"] == "bad_answer" and workspace(tmp_path) == []


def test_a_status_that_is_not_utf8_is_refused(worker):
    send_raw(worker, compact({"id": JOB_ID, "state": "running", "operation": "cad_export"}).decode().encode("utf-16"))
    with pytest.raises(core.ToolError, match="unexpected answer"):
        run(geometry.geometry_status(id=JOB_ID))


# --- long result names ----------------------------------------------------------------------


def check_saved(entry: dict, job_id: str, made: dict[str, bytes], tmp_path) -> None:
    name = entry["name"]
    assert NAME.fullmatch(name) and ".." not in name and len(name) <= 120  # goes back to the worker as an input
    assert name.startswith(stem(job_id)) and name.endswith(".stl")
    assert (tmp_path / name).read_bytes() == made[entry["from"]]


def test_long_names_that_end_alike_with_equal_bytes_are_two_files_named_the_same_each_time(worker, tmp_path):
    ending = "x" * 110 + ".stl"
    made = {"a" + ending: STL, "b" + ending: STL}
    job_id = finished(worker, files=made)
    first = result(job_id)["files"]
    names = [entry["name"] for entry in first]
    assert len(set(names)) == 2 and workspace(tmp_path) == sorted(names)
    for entry in first:
        check_saved(entry, job_id, made, tmp_path)
        assert entry["saved"] == "new"
    again = result(job_id)["files"]
    assert [entry["name"] for entry in again] == names
    assert {entry["saved"] for entry in again} == {"already in the workspace"}
    assert workspace(tmp_path) == sorted(names)


def test_a_shortened_name_depends_only_on_the_worker_name(worker, tmp_path):
    ending = "y" * 110 + ".stl"
    made = {"one" + ending: b"first", "two" + ending: b"second"}
    a, b = finished(worker, files=made), finished(worker, files=made)
    first, second = result(a)["files"], result(b)["files"]
    # The same worker name gives the same file name after the job's stem: nothing drawn at random.
    assert [entry["name"][len(stem(a)):] for entry in first] == [entry["name"][len(stem(b)):] for entry in second]
    assert len({entry["name"] for entry in first}) == 2
    assert all(entry["saved"] == "new" for entry in first + second)
    for job_id, entries in ((a, first), (b, second)):
        for entry in entries:
            check_saved(entry, job_id, made, tmp_path)


def test_long_names_that_end_alike_stay_distinct_when_their_names_are_taken(worker, tmp_path):
    ending = "z" * 110 + ".stl"
    made = {"a" + ending: STL, "b" + ending: STL}
    probe = finished(worker, files=made)
    endings = {entry["name"][len(stem(probe)):] for entry in result(probe)["files"]}
    job_id = finished(worker, files=made)
    for rest in endings:  # someone else's files already hold this job's names
        (tmp_path / f"{stem(job_id)}{rest}").write_bytes(b"someone else's file")
    before = set(workspace(tmp_path))
    first = result(job_id)["files"]
    names = [entry["name"] for entry in first]
    assert len(set(names)) == 2 and not set(names) & before
    for entry in first:
        check_saved(entry, job_id, made, tmp_path)
    again = result(job_id)["files"]
    assert [entry["name"] for entry in again] == names
    assert {entry["saved"] for entry in again} == {"already in the workspace"}
    assert set(workspace(tmp_path)) == before | set(names)
    for rest in endings:
        assert (tmp_path / f"{stem(job_id)}{rest}").read_bytes() == b"someone else's file"


def test_names_that_fit_and_names_that_are_shortened_never_share_a_file(worker, tmp_path):
    long = "c" * 112 + ".stl"
    probe = finished(worker, files={long: STL})
    # What follows "geo-<12 hex>-" in the long name's file name, less what a worker name cannot start with:
    # a name that fits, shaped like the shortened one.
    ending = result(probe)["files"][0]["name"][len(stem(probe)) + 1:]
    lookalike = re.sub(r"^[^A-Za-z0-9]+", "", ending)
    assert NAME.fullmatch(lookalike) and len(f"{stem(probe)}-{lookalike}") <= 120
    fits, over = "d" * 99 + ".stl", "d" * 100 + ".stl"  # 103 characters fit after "geo-<12 hex>-", 104 do not
    made = {long: STL, lookalike: STL, fits: STL, over: STL}
    job_id = finished(worker, files=made)
    first = result(job_id)["files"]
    names = [entry["name"] for entry in first]
    assert len(set(names)) == 4 and f"{stem(job_id)}-{fits}" in names
    for entry in first:
        check_saved(entry, job_id, made, tmp_path)
    again = result(job_id)["files"]
    assert [entry["name"] for entry in again] == names
    assert {entry["saved"] for entry in again} == {"already in the workspace"}
    assert len(workspace(tmp_path)) == 5  # the probe's file and these four


def test_a_large_report_and_an_output_named_like_it_are_two_files(worker, tmp_path, monkeypatch):
    monkeypatch.setattr(geometry, "INLINE_REPORT_CHARS", 10)
    report = {"rows": list(range(20))}
    report_json = json.dumps(report, separators=(",", ":")).encode()
    job_id = finished(worker, files={"report.json": report_json}, report=report)
    taken = [f"{stem(job_id)}-report.json", f"{stem(job_id)}.report.json"]
    for name in taken:
        (tmp_path / name).write_bytes(b"someone else's file")
    first = result(job_id)
    names = [first["files"][0]["name"], first["report_file"]["name"]]
    assert len(set(names)) == 2 and not set(names) & set(taken)
    again = result(job_id)
    assert [again["files"][0]["name"], again["report_file"]["name"]] == names
    assert len(workspace(tmp_path)) == 4


# --- what reaches the log ------------------------------------------------------------------


@pytest.mark.parametrize("code", PRIVATE)
def test_a_refusal_code_outside_the_protocol_reaches_the_caller_but_not_the_log(worker, capsys, code):
    worker.replies.append(lambda h: h.send(400, {"error": code}))
    with pytest.raises(core.ToolError) as caught:
        run(_logged(geometry.cad_evaluate)(params={}))
    assert str(caught.value).endswith(f"refused the job: {code}")  # the caller still sees it
    output, line = logged_line(capsys)
    assert code not in output and "worker_error" not in line["run"]
    assert line["run"]["failure_kind"] == "rejected" and line["run"]["worker_status"] == 400


@pytest.mark.parametrize("code", PRIVATE)
@pytest.mark.parametrize("tool", ["geometry_status", "geometry_result", "geometry_cancel"])
def test_a_job_error_outside_the_protocol_reaches_the_caller_but_not_the_log(worker, capsys, tool, code):
    job_id = start(worker)
    worker.finish(job_id, state="failed", error=code)
    capsys.readouterr()
    shown = parsed(run(_logged(getattr(geometry, tool))(id=job_id)))
    assert shown["state"] == "failed" and shown["error"] == code
    output, line = logged_line(capsys)
    assert code not in output and "worker_error" not in line["run"] and line["run"]["state"] == "failed"


@pytest.mark.parametrize("status, code", [
    (400, "invalid_params"), (400, "unknown_operation"), (400, "invalid_base64"), (409, "busy"),
    (413, "files_too_large"), (503, "insufficient_memory"), (503, "shutting_down"), (500, "result_unavailable"),
])
def test_the_protocol_s_refusal_codes_are_logged(worker, capsys, status, code):
    worker.replies.append(lambda h: h.send(status, {"error": code}))
    with pytest.raises(core.ToolError):
        run(_logged(geometry.cad_evaluate)(params={}))
    assert logged_line(capsys)[1]["run"]["worker_error"] == code


@pytest.mark.parametrize("state, code", [
    ("failed", "invalid_input"), ("failed", "engine_error"), ("failed", "memory_limit"), ("failed", "killed"),
    ("failed", "output_too_large"), ("timed_out", "timeout"), ("cancelled", "cancelled"),
])
def test_the_protocol_s_job_errors_are_logged(worker, capsys, state, code):
    job_id = start(worker)
    worker.finish(job_id, state=state, error=code)
    capsys.readouterr()
    shown = parsed(run(_logged(geometry.geometry_status)(id=job_id)))
    assert shown["error"] == code
    assert logged_line(capsys)[1]["run"]["worker_error"] == code
