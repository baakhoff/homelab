"""The HTTP contract, exercised over a real loopback connection."""
import json
import logging
import threading

import httpx
import pytest

import fakes
from knowledge import api
from knowledge.config import ConfigError, Settings
from knowledge.deps import Deps
from loopback import running

TOKEN = "K" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CANARY = "canaryquery"


def settings(**env):
    base = {"KNOWLEDGE_TOKEN": TOKEN, "KNOWLEDGE_SOURCES": "outline,paperless", "KNOWLEDGE_ZDR_VERIFIED": "true"}
    return Settings.from_env({**base, **env})


class World:
    def __init__(self):
        self.outline = fakes.Source("outline", [
            fakes.document(id="net", title="Network", text="# Bridge\n\nThe bridge carries vlan traffic."),
        ])
        self.paperless = fakes.Source("paperless", [
            fakes.document(source="paperless", id="42", title="Invoice", text="Invoice for the switch."),
        ])
        self.store, self.provider = fakes.Store(), fakes.Provider()
        fakes.indexed(self.store, self.outline, self.paperless)
        self.deps = Deps(provider=self.provider, store=self.store,
                         sources=fakes.Sources(self.outline, self.paperless), fingerprint=fakes.fingerprint)


@pytest.fixture
def world():
    return World()


@pytest.fixture
def client(world):
    with running(api.create_app(settings(), world.deps)) as url, httpx.Client(base_url=url, timeout=10) as c:
        yield c


def post(client, path, body, headers=AUTH, **kwargs):
    return client.post(path, content=json.dumps(body) if not isinstance(body, (bytes, str)) else body,
                       headers={"Content-Type": "application/json", **headers}, **kwargs)


# -- routes and authentication ----------------------------------------------

def test_healthz_needs_no_token_and_touches_nothing(client, world):
    response = client.get("/healthz")
    assert (response.status_code, response.json()) == (200, {"status": "ok"})
    assert world.store.searches == [] and world.provider.embedded == []


@pytest.mark.parametrize("headers", [
    {}, {"Authorization": "Bearer " + "x" * 40}, {"Authorization": TOKEN}, {"Authorization": f"Basic {TOKEN}"},
    {"Authorization": f"Bearer  {TOKEN}"}, {"Authorization": f"Bearer {TOKEN}x"}, {"Authorization": f"Bearer {TOKEN[:-1]}"},
])
def test_every_v1_route_needs_the_exact_bearer_token(client, world, headers):
    for response in (client.get("/v1/status", headers=headers),
                     post(client, "/v1/search", {"query": "bridge"}, headers),
                     post(client, "/v1/retrieve", {"query": "bridge"}, headers)):
        assert (response.status_code, response.json()) == (401, {"error": "unauthorized"})
    assert world.store.searches == [] and world.provider.embedded == []


@pytest.mark.parametrize(("method", "path"), [
    ("GET", "/docs"), ("GET", "/redoc"), ("GET", "/openapi.json"), ("GET", "/metrics"), ("GET", "/"),
    ("GET", "/v1/status/"), ("POST", "/v1/search/"), ("GET", "/v1/search"), ("POST", "/v1/status"),
    ("PUT", "/v1/retrieve"), ("POST", "/healthz"),
])
def test_nothing_else_is_served_and_nothing_redirects(client, method, path):
    response = client.request(method, path, headers=AUTH)
    assert response.status_code in (404, 405) and not response.is_redirect
    assert response.json() in ({"error": "not_found"}, {"error": "method_not_allowed"})


def test_responses_are_not_cached_and_do_not_name_the_server(client):
    response = client.get("/v1/status", headers=AUTH)
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "server" not in response.headers


def test_the_api_refuses_to_start_without_a_token(world):
    with pytest.raises(ConfigError):
        api.create_app(Settings.from_env({"KNOWLEDGE_SOURCES": "outline"}), world.deps)


# -- results -------------------------------------------------------------------

def test_status_lists_the_enabled_sources(client):
    response = client.get("/v1/status", headers=AUTH)
    assert response.json() == {"sources": [
        {"source": "outline", "documents": 1, "passages": 1, "synced_at": "2026-12-17T03:00:00+00:00"},
        {"source": "paperless", "documents": 1, "passages": 1, "synced_at": "2026-12-17T03:00:00+00:00"},
    ]}


def test_search_answers_with_exactly_the_hit_fields(client, world):
    response = post(client, "/v1/search", {"query": "  bridge  ", "sources": ["outline"], "limit": 2})
    assert response.status_code == 200
    assert response.json() == {"hits": [{
        "source": "outline", "id": "net", "title": "Network",
        "text": "Network \u203a Bridge\n\nThe bridge carries vlan traffic.",
        "url": "/doc/net", "updated_at": "2026-12-01T10:00:00Z", "score": 1.0}]}
    assert world.provider.embedded == [["bridge"]] and world.store.searches == [(["outline"], "bridge", 6)]


def test_defaults_are_every_enabled_source_and_five_hits(client, world):
    assert post(client, "/v1/search", {"query": "switch"}).status_code == 200
    assert world.store.searches == [(["outline", "paperless"], "switch", 15)]


def test_retrieve_reranks(client, world):
    response = post(client, "/v1/retrieve", {"query": "invoice switch"})
    assert [h["id"] for h in response.json()["hits"]] == ["42"]
    assert len(world.provider.reranked) == 1


# -- request validation ----------------------------------------------------

@pytest.mark.parametrize("body", [
    b"not json", b"[]", b'"bridge"', b"{}", b'{"query": "a", "query": "b"}', b'{"query": "a", "limit": NaN}',
    b'{"query": "\\ud800"}', b"[" * 2000 + b"]" * 2000, b'{"query": "a"} trailing',
    {"query": ""}, {"query": "   "}, {"query": 5}, {"query": None}, {"query": "a" * 513},
    {"query": "a\u0000b"}, {"query": "bell\u0007"}, {"query": "ok", "extra": 1},
    {"query": "ok", "sources": "outline"}, {"query": "ok", "sources": ["outline", "outline"]},
    {"query": "ok", "sources": ["vikunja"]}, {"query": "ok", "sources": ["telegram"]}, {"query": "ok", "sources": [1]},
    {"query": "ok", "sources": None}, {"query": "ok", "limit": 0}, {"query": "ok", "limit": 11},
    {"query": "ok", "limit": True}, {"query": "ok", "limit": 5.0}, {"query": "ok", "limit": "5"},
    {"query": "ok", "limit": None}, {"query": "ok", "limit": 10 ** 30},
])
def test_malformed_requests_are_refused_before_any_work(client, world, body):
    for path in ("/v1/search", "/v1/retrieve"):
        response = post(client, path, body)
        assert (response.status_code, response.json()) == (400, {"error": "bad_request"})
    assert world.store.searches == [] and world.provider.embedded == [] and world.deps.sources.calls == []


def test_a_query_of_exactly_512_characters_is_accepted(client):
    assert post(client, "/v1/search", {"query": "a" * 512}).status_code == 200


def test_a_multiline_query_is_accepted(client):
    assert post(client, "/v1/search", {"query": "bridge\nvlan\tports"}).status_code == 200


def test_validation_errors_never_echo_the_request(client):
    response = post(client, "/v1/search", {"query": CANARY, "sources": [CANARY]})
    assert response.status_code == 400 and CANARY not in response.text


def test_a_query_string_is_refused(client):
    response = client.post("/v1/search?q=x", content=b'{"query": "x"}',
                           headers={"Content-Type": "application/json", **AUTH})
    assert (response.status_code, response.json()) == (400, {"error": "bad_request"})


@pytest.mark.parametrize("content_type", [None, "text/plain", "application/x-www-form-urlencoded", "application/jsonx"])
def test_only_json_is_accepted(client, content_type):
    headers = {**AUTH, **({"Content-Type": content_type} if content_type else {})}
    response = client.post("/v1/search", content=b'{"query": "x"}', headers=headers)
    assert (response.status_code, response.json()) == (415, {"error": "unsupported"})


def test_json_with_a_charset_is_accepted(client):
    response = client.post("/v1/search", content=b'{"query": "x"}',
                           headers={**AUTH, "Content-Type": "application/json; charset=utf-8"})
    assert response.status_code == 200


def test_a_declared_large_body_is_refused(client, world):
    response = post(client, "/v1/search", {"query": "a", "pad": "x" * api.MAX_BODY})
    assert (response.status_code, response.json()) == (413, {"error": "too_large"})


def test_a_streamed_large_body_is_refused(client, world):
    def chunks():
        yield b'{"query": "'
        for _ in range(10):
            yield b"x" * 1024
        yield b'"}'
    response = client.post("/v1/search", content=chunks(), headers={"Content-Type": "application/json", **AUTH})
    assert (response.status_code, response.json()) == (413, {"error": "too_large"})
    assert world.provider.embedded == []


# -- gates and failures -------------------------------------------------------

def test_without_the_zdr_attestation_nothing_reaches_the_provider(world):
    app = api.create_app(settings(KNOWLEDGE_ZDR_VERIFIED="True"), world.deps)
    with running(app) as url, httpx.Client(base_url=url) as client:
        for path in ("/v1/search", "/v1/retrieve"):
            response = post(client, path, {"query": "bridge"})
            assert (response.status_code, response.json()) == (503, {"error": "disabled"})
        assert client.get("/v1/status", headers=AUTH).status_code == 200
    assert world.provider.embedded == [] and world.store.searches == []


def test_without_sources_search_is_off_and_status_is_empty(world):
    app = api.create_app(settings(KNOWLEDGE_SOURCES=""), world.deps)
    with running(app) as url, httpx.Client(base_url=url) as client:
        response = post(client, "/v1/search", {"query": "bridge"})
        assert (response.status_code, response.json()) == (503, {"error": "disabled"})
        assert client.get("/v1/status", headers=AUTH).json() == {"sources": []}
    assert world.provider.embedded == [] and world.store.searches == []


@pytest.mark.parametrize("fail", ["embed", "rerank"])
def test_a_provider_failure_is_a_503_without_content(client, world, caplog, fail):
    caplog.set_level(logging.DEBUG)
    world.provider.fail = fail
    response = post(client, "/v1/retrieve", {"query": CANARY + " bridge"})
    assert (response.status_code, response.json()) == (503, {"error": "unavailable"})
    assert "canary" not in caplog.text


def test_a_store_failure_is_a_503_on_status_too(client, world):
    world.store.fail = "status"
    response = client.get("/v1/status", headers=AUTH)
    assert (response.status_code, response.json()) == (503, {"error": "unavailable"})


def test_an_unexpected_error_is_a_contentless_500(client, world, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)

    def broken(*args, **kwargs):
        raise RuntimeError("canary internal detail")
    monkeypatch.setattr(api.retrieval, "find", broken)
    response = post(client, "/v1/search", {"query": "bridge"})
    assert (response.status_code, response.json()) == (500, {"error": "internal"})
    assert "canary" not in caplog.text and "Traceback" not in caplog.text


def test_each_request_logs_one_contentless_event(client, caplog):
    caplog.set_level(logging.INFO, logger="knowledge")
    post(client, "/v1/search", {"query": CANARY + " bridge", "sources": ["outline"]})
    post(client, "/v1/search", {"query": CANARY, "limit": 99})
    events = [json.loads(r.getMessage()) for r in caplog.records if r.name == "knowledge"]
    assert [(e["route"], e["outcome"]) for e in events] == [("search", "ok"), ("search", "bad_request")]
    assert events[0]["hits"] == 1 and events[0]["candidates"] == 1 and events[0]["checked"] == 1
    assert "canary" not in caplog.text and "net" not in json.dumps(events)


# -- limits --------------------------------------------------------------------

def test_requests_beyond_the_rate_are_refused(world):
    now = [0.0]
    app = api.create_app(settings(), world.deps, rate_per_minute=60, burst=3, clock=lambda: now[0])
    with running(app) as url, httpx.Client(base_url=url) as client:
        codes = [client.get("/v1/status", headers=AUTH).status_code for _ in range(4)]
        assert codes == [200, 200, 200, 429]
        assert client.get("/v1/status", headers=AUTH).json() == {"error": "rate_limited"}
        now[0] += 1.0  # one token per second at 60 a minute
        assert client.get("/v1/status", headers=AUTH).status_code == 200
        assert client.get("/healthz").status_code == 200


def test_requests_beyond_the_concurrency_limit_are_refused(world):
    entered, release = threading.Semaphore(0), threading.Event()
    embed = world.provider.embed

    def slow(texts):
        entered.release()
        release.wait(10)
        return embed(texts)
    world.provider.embed = slow
    app = api.create_app(settings(), world.deps, in_flight=2)
    with running(app) as url, httpx.Client(base_url=url, timeout=10) as client:
        results = []
        threads = [threading.Thread(target=lambda: results.append(post(client, "/v1/search", {"query": "x"}).status_code))
                   for _ in range(2)]
        for t in threads:
            t.start()
        assert entered.acquire(timeout=5) and entered.acquire(timeout=5)
        third = post(client, "/v1/search", {"query": "x"})
        release.set()
        for t in threads:
            t.join(10)
    assert (third.status_code, third.json()) == (503, {"error": "busy"})
    assert sorted(results) == [200, 200]
