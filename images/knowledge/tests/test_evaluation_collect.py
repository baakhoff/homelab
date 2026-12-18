from contextlib import contextmanager
import getpass
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib
import json
import select
import sys
from threading import Event, Thread

import pytest

from test_evaluation import EVAL, cli, jsonl, ref


def hit(id_, source="outline", score=1.0):
    return {**ref(id_, source), "score": score, "title": "NONOUTPUT_TITLE",
            "text": "NONOUTPUT_PASSAGE", "url": "/fixtures/x", "updated_at": ""}


@contextmanager
def server(responses, requests):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append((self.path, self.headers["Authorization"], json.loads(body)))
            response = responses.pop(0)
            if callable(response):
                response(self.connection)
                return
            status, payload, *length = response
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            if status == 302:
                self.send_header("Location", "/never-follow")
            self.send_header("Content-Length", str(length[0] if length else len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with HTTPServer(("127.0.0.1", 0), Handler) as httpd:
        worker = Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.01})
        worker.start()
        try:
            yield httpd.server_port
        finally:
            httpd.shutdown()
            worker.join(timeout=5)


def collector_module(monkeypatch):
    monkeypatch.syspath_prepend(str(EVAL))
    return importlib.import_module("collect")


def collected(monkeypatch, capsys, path, port, endpoint="search", sources=("outline",), limit=5):
    script = str(EVAL / "collect.py")
    module = collector_module(monkeypatch)
    monkeypatch.setattr(getpass, "getpass", lambda *_: "t" * 32)
    monkeypatch.setattr(sys, "argv", [script, str(path), "--allow-live", "--port", str(port),
                                      "--endpoint", endpoint, "--limit", str(limit),
                                      "--sources", *sources])
    try:
        module.main()
        status = 0
    except SystemExit as exc:
        status = exc.code
    stdout, stderr = capsys.readouterr()
    return status, stdout, stderr


def response(*hits):
    return 200, json.dumps({"hits": list(hits)}).encode()


def test_collection_is_refused_without_explicit_opt_in(tmp_path):
    questions = jsonl(tmp_path / "questions", [{"qid": "q", "query": "NONOUTPUT_QUERY"}])
    result = cli("collect.py", questions, "--port", 1, "--endpoint", "search", "--sources", "outline")
    assert result.returncode == 2 and not result.stdout
    assert "requires --allow-live" in result.stderr
    assert "NONOUTPUT_QUERY" not in result.stderr


def test_collector_makes_two_real_loopback_requests_and_projects_document_rank(tmp_path, monkeypatch, capsys):
    questions = jsonl(tmp_path / "questions", [{"qid": "q", "query": "  NONOUTPUT_QUERY  "}])
    requests = []
    replies = [response(hit("abc"), hit("abc", score=0.9), hit("abc", "paperless", 0.8)),
               response(hit("abc", "paperless"), hit("abc", score=0.9))]
    with server(replies, requests) as port:
        for endpoint, expected in (("search", [ref("abc"), ref("abc", "paperless")]),
                                   ("retrieve", [ref("abc", "paperless"), ref("abc")])):
            status, stdout, stderr = collected(monkeypatch, capsys, questions, port,
                                               endpoint, ("outline", "paperless"), 3)
            assert status == 0 and not stderr
            row = json.loads(stdout)
            assert row.keys() == {"qid", "latency_ms", "hits"}
            assert row["qid"] == "q" and row["hits"] == expected
            assert row["latency_ms"] >= 0
            assert "NONOUTPUT_" not in stdout
    assert [entry[0] for entry in requests] == ["/v1/search", "/v1/retrieve"]
    assert all(auth == "Bearer " + "t" * 32 for _, auth, _ in requests)
    assert all(body == {"query": "NONOUTPUT_QUERY", "sources": ["outline", "paperless"], "limit": 3}
               for _, _, body in requests)


@pytest.mark.parametrize("bad_response", [
    (503, b'{"error":"NONOUTPUT_PASSAGE"}'),
    (302, b'{"error":"NONOUTPUT_PASSAGE"}'),
    (200, b" " * (256 * 1024 + 1)),
    (200, b'{"hits":[],"hits":[]}'),
    (200, b'{"hits":[]}\x80'),
    (200, b'{"hits":[]}', 22),
    response(hit("abc", "paperless")),
    response(hit("abc", score=0.5), hit("def", score=1)),
    response({**hit("abc"), "score": True}),
    response(*(hit(f"id-{i}") for i in range(6))),
], ids=["503", "redirect", "oversize", "duplicate-key", "utf8", "truncated", "source-scope", "score-order", "score-type", "limit"])
def test_failed_capture_does_not_emit_partial_run(tmp_path, monkeypatch, capsys, bad_response):
    questions = jsonl(tmp_path / "questions", [{"qid": qid, "query": "NONOUTPUT_QUERY"} for qid in ("q1", "q2")])
    requests = []
    with server([response(hit("abc")), bad_response], requests) as port:
        status, stdout, stderr = collected(monkeypatch, capsys, questions, port)
    assert status == 2 and not stdout
    assert "Collection refused" in stderr and "NONOUTPUT_" not in stderr
    assert [entry[0] for entry in requests] == ["/v1/search", "/v1/search"]


@pytest.mark.parametrize("phase", ["headers", "body"])
def test_total_question_deadline_closes_slow_connection(tmp_path, monkeypatch, capsys, phase):
    module = collector_module(monkeypatch)
    monkeypatch.setattr(module, "QUESTION_TIMEOUT", 0.15, raising=False)
    monkeypatch.setattr(module, "SOCKET_TIMEOUT", 2)
    questions = jsonl(tmp_path / "questions", [{"qid": qid, "query": "NONOUTPUT_QUERY"}
                                              for qid in ("q1", "q2")])
    disconnected = Event()
    requests = []

    def drip(connection):
        body = b'{"hits":[]}'
        headers = b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
        if phase == "headers":
            prefix, drip_bytes, suffix = headers, b" " * 30, b"11\r\n\r\n" + body
        else:
            prefix, drip_bytes, suffix = headers + b"41\r\n\r\n" + body, b" " * 30, b""
        try:
            connection.sendall(prefix)
            for byte in drip_bytes:
                # Each byte arrives well within the idle timeout; the full reply cannot
                # arrive until after the total deadline. EOF proves the client released it.
                if select.select([connection], [], [], 0.02)[0]:
                    assert connection.recv(1) == b""
                    disconnected.set()
                    return
                connection.sendall(bytes([byte]))
            connection.sendall(suffix)
        except (BrokenPipeError, ConnectionResetError):
            disconnected.set()

    with server([response(hit("abc")), drip], requests) as port:
        status, stdout, stderr = collected(monkeypatch, capsys, questions, port)
        assert status == 2 and not stdout
        assert "Collection refused" in stderr and "NONOUTPUT_" not in stderr
        assert disconnected.wait(1)
    assert [entry[0] for entry in requests] == ["/v1/search", "/v1/search"]
