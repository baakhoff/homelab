"""knowledge.provider over real HTTP on loopback.

Only the test transport below points the fixed https://openrouter.ai origin at a local
server; the module itself has no setting that could.
"""

import gzip
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from knowledge import provider as prov

KEY = "sk-or-v1-" + "fedcba9876543210" * 4
CANARY = "canary-91c2-private-passage"
LISTING = {
    "data": [
        {"model_id": prov.EMBED_MODEL, "provider_name": "Azure", "tag": "azure", "safety_retention": False},
        {"model_id": prov.RERANK_MODEL, "provider_name": "Cohere", "tag": "cohere", "safety_retention": False},
    ]
}


def vector(seed):
    return [((seed + i) % 5 - 2) / 4 for i in range(prov.EMBED_DIM)]


def embeddings(n):
    data = [{"object": "embedding", "index": i, "embedding": vector(i)} for i in range(n)]
    return {"object": "list", "model": prov.EMBED_MODEL, "data": data}


def ranking():
    return {"model": prov.RERANK_MODEL, "results": [{"index": 1, "relevance_score": 0.7, "document": {"text": "b"}}]}


class Server:
    """A loopback HTTP/1.1 server; routes maps (method, path) to handler(h, body)."""

    def __init__(self):
        self.seen = []
        self.routes = {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def handle_one(self):
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length) if length else b""
                outer.seen.append((self.command, self.path, dict(self.headers), body))
                route = outer.routes.get((self.command, self.path))
                if route is None:
                    return self.reply(404, {"error": {"code": 404, "message": "no route"}})
                route(self, body)

            do_GET = do_POST = handle_one

            def reply(self, status, payload, headers=()):
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                if not any(name.lower() == "content-length" for name, _ in headers):
                    self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.httpd.handle_error = lambda request, client_address: None  # clients hanging up is expected
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.json(("GET", "/api/v1/endpoints/zdr"), LISTING)

    def json(self, key, payload, status=200, headers=()):
        self.routes[key] = lambda h, _body: h.reply(status, payload, headers)

    def posts(self):
        return [s for s in self.seen if s[0] == "POST"]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class Loopback(httpx.HTTPTransport):
    """Test-only: connects to the local server while the request still names openrouter.ai."""

    def __init__(self, port):
        super().__init__(retries=0)
        self.port = port

    def handle_request(self, request):
        assert request.url.scheme == "https" and request.url.host == "openrouter.ai"
        url = request.url.copy_with(scheme="http", host="127.0.0.1", port=self.port)
        local = httpx.Request(request.method, url, headers=request.headers, stream=request.stream)
        local.extensions = request.extensions  # carries the module's timeouts
        return super().handle_request(local)


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_ZDR_VERIFIED", "true")
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    s = Server()
    yield s
    s.close()


def provider(server):
    return prov.Provider(transport=Loopback(server.port))


def bare(error):
    assert CANARY not in str(error) and KEY not in str(error)
    assert error.__cause__ is None and error.__context__ is None


def test_round_trip_over_http(server):
    server.json(("POST", "/api/v1/embeddings"), embeddings(2))
    server.json(("POST", "/api/v1/rerank"), ranking())
    p = provider(server)
    assert p.embed(["a", "b"]) == [vector(0), vector(1)]
    assert p.rerank("q", ["a", "b"], 1) == [(1, 0.7)]
    (get_zdr, post_embed, get_zdr_again, post_rerank) = server.seen
    assert [s[:2] for s in server.seen] == [
        ("GET", "/api/v1/endpoints/zdr"),
        ("POST", "/api/v1/embeddings"),
        ("GET", "/api/v1/endpoints/zdr"),
        ("POST", "/api/v1/rerank"),
    ]
    for method, _path, headers, body in server.seen:
        headers = {k.lower(): v for k, v in headers.items()}
        assert headers["host"] == "openrouter.ai"
        assert headers["accept-encoding"] == "identity"
        assert ("authorization" in headers) == (method == "POST")
        if method == "POST":
            assert headers["authorization"] == "Bearer " + KEY
            assert json.loads(body)["provider"]["zdr"] is True


CANONICAL_REQUEST = {
    "model": "openai/text-embedding-3-large",
    "input": ["a", "b"],
    "encoding_format": "float",
    "provider": {"only": ["azure"], "allow_fallbacks": False, "zdr": True, "data_collection": "deny"},
}


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(embeddings(2), id="canonical id, provider omitted"),
        pytest.param({**embeddings(2), "provider": "Azure"}, id="canonical id, Azure"),
        pytest.param({**embeddings(2), "model": "text-embedding-3-large", "provider": "Azure"}, id="Azure's id, Azure"),
    ],
)
def test_embedding_answer_ids_over_http(server, answer):
    server.json(("POST", "/api/v1/embeddings"), answer)
    assert provider(server).embed(["a", "b"]) == [vector(0), vector(1)]
    ((_method, path, _headers, body),) = server.posts()
    assert path == "/api/v1/embeddings"
    assert json.loads(body) == CANONICAL_REQUEST


@pytest.mark.parametrize(
    "provider_field",
    [
        pytest.param({}, id="provider omitted"),
        pytest.param({"provider": None}, id="provider null"),
        pytest.param({"provider": "OpenAI"}, id="another provider"),
    ],
)
def test_azures_id_without_azure_fails_over_http(server, provider_field):
    server.json(("POST", "/api/v1/embeddings"), {**embeddings(2), "model": "text-embedding-3-large", **provider_field})
    with pytest.raises(prov.ProviderError) as info:
        provider(server).embed([CANARY, "b"])
    assert str(info.value) == "embedding answer names another model"
    bare(info.value)


CANONICAL_RERANK_REQUEST = {
    "model": "cohere/rerank-5-pro",
    "query": "q",
    "documents": ["a", "b"],
    "top_n": 1,
    "provider": {"only": ["cohere"], "allow_fallbacks": False, "zdr": True, "data_collection": "deny"},
}


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(ranking(), id="canonical id, provider omitted"),
        pytest.param({**ranking(), "provider": "Cohere"}, id="canonical id, Cohere"),
        pytest.param({**ranking(), "model": "rerank-v5.0-pro", "provider": "Cohere"}, id="Cohere's id, Cohere"),
    ],
)
def test_rerank_answer_ids_over_http(server, answer):
    server.json(("POST", "/api/v1/rerank"), answer)
    assert provider(server).rerank("q", ["a", "b"], 1) == [(1, 0.7)]
    ((_method, path, _headers, body),) = server.posts()
    assert path == "/api/v1/rerank"
    assert json.loads(body) == CANONICAL_RERANK_REQUEST


@pytest.mark.parametrize(
    "provider_field",
    [
        pytest.param({}, id="provider omitted"),
        pytest.param({"provider": None}, id="provider null"),
        pytest.param({"provider": "Azure"}, id="another provider"),
    ],
)
def test_cohere_id_without_cohere_fails_over_http(server, provider_field):
    server.json(("POST", "/api/v1/rerank"), {**ranking(), "model": "rerank-v5.0-pro", **provider_field})
    with pytest.raises(prov.ProviderError) as info:
        provider(server).rerank("q", [CANARY, "b"], 1)
    assert str(info.value) == "rerank answer names another model"
    bare(info.value)


def test_zdr_redirect_is_not_followed(server):
    server.json(("GET", "/api/v1/endpoints/zdr"), b"", 302, [("Location", "/x")])
    server.json(("GET", "/x"), LISTING)
    with pytest.raises(prov.ProviderError):
        provider(server).embed(["a"])
    assert [s[:2] for s in server.seen] == [("GET", "/api/v1/endpoints/zdr")]


def test_inference_redirect_is_not_followed(server):
    server.json(("POST", "/api/v1/embeddings"), b"", 307, [("Location", "/x")])
    server.json(("POST", "/x"), embeddings(1))
    with pytest.raises(prov.ProviderError):
        provider(server).embed(["a"])
    assert [s[1] for s in server.posts()] == ["/api/v1/embeddings"]


def test_declared_oversize_is_refused(server, monkeypatch):
    monkeypatch.setattr(prov, "_MAX_ANSWER", 1 << 12)
    server.json(("POST", "/api/v1/embeddings"), embeddings(1))
    with pytest.raises(prov.ProviderError, match="too large"):
        provider(server).embed(["a"])


def test_undeclared_oversize_is_cut_off(server, monkeypatch):
    monkeypatch.setattr(prov, "_MAX_ANSWER", 1 << 16)

    def chunked(h, _body):
        h.send_response(200)
        h.send_header("Transfer-Encoding", "chunked")
        h.end_headers()
        try:
            for _ in range(64):
                h.wfile.write(b"4000\r\n" + b" " * 0x4000 + b"\r\n")
            h.wfile.write(b"0\r\n\r\n")
        except OSError:
            pass  # the client hung up at its cap, as it should

    server.routes[("POST", "/api/v1/embeddings")] = chunked
    with pytest.raises(prov.ProviderError, match="too large"):
        provider(server).embed(["a"])


def test_slow_drip_hits_the_deadline(server, monkeypatch):
    monkeypatch.setattr(prov, "_DEADLINE", 0.5)

    def drip(h, _body):
        h.send_response(200)
        h.send_header("Transfer-Encoding", "chunked")
        h.end_headers()
        try:
            for _ in range(30):
                h.wfile.write(b"1\r\n \r\n")
                h.wfile.flush()
                time.sleep(0.1)
        except OSError:
            pass

    server.routes[("POST", "/api/v1/embeddings")] = drip
    start = time.monotonic()
    with pytest.raises(prov.ProviderError, match="too slow"):
        provider(server).embed(["a"])
    assert time.monotonic() - start < 2


def test_late_headers_wait_only_for_the_time_left(server, monkeypatch):
    monkeypatch.setattr(prov, "_DEADLINE", 0.4)

    def late(h, _body):
        time.sleep(1.5)
        try:
            h.reply(200, embeddings(1))
        except OSError:
            pass  # the client gave up at its deadline, as it should

    server.routes[("POST", "/api/v1/embeddings")] = late
    start = time.monotonic()
    with pytest.raises(prov.ProviderError, match="too slow") as info:
        provider(server).embed([CANARY])
    assert time.monotonic() - start < 1.0
    bare(info.value)


def test_silent_server_hits_the_read_timeout(server, monkeypatch):
    monkeypatch.setattr(prov, "_TIMEOUT", httpx.Timeout(0.3))
    def silent(h, _body):
        time.sleep(1.5)
        h.close_connection = True

    server.routes[("POST", "/api/v1/embeddings")] = silent
    start = time.monotonic()
    with pytest.raises(prov.ProviderError) as info:
        provider(server).embed(["a"])
    assert time.monotonic() - start < 1.2
    bare(info.value)


def test_gzip_answer_is_refused(server):
    raw = gzip.compress(json.dumps(embeddings(1)).encode())
    server.json(("POST", "/api/v1/embeddings"), raw, 200, [("Content-Encoding", "gzip")])
    with pytest.raises(prov.ProviderError, match="encoded"):
        provider(server).embed(["a"])


def test_closed_port_fails_closed(server):
    port = server.port
    server.close()
    server.close = lambda: None
    with pytest.raises(prov.ProviderError) as info:
        prov.Provider(transport=Loopback(port)).embed([CANARY])
    bare(info.value)


# --- the synthetic smoke's denial probes over loopback ----------------------------------

PROBES = (("openai/text-embedding-3-small", "azure"), ("cohere/rerank-5-fast", "cohere"))
SMOKE_LISTING = {
    "data": LISTING["data"]
    + [{**entry, "model_id": model} for entry, (model, _) in zip(LISTING["data"], PROBES)]
}
# Synthetic wording only: no provider's verbatim text is assumed.
GUARDRAIL_404 = {
    "error": {
        "code": 404,
        "message": "Model is blocked by this guardrail; endpoints follow the data policy.",
        "metadata": {"failed_routing_step": "synthetic-step"},
    }
}
SEEN_404 = "HTTP 404 observed with guardrail model-refusal wording, cause not checked"
LIMIT = 16 << 10


def smoke_routes(server, probe):
    """Both pinned models answer as expected; each probe model gets probe(h, model)."""
    server.json(("GET", "/api/v1/endpoints/zdr"), SMOKE_LISTING)

    def embed(h, body):
        request = json.loads(body)
        if request["model"] != prov.EMBED_MODEL:
            return probe(h, request["model"])
        h.reply(200, embeddings(len(request["input"])))

    def rerank(h, body):
        request = json.loads(body)
        if request["model"] != prov.RERANK_MODEL:
            return probe(h, request["model"])
        result = {"index": 1, "relevance_score": 0.8, "document": {"text": request["documents"][1]}}
        h.reply(200, {"model": prov.RERANK_MODEL, "results": [result]})

    server.routes[("POST", "/api/v1/embeddings")] = embed
    server.routes[("POST", "/api/v1/rerank")] = rerank


def probe_models(server):
    return [json.loads(body)["model"] for _, _, _, body in server.posts()[2:]]


def test_smoke_accepts_the_guardrail_404_pair_over_http(server, capsys):
    smoke_routes(server, lambda h, _model: h.reply(404, GUARDRAIL_404))
    code = prov.main(["--smoke"], transport=Loopback(server.port))
    lines = capsys.readouterr().out.splitlines()
    assert lines[2:4] == [f"seen probe {model} via {slug}: {SEEN_404}" for model, slug in PROBES]
    assert code == 0 and lines[-1] == prov.STOP
    assert probe_models(server) == [model for model, _ in PROBES]


def failed(model, status=404):
    return f"smoke FAILED: denial probe {model} answered HTTP {status}, expected 403 or a recognized guardrail 404"


def run_smoke(server, capsys):
    code = prov.main(["--smoke"], transport=Loopback(server.port))
    return code, capsys.readouterr().out.splitlines()


def padded(size):
    raw = json.dumps(GUARDRAIL_404).encode()
    return raw + b" " * (size - len(raw))


def test_smoke_reads_a_probes_404_up_to_16_kib_over_http(server, capsys):
    smoke_routes(server, lambda h, _model: h.reply(404, padded(LIMIT)))
    code, lines = run_smoke(server, capsys)
    assert (code, lines[2:4]) == (0, [f"seen probe {model} via {slug}: {SEEN_404}" for model, slug in PROBES])


def test_smoke_mixes_403_and_a_guardrail_404_over_http(server, capsys):
    replies = {PROBES[0][0]: (403, {"error": {"code": 403, "message": CANARY}}), PROBES[1][0]: (404, GUARDRAIL_404)}
    smoke_routes(server, lambda h, model: h.reply(*replies[model]))
    code, lines = run_smoke(server, capsys)
    assert code == 0 and lines[2:4] == [
        f"seen probe {PROBES[0][0]} via azure: HTTP 403 observed, cause not checked",
        f"seen probe {PROBES[1][0]} via cohere: {SEEN_404}",
    ]
    assert CANARY not in "\n".join(lines)


def chunked_over_limit(h, _model):
    h.send_response(404)
    h.send_header("Transfer-Encoding", "chunked")
    h.end_headers()
    raw = padded(LIMIT + 1)
    try:
        for start in range(0, len(raw), 0x1000):
            piece = raw[start : start + 0x1000]
            h.wfile.write(b"%x\r\n" % len(piece) + piece + b"\r\n")
        h.wfile.write(b"0\r\n\r\n")
    except OSError:
        pass  # the client hung up at its cap, as it should


NOT_RECOGNIZED_OVER_HTTP = {
    "generic 404": lambda h, _model: h.reply(404, {"error": {"code": 404, "message": "no route"}}),
    "declared over 16 KiB": lambda h, _model: h.reply(404, padded(LIMIT + 1)),
    "undeclared over 16 KiB": chunked_over_limit,
    "gzip": lambda h, _model: h.reply(404, gzip.compress(json.dumps(GUARDRAIL_404).encode()), [("Content-Encoding", "gzip")]),
}


@pytest.mark.parametrize("case", sorted(NOT_RECOGNIZED_OVER_HTTP))
def test_smoke_fails_closed_on_another_404_over_http(server, case, capsys):
    smoke_routes(server, NOT_RECOGNIZED_OVER_HTTP[case])
    code, lines = run_smoke(server, capsys)
    assert (code, lines[2:]) == (1, [failed(PROBES[0][0]), prov.STOP])
    assert probe_models(server) == [PROBES[0][0]]


def test_a_probes_404_redirect_is_not_followed(server, capsys):
    smoke_routes(server, lambda h, _model: h.reply(307, b"", [("Location", "/x")]))
    server.json(("POST", "/x"), GUARDRAIL_404, 404)
    code, lines = run_smoke(server, capsys)
    assert (code, lines[2:]) == (1, [failed(PROBES[0][0], 307), prov.STOP])
    assert [path for _, path, _, _ in server.posts()] == ["/api/v1/embeddings", "/api/v1/rerank", "/api/v1/embeddings"]


def test_a_probes_404_that_never_ends_hits_the_read_timeout(server, monkeypatch, capsys):
    monkeypatch.setattr(prov, "_TIMEOUT", httpx.Timeout(0.3))
    release = threading.Event()
    raw = json.dumps(GUARDRAIL_404).encode()

    def unfinished(h, _model):
        h.send_response(404)
        h.send_header("Content-Length", str(len(raw) + 64))
        h.end_headers()
        h.wfile.write(raw)
        h.wfile.flush()
        release.wait(5)  # holds the connection open until the test is done
        h.close_connection = True

    smoke_routes(server, unfinished)
    start = time.monotonic()
    try:
        code, lines = run_smoke(server, capsys)
    finally:
        release.set()
    assert time.monotonic() - start < 2
    assert (code, lines[2:]) == (1, ["smoke FAILED: OpenRouter answer too slow", prov.STOP])


def test_no_404_text_reaches_output_or_logs(server, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    message = f"Model '{CANARY}' is denied by your guardrail. Endpoints must match your data policy."
    error = {"code": 404, "message": message, "metadata": {"failed_routing_step": CANARY}}
    smoke_routes(server, lambda h, _model: h.reply(404, {"error": error}))
    code, lines = run_smoke(server, capsys)
    assert code == 0 and lines[2:4] == [f"seen probe {model} via {slug}: {SEEN_404}" for model, slug in PROBES]
    assert caplog.records
    for text in ["\n".join(lines), *(record.getMessage() for record in caplog.records)]:
        assert CANARY not in text and KEY not in text


def test_nothing_sensitive_reaches_the_logs(server, caplog):
    caplog.set_level(logging.DEBUG)
    server.json(("POST", "/api/v1/embeddings"), {"error": {"code": 500, "message": CANARY}}, 500)
    with pytest.raises(prov.ProviderError) as info:
        provider(server).embed([CANARY + " text"])
    bare(info.value)
    server.json(("POST", "/api/v1/embeddings"), embeddings(1))
    provider(server).embed([CANARY + " text"])
    assert caplog.records, "httpx and httpcore should have logged something at DEBUG"
    for record in caplog.records:
        assert CANARY not in record.getMessage() and KEY not in record.getMessage()
