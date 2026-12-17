from contextlib import contextmanager
import getpass
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import runpy
import sys
from threading import Thread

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
            status, payload, *length = responses.pop(0)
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


def collected(monkeypatch, capsys, path, port, endpoint="search", sources=("outline",), limit=5):
    script = str(EVAL / "collect.py")
    monkeypatch.syspath_prepend(str(EVAL))
    monkeypatch.setattr(getpass, "getpass", lambda *_: "t" * 32)
    monkeypatch.setattr(sys, "argv", [script, str(path), "--allow-live", "--port", str(port),
                                      "--endpoint", endpoint, "--limit", str(limit),
                                      "--sources", *sources])
    try:
        runpy.run_path(script, run_name="__main__")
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
