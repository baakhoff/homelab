"""The knowledge HTTP API: GET /healthz, GET /v1/status, POST /v1/search, POST /v1/retrieve.

Every /v1 request is bounded and validated before any work: the bearer
token, a rate limit, no query string, JSON only, a 4 KiB body read with a
cap, then the exact request shape. Only then is the provider, the store or a
source touched, in a worker thread, with a cap on requests in flight. Errors
are one fixed word; logs are telemetry events of fixed words and counters.
There is no OpenAPI, docs, redirect or metrics route.
"""
from __future__ import annotations

import hmac
import json
import threading
import time
import unicodedata
from collections.abc import Callable

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from knowledge import retrieval, telemetry
from knowledge.config import ConfigError, Settings
from knowledge.deps import Deps

MAX_BODY = 4096
MAX_RESPONSE = 256 * 1024
MAX_QUERY_CHARS = 512
MAX_LIMIT, DEFAULT_LIMIT = 10, 5
STATUS = {"ok": 200, "bad_request": 400, "unauthorized": 401, "not_found": 404, "method_not_allowed": 405,
          "too_large": 413, "unsupported": 415, "rate_limited": 429, "internal": 500, "disabled": 503,
          "busy": 503, "unavailable": 503}
HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}


class Refused(Exception):
    def __init__(self, outcome: str, stage: str | None = None):
        self.outcome, self.stage = outcome, stage


def _reply(outcome: str, payload: dict | None = None) -> Response:
    body = json.dumps(payload if payload is not None else {"error": outcome}, ensure_ascii=False,
                      allow_nan=False, separators=(",", ":")).encode()
    if len(body) > MAX_RESPONSE:
        outcome, body = "internal", b'{"error":"internal"}'
    return Response(body, STATUS[outcome], headers=HEADERS, media_type="application/json")


class _Bucket:
    """A token bucket shared by every caller: the service has one principal."""

    def __init__(self, per_minute: int, burst: int, clock: Callable[[], float]):
        self.rate, self.burst, self.clock = per_minute / 60.0, burst, clock
        self.tokens, self.last, self.lock = float(burst), clock(), threading.Lock()

    def take(self) -> bool:
        with self.lock:
            now = self.clock()
            self.tokens = min(self.burst, self.tokens + (now - self.last) * self.rate)
            self.last = now
            if self.tokens < 1:
                return False
            self.tokens -= 1
            return True


def _unique(pairs):
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate key")
    return dict(pairs)


def _reject_constant(name):
    raise ValueError("non-finite number")


def parse(body: bytes, enabled: tuple[str, ...]) -> tuple[str, list[str], int]:
    """The (query, sources, limit) of a search body, or Refused("bad_request")."""
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise Refused("bad_request") from None
    if not isinstance(data, dict) or "query" not in data or not data.keys() <= {"query", "sources", "limit"}:
        raise Refused("bad_request")
    query, sources, limit = data["query"], data.get("sources", []), data.get("limit", DEFAULT_LIMIT)
    if type(query) is not str or not 0 < len(query := query.strip()) <= MAX_QUERY_CHARS or any(
            unicodedata.category(ch) in ("Cc", "Cs") and ch not in "\t\n\r" for ch in query):
        raise Refused("bad_request")
    if type(sources) is not list or not all(type(s) is str and s in enabled for s in sources) \
            or len(set(sources)) != len(sources):
        raise Refused("bad_request")
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise Refused("bad_request")
    return query, sources or list(enabled), limit


def create_app(settings: Settings, deps: Deps, *, rate_per_minute: int = 60, burst: int = 20, in_flight: int = 4,
               clock: Callable[[], float] = time.monotonic) -> FastAPI:
    if settings.token is None:
        raise ConfigError("KNOWLEDGE_TOKEN must be set for the API")
    token = settings.token.encode()
    bucket = _Bucket(rate_per_minute, burst, clock)
    busy = [0]  # requests in flight; only the event loop thread changes it
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    @app.exception_handler(HTTPException)
    async def _routing(request, exc):
        return _reply({404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "bad_request"))

    def admit(request: Request) -> None:
        scheme, _, credential = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(credential.encode(), token):
            raise Refused("unauthorized")
        if not bucket.take():
            raise Refused("rate_limited")
        if request.url.query:
            raise Refused("bad_request")

    async def read(request: Request) -> bytes:
        kind = request.headers.get("content-type", "").partition(";")[0].strip().lower()
        if kind != "application/json":
            raise Refused("unsupported")
        declared = request.headers.get("content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY):
            raise Refused("too_large")
        body = bytearray()
        async for part in request.stream():
            body += part
            if len(body) > MAX_BODY:
                raise Refused("too_large")
        return bytes(body)

    async def run(route: str, request: Request, work) -> Response:
        started, fields = time.monotonic(), {}
        try:
            payload, fields = await work()
            outcome = "ok"
        except Refused as refused:
            payload, outcome = None, refused.outcome
            if refused.stage:
                fields = {"stage": refused.stage}
        except Exception:
            payload, outcome = None, "internal"
        telemetry.emit("api", route=route, outcome=outcome, ms=int((time.monotonic() - started) * 1000), **fields)
        return _reply(outcome, payload)

    async def in_worker(fn, *args, **kwargs):
        if busy[0] >= in_flight:
            raise Refused("busy")
        busy[0] += 1
        try:
            return await run_in_threadpool(fn, *args, **kwargs)
        except retrieval.Unavailable as failure:
            raise Refused("unavailable", failure.stage) from None
        finally:
            busy[0] -= 1

    @app.get("/healthz")
    async def healthz() -> Response:
        return _reply("ok", {"status": "ok"})

    @app.get("/v1/status")
    async def v1_status(request: Request) -> Response:
        async def work():
            admit(request)
            if not settings.sources:
                return {"sources": []}, {}
            rows = await in_worker(retrieval.status, deps, list(settings.sources))
            return {"sources": rows}, {"documents": sum(r["documents"] for r in rows)}
        return await run("status", request, work)

    def searcher(route: str, rerank: bool):
        async def endpoint(request: Request) -> Response:
            async def work():
                admit(request)
                query, sources, limit = parse(await read(request), settings.sources)
                if not (settings.zdr_verified and settings.sources):
                    raise Refused("disabled")
                found = await in_worker(retrieval.find, deps, query, sources, limit, rerank=rerank)
                return {"hits": found.hits}, {"hits": len(found.hits), "candidates": found.candidates,
                                              "checked": found.checked, "dropped": found.dropped}
            return await run(route, request, work)
        return endpoint

    app.add_api_route("/v1/search", searcher("search", False), methods=["POST"])
    app.add_api_route("/v1/retrieve", searcher("retrieve", True), methods=["POST"])
    return app


def server_config(app: FastAPI, host: str = "0.0.0.0", port: int = 8080) -> uvicorn.Config:
    """Uvicorn as the image runs it: no access log, proxy headers, server header or websockets."""
    return uvicorn.Config(app, host=host, port=port, http="h11", ws="none", lifespan="off", log_config=None,
                          access_log=False, server_header=False, proxy_headers=False, limit_concurrency=32,
                          timeout_keep_alive=5, h11_max_incomplete_event_size=16 * 1024,
                          timeout_graceful_shutdown=10)
