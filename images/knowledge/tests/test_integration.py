"""End to end: the real modules, from the sources through sync, the store and the API.

production() builds the real provider, sources and store; the only test
seams are the HTTP transport it is given (World.routes, which reaches the
synthetic services on loopback and nothing else) and the store backend:
loopback fakes always, and in CI also real PostgreSQL and Qdrant on their
own loopback. A socket guard fails any test that tries to leave loopback.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import socket
import sys
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from knowledge import __main__ as server_entrypoint
from knowledge import api, config, passages, retrieval, sources, storage, sync
from knowledge import provider as prov
from knowledge.config import Settings
from knowledge.deps import production
from knowledge.storage import store as store_module
from loopback import running
from world import Offline, World, zdr_listing

sys.path.insert(0, str(Path(__file__).resolve().parent / "storage"))
from storage_backends import FakeBackend, RealBackend, real_stores_requested  # noqa: E402

TOKEN = "Integration0" * 4
PROVIDER_KEY = "sk-or" + "-v1-" + "0123456789abcdef" * 4  # synthetic, assembled at run time
SOURCE_KEYS = {"OUTLINE_API_KEY": "synthetic-outline-key", "PAPERLESS_API_TOKEN": "synthetic-paperless-key",
               "KARAKEEP_API_KEY": "synthetic-karakeep-key", "VIKUNJA_API_TOKEN": "synthetic-vikunja-key"}
SECRET = "api" + "_key = " + "Zq8vN3pL0xR7tW2y"  # matches the exclusion rule; assembled at run time
STALE, FRESH = "STALE-7f3a", "FRESH-91bc"
HIT = ["source", "id", "title", "text", "url", "updated_at", "score"]
STRICT = {"allow_fallbacks": False, "zdr": True, "data_collection": "deny"}


# -- fixtures -------------------------------------------------------------------------

@pytest.fixture
def offline(monkeypatch):
    guard = Offline(monkeypatch)
    yield guard
    assert guard.attempts == [], "a test tried to leave loopback"


@pytest.fixture
def world(offline):
    synthetic = World()
    yield synthetic
    synthetic.close()


@pytest.fixture(params=["fake", "real"])
def stores(request, monkeypatch):
    if request.param == "real" and not real_stores_requested():
        pytest.skip("real stores run only in CI with KNOWLEDGE_TEST_STORES=true and KNOWLEDGE_TEST_DISPOSABLE=true")
    backend = FakeBackend(monkeypatch) if request.param == "fake" else RealBackend(monkeypatch)
    backend.reset()
    yield backend
    backend.close()


def open_gates(monkeypatch, names="outline,paperless,karakeep,vikunja"):
    for name, value in {**SOURCE_KEYS, "KNOWLEDGE_SOURCES": names, "KNOWLEDGE_ZDR_VERIFIED": "true",
                        "OPENROUTER_API_KEY": PROVIDER_KEY, "KNOWLEDGE_TOKEN": TOKEN}.items():
        monkeypatch.setenv(name, value)


def fill(world: World) -> dict[str, str]:
    """A small synthetic household: something to find in every source, and records to leave out."""
    world.project(3, "Household")  # its id differs from the task's on purpose
    return {
        "ferry": world.outline(1, "Harbour ferry notes", "# Ferry\n\nThe harbour ferry timetable changes in winter. "
                               "The last boat leaves at nine.\n\n## Tickets\n\nBuy tickets at the kiosk."),
        "garden": world.outline(2, "Garden plan", f"Tomatoes go in the greenhouse in April. {STALE} lettuce rows."),
        "boiler": world.outline(3, "Boiler", "Old boiler manual summary: check the pressure valve yearly."),
        "secret": world.outline(4, "Router setup", f"Admin page settings.\n\n{SECRET}"),
        "empty": world.outline(5, "", ""),
        "revoked": world.outline(6, "Withdrawn draft", "Listed, then withdrawn before it was read."),
        "invoice": world.paperless(1, "Invoice 2026-114", "Invoice total 240 EUR for the ferry season pass."),
        "lease": world.paperless(2, "Mietvertrag", "Der Mietvertrag endet am 31. März. 家賃は毎月払います。"),
        "bread": world.karakeep("kb-bread1", "Bread recipe", "Sourdough starter feeding schedule",
                                "Feed the starter twice a day."),
        "task": world.vikunja(7, "Renew ferry season pass",
                              "<p>Before <b>May</b>: renew the <i>ferry</i> pass.</p><script>alert(1)</script>"),
    }


@pytest.fixture
def lab(world, stores, monkeypatch):
    open_gates(monkeypatch)
    ids = fill(world)
    world.missing[("outline", ids["revoked"])] = 404
    return world, production(transport=world.routes), ids


def run_sync(deps, *args) -> int:
    return sync.main(list(args), deps=deps)


@contextmanager
def fresh_entrypoint_logging(monkeypatch):
    """Let logging.basicConfig run as at process startup, not behind pytest's handlers."""
    root, knowledge = logging.getLogger(), logging.getLogger("knowledge")
    levels = root.level, knowledge.level
    with monkeypatch.context() as isolated:
        isolated.setattr(root, "handlers", [])
        try:
            yield
        finally:
            for handler in root.handlers:
                handler.close()
            root.setLevel(levels[0])
            knowledge.setLevel(levels[1])


@contextmanager
def serving(deps):
    app = api.create_app(Settings.from_env(os.environ), deps, rate_per_minute=6000, burst=1000)
    with running(app) as url, httpx.Client(base_url=url, headers={"Authorization": f"Bearer {TOKEN}"},
                                          trust_env=False, timeout=60) as client:
        yield client


def ask(client, route: str, query: str, **fields) -> httpx.Response:
    return client.post(f"/v1/{route}", json={"query": query, **fields})


def hits(response: httpx.Response) -> list[dict]:
    """The hits of a 200 answer, each checked against the HTTP contract."""
    assert response.status_code == 200, response.text
    body = response.json()
    assert list(body) == ["hits"]
    for hit in body["hits"]:
        assert list(hit) == HIT and hit["source"] in config.SOURCES
        assert re.fullmatch(r"[A-Za-z0-9._-]{1,128}", hit["id"]) and len(hit["title"]) <= 256
        assert hit["text"].strip() and len(hit["text"]) <= 1600
        assert hit["url"] == "" or passages.safe_url(hit["url"])
        assert passages.valid_timestamp(hit["updated_at"])
        assert type(hit["score"]) is float and math.isfinite(hit["score"])
    scores = [hit["score"] for hit in body["hits"]]
    assert scores == sorted(scores, reverse=True)
    return body["hits"]


def status(client) -> dict[str, dict]:
    response = client.get("/v1/status")
    assert response.status_code == 200
    return {row["source"]: row for row in response.json()["sources"]}


def live_passages(deps) -> set[str]:
    """Every passage the live records yield now, read straight from the synthetic sources."""
    adapters = deps.sources(list(config.SOURCES))
    return {p for adapter in adapters.values() for doc in adapter.scan() for p in passages.prepare(doc).passages}


# -- isolation ------------------------------------------------------------------------

def test_the_guard_stops_lookups_and_connections_off_loopback(offline):
    with pytest.raises(OSError):
        socket.getaddrinfo("lookup.invalid", 80)
    with socket.socket() as sock, pytest.raises(ConnectionRefusedError):
        sock.connect(("connect.invalid", 80))  # .invalid never resolves, should the guard ever fail
    assert offline.attempts == ["lookup.invalid", "connect.invalid"]
    offline.attempts.clear()


def test_without_the_test_routes_a_source_reaches_nothing(offline, monkeypatch):
    """The default transport is the real one: the guard, not the code under test, stops it."""
    open_gates(monkeypatch)
    deps = production()
    assert deps.fingerprint is storage.fingerprint and deps.store is storage.Store
    with pytest.raises(sources.SourceError):
        deps.sources(["outline"])["outline"].get("00000001-0000-4000-8000-000000000001")
    assert offline.attempts == ["outline.notes.svc.cluster.local"]
    offline.attempts.clear()


def test_the_routes_refuse_every_other_destination(world):
    with httpx.Client(transport=world.routes, trust_env=False) as client:
        for url in ("https://example.com/", "http://outline.notes.svc.cluster.local:8080/",
                    "https://openrouter.ai.example/", "http://127.0.0.1:9/"):
            with pytest.raises(httpx.ConnectError):
                client.get(url)
    assert world.calls == []


# -- the whole path -------------------------------------------------------------------

@pytest.mark.parametrize("surface", ["embedding", "catalog", "point", "search", "retrieve"])
def test_title_link_metadata_is_stripped_on_every_surface(world, stores, monkeypatch, surface):
    open_gates(monkeypatch, "paperless")
    title = "Guide https://files.example/manual"
    raw_title = title + "?hint=title-query-canary#title-fragment-canary"
    body = "Synthetic compass calibration."
    doc_id = world.paperless(26091, raw_title, body)
    deps = production(transport=world.routes)
    assert run_sync(deps) == 0
    # The adapter also prepends the raw title to its body; that copy must be cleaned too.
    passage = f"{title}\n\n{title}\n\n{body}"

    if surface == "embedding":
        assert world.embedded() == [f"{title}\n\n{passage}"]
    elif surface == "catalog":
        vector = deps.provider().embed([body])[0]
        with stores.store() as store:
            (row,) = store.search(["paperless"], body, vector, 3)
        assert row["title"] == title and row["text"] == passage
        original = deps.sources(["paperless"])["paperless"].get(doc_id)
        assert original["title"] == raw_title and row["fingerprint"] == storage.fingerprint(original)
    elif surface == "point":
        generation, = stores.generations("paperless")
        key = store_module.passage_key(store_module.EMBEDDING_MODEL, "paperless", doc_id, title, passage)
        point = str(store_module.point_id(key, generation))
        stored = stores.qdrant("POST", "/points", {"ids": [point], "with_vector": ["bm25"], "with_payload": ["text"]})
        assert [p["id"] for p in stored] == [point]
        actual, expected = stored[0]["vector"]["bm25"], store_module.sparse.encode(f"{title}\n\n{passage}")
        assert actual["indices"] == expected["indices"]
        assert actual["values"] == pytest.approx(expected["values"])
    else:
        with serving(deps) as client:
            (hit,) = hits(ask(client, surface, "compass calibration"))
        assert hit["title"] == title and hit["text"] == passage
        if surface == "retrieve":
            assert world.reranked() == [passage]


def test_edit_to_stripped_title_metadata_still_fails_freshness(world, stores, monkeypatch):
    open_gates(monkeypatch, "paperless")
    raw_title = "Guide https://files.example/manual?hint=first-canary"
    doc_id = world.paperless(26091, raw_title, "Synthetic compass calibration.")
    deps = production(transport=world.routes)
    assert run_sync(deps) == 0
    with serving(deps) as client:
        assert [h["id"] for h in hits(ask(client, "search", "compass calibration"))] == [doc_id]
        world.forget()
        world.records["paperless"][doc_id]["title"] = raw_title.replace("first", "second")
        for route in ("search", "retrieve"):
            assert hits(ask(client, route, "compass calibration")) == []
        assert not world.reranked()


@pytest.mark.parametrize("title", [
    "![](https://files.example/manual?hint=removed-title-canary)", "data:text/plain,empty%20title%20canary",
])
def test_a_title_cleaned_to_empty_never_falls_back_to_raw_text(world, stores, monkeypatch, title):
    open_gates(monkeypatch, "paperless")
    body = "Synthetic compass calibration."
    world.paperless(26091, title, body)
    deps = production(transport=world.routes)
    assert run_sync(deps) == 0
    assert world.embedded() == [body]
    with serving(deps) as client:
        for route in ("search", "retrieve"):
            (hit,) = hits(ask(client, route, "compass calibration"))
            assert hit["title"] == "" and hit["text"] == body


def test_sync_then_search_and_retrieve_over_http(lab, caplog):
    world, deps, ids = lab
    caplog.set_level(logging.INFO)
    assert run_sync(deps) == 0

    slugs = {"/api/v1/embeddings": "azure", "/api/v1/rerank": "cohere"}
    posts = [c for c in world.seen("openrouter") if c["method"] == "POST"]
    assert posts and all(c["json"]["provider"] == {"only": [slugs[c["path"]]], **STRICT}
                         and c["auth"] == f"Bearer {PROVIDER_KEY}" for c in posts)
    assert all(c["auth"] == "" for c in world.seen("openrouter", prov.ZDR_PATH))
    assert {name: {c["auth"] for c in world.seen(name)} for name in config.SOURCES} == {
        "outline": {"Bearer synthetic-outline-key"}, "paperless": {"Token synthetic-paperless-key"},
        "karakeep": {"Bearer synthetic-karakeep-key"}, "vikunja": {"Bearer synthetic-vikunja-key"}}
    assert all(len(c["json"]["input"]) <= 16 for c in world.seen("openrouter", "/api/v1/embeddings"))
    assert world.embedded() and not any(SECRET in t or "withdrawn" in t.casefold() for t in world.embedded())

    with serving(deps) as client:
        rows = status(client)
        assert list(rows) == list(config.SOURCES)
        assert {s: r["documents"] for s, r in rows.items()} == {"outline": 3, "paperless": 2, "karakeep": 1,
                                                                "vikunja": 1}
        assert all(r["passages"] >= r["documents"] and r["synced_at"].endswith("Z") for r in rows.values())

        found = hits(ask(client, "search", "harbour ferry timetable winter"))
        ferry = [h for h in found if h["id"] == ids["ferry"]]
        assert ferry and ferry[0]["url"] == "/doc/Doc0000001" and ferry[0]["title"] == "Harbour ferry notes"

        world.forget()
        ranked = hits(ask(client, "retrieve", "harbour ferry timetable winter", limit=3))
        assert ranked[0]["id"] == ids["ferry"] and "timetable" in ranked[0]["text"]
        assert world.reranked() and set(world.reranked()) <= live_passages(deps)

        tasks = hits(ask(client, "search", "renew ferry pass", sources=["vikunja"]))
        assert [(h["source"], h["id"], h["url"]) for h in tasks] == [("vikunja", ids["task"], "/tasks/7")]
        assert "<" not in tasks[0]["text"] and "alert" not in tasks[0]["text"]

        lease = hits(ask(client, "search", "Mietvertrag 家賃"))
        assert any(h["id"] == ids["lease"] and h["url"] == "/documents/2/details" for h in lease)

    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert logged and not any(word in logged for word in ("harbour", "ferry", "Mietvertrag", "Zq8vN3", ids["ferry"]))


def test_edits_and_revocations_apply_before_the_next_sync(lab):
    world, deps, ids = lab
    assert run_sync(deps) == 0
    garden = world.records["outline"][ids["garden"]]
    garden.update(text=garden["text"].replace(STALE, FRESH), updatedAt="2026-12-02T08:00:00.000Z")
    world.records["outline"][ids["boiler"]]["archivedAt"] = "2026-12-02T08:00:00.000Z"
    del world.records["paperless"][ids["invoice"]]
    world.missing[("karakeep", ids["bread"])] = 403  # treated as gone; it proves nothing about the key's reach
    world.records["vikunja"][ids["task"]]["title"] = "Renew the ferry pass online"
    gone = {ids[k] for k in ("garden", "boiler", "invoice", "bread", "task")}

    with serving(deps) as client:
        world.forget()
        for query in (f"greenhouse lettuce rows {STALE}", "boiler pressure valve", "invoice ferry season pass",
                      "sourdough starter feeding", "renew ferry season pass"):
            for route in ("search", "retrieve"):
                assert not gone & {h["id"] for h in hits(ask(client, route, query, limit=10))}
        assert not any(STALE in t or "boiler" in t.casefold() for t in world.reranked())
        assert set(world.reranked()) <= live_passages(deps)
        assert status(client)["outline"]["documents"] == 3  # the index changes only when sync runs

    assert run_sync(deps) == 0
    with serving(deps) as client:
        assert {s: r["documents"] for s, r in status(client).items()} == {"outline": 2, "paperless": 1,
                                                                          "karakeep": 0, "vikunja": 1}
        fresh = hits(ask(client, "search", f"greenhouse lettuce {FRESH}"))
        assert any(h["id"] == ids["garden"] and FRESH in h["text"] for h in fresh)
        task = hits(ask(client, "search", "renew ferry pass online", sources=["vikunja"]))
        assert [h["title"] for h in task] == ["Renew the ferry pass online"]


def test_a_task_in_a_project_archived_after_sync_reaches_neither_rerank_nor_answer(lab):
    """Vikunja still serves the unchanged task by id; only the live project read shows the archive."""
    world, deps, ids = lab
    assert run_sync(deps) == 0
    task = dict(world.records["vikunja"][ids["task"]])
    project = task["project_id"]
    assert project != task["id"] and world.projects[project]["is_archived"] is False
    world.projects[project]["is_archived"] = True

    with serving(deps) as client:
        world.forget()
        for route in ("search", "retrieve"):
            assert hits(ask(client, route, "renew ferry season pass", sources=["vikunja"], limit=10)) == []
        assert world.seen("openrouter", "/api/v1/rerank") == []
        assert world.seen("vikunja", f"/api/v1/projects/{project}")
        assert world.seen("vikunja", f"/api/v1/projects/{task['id']}") == []
        assert world.records["vikunja"][ids["task"]] == task
        assert status(client)["vikunja"]["documents"] == 1  # the index changes only when sync runs

    assert run_sync(deps) == 0  # the task list leaves out archived projects
    with serving(deps) as client:
        assert status(client)["vikunja"]["documents"] == 0


# -- failures -------------------------------------------------------------------------

def malformed_paperless_detail(world, monkeypatch, doc_id):
    answer = world.answer

    def malformed(call):
        # Let the client read the full body before rejecting it. Returning
        # HTTP 503 here can race the loopback server's body write and print
        # a BrokenPipe traceback from the fixture, not the entrypoint.
        if call["service"] == "paperless" and call["path"] == f"/api/documents/{doc_id}/":
            return 200, {"error": "synthetic outage"}, {}
        return answer(call)

    monkeypatch.setattr(world, "answer", malformed)


@pytest.mark.parametrize("fail", [False, True])
def test_sync_entrypoint_logs_events_not_source_paths_or_cursors(world, stores, monkeypatch, capsys, fail):
    open_gates(monkeypatch, "paperless,karakeep")
    doc_id = world.paperless(26097, "Synthetic chart", "Compass calibration.")
    monkeypatch.setattr(sources.Karakeep, "page", 1)
    for i in range(2):
        world.karakeep(f"bookmark-log-canary-{i}", "Notebook", "Synthetic notes.", "More notes.")
    if fail:
        malformed_paperless_detail(world, monkeypatch, doc_id)
    deps = production(transport=world.routes)

    with fresh_entrypoint_logging(monkeypatch):
        assert run_sync(deps) == int(fail)

    assert world.seen("paperless", f"/api/documents/{doc_id}/")
    assert [r["query"].get("cursor") for r in world.seen("karakeep", "/api/v1/bookmarks")] == [None, "c1"]
    stderr = capsys.readouterr().err
    markers = (f"/api/documents/{doc_id}/", "cursor=c1", "bookmark-log-canary", "HTTP Request", "synthetic outage")
    assert not [s for s in markers if s in stderr]
    events = [json.loads(line) for line in stderr.splitlines()]
    assert [e["event"] for e in events] == ["sync_source", "sync_source", "sync"]
    assert events[-1]["outcome"] == ("failed" if fail else "ok")


@pytest.mark.parametrize("fail", [False, True])
def test_api_entrypoint_logs_events_not_source_paths_or_raw_diagnostics(world, stores, monkeypatch, capsys, fail):
    open_gates(monkeypatch, "paperless")
    doc_id = world.paperless(26097, "Synthetic chart", "Compass calibration.")
    deps = production(transport=world.routes)
    # Seed a snapshot before observing API startup and requests as a fresh process would.
    with fresh_entrypoint_logging(monkeypatch):
        assert run_sync(deps) == 0
    capsys.readouterr()
    world.forget()
    if fail:
        malformed_paperless_detail(world, monkeypatch, doc_id)

    def serve(app):
        with running(app) as url, httpx.Client(base_url=url, headers={"Authorization": f"Bearer {TOKEN}"},
                                               trust_env=False, timeout=60) as client:
            response = ask(client, "search", "compass calibration")
            if fail:
                assert (response.status_code, response.json()) == (503, {"error": "unavailable"})
                logging.getLogger("uvicorn.error").error("raw server log canary")
            else:
                assert [h["id"] for h in hits(response)] == [doc_id]

    with fresh_entrypoint_logging(monkeypatch):
        assert server_entrypoint.main(deps=deps, serve=serve) == 0

    assert world.seen("paperless", f"/api/documents/{doc_id}/")
    stderr = capsys.readouterr().err
    markers = (f"/api/documents/{doc_id}/", "HTTP Request", "synthetic outage", "raw server log canary")
    assert not [s for s in markers if s in stderr]
    events = [json.loads(line) for line in stderr.splitlines()]
    assert [e["event"] for e in events] == ["start", "api"]
    assert events[-1]["outcome"] == ("unavailable" if fail else "ok")


@pytest.mark.parametrize("failing", ["outline.get", "openrouter.embed", "openrouter.zdr"])
def test_a_failing_dependency_stops_the_request(lab, failing):
    world, deps, _ = lab
    assert run_sync(deps) == 0
    with serving(deps) as client:
        world.failing = {failing}
        world.forget()
        for route in ("search", "retrieve"):
            response = ask(client, route, "harbour ferry timetable")
            assert (response.status_code, response.json()) == (503, {"error": "unavailable"})
        assert world.seen("openrouter", "/api/v1/rerank") == []
        world.failing.clear()
        assert hits(ask(client, "retrieve", "harbour ferry timetable"))


def test_each_model_needs_its_own_zdr_endpoint(lab):
    world, deps, _ = lab
    assert run_sync(deps) == 0
    with serving(deps) as client:
        world.zdr = zdr_listing(rerank=False)
        world.forget()
        assert ask(client, "retrieve", "harbour ferry timetable").status_code == 503
        assert world.seen("openrouter", "/api/v1/rerank") == []
        assert hits(ask(client, "search", "harbour ferry timetable"))
        world.zdr = zdr_listing(embed=False)
        assert ask(client, "search", "harbour ferry timetable").status_code == 503


def test_the_providers_own_switch_holds_while_the_api_runs(lab, monkeypatch):
    world, deps, _ = lab
    assert run_sync(deps) == 0
    with serving(deps) as client:
        monkeypatch.setenv("KNOWLEDGE_ZDR_VERIFIED", "false")
        world.forget()
        for route in ("search", "retrieve"):
            assert ask(client, route, "harbour ferry timetable").status_code == 503
        assert world.seen("openrouter") == []


def test_a_failed_sync_keeps_the_last_snapshot(lab):
    world, deps, ids = lab
    assert run_sync(deps) == 0
    with serving(deps) as client:
        before = status(client)

    world.paperless(3, "Water bill", "Water bill for November.")
    world.failing = {"outline.list"}
    assert run_sync(deps) == 1
    with serving(deps) as client:
        after = status(client)
        assert after["outline"] == before["outline"] and after["paperless"]["documents"] == 3

    world.paperless(4, "Power bill", "Power bill for November.")
    for failing in ("openrouter.embed", "openrouter.zdr"):
        world.failing = {failing}
        assert run_sync(deps) == 1
    world.failing.clear()
    with serving(deps) as client:
        assert status(client)["paperless"] == after["paperless"]
        assert any(h["id"] == ids["ferry"] for h in hits(ask(client, "search", "harbour ferry timetable")))


# -- gates and offline work -----------------------------------------------------------

@pytest.mark.parametrize("names, attested", [("outline", None), ("outline", "false"), ("outline", "TRUE"),
                                              ("outline", "true "), ("", "true")])
def test_closed_gates_read_and_send_nothing(world, stores, monkeypatch, names, attested):
    open_gates(monkeypatch, names)
    if attested is None:
        monkeypatch.delenv("KNOWLEDGE_ZDR_VERIFIED")
    else:
        monkeypatch.setenv("KNOWLEDGE_ZDR_VERIFIED", attested)
    fill(world)
    deps = production(transport=world.routes)
    assert run_sync(deps) == sync.EXIT_DISABLED
    with serving(deps) as client:
        for route in ("search", "retrieve"):
            response = ask(client, route, "harbour ferry timetable")
            assert (response.status_code, response.json()) == (503, {"error": "disabled"})
    assert world.calls == []


def test_the_dry_run_needs_neither_provider_nor_store(world, monkeypatch, capsys):
    open_gates(monkeypatch)
    for name in ("KNOWLEDGE_ZDR_VERIFIED", "OPENROUTER_API_KEY", "PGHOST", "PGPASSWORD", "QDRANT_URL",
                 "QDRANT_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    ids = fill(world)
    world.missing[("outline", ids["revoked"])] = 404
    assert run_sync(production(transport=world.routes), "--dry-run") == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [(r["source"], r["outcome"], r["documents"]) for r in lines] == [
        ("outline", "ok", 4), ("paperless", "ok", 2), ("karakeep", "ok", 1), ("vikunja", "ok", 1)]
    assert (lines[0]["excluded_secret"], lines[0]["excluded_empty"]) == (1, 1)
    assert world.seen("openrouter") == []
    assert {(c["service"], c["path"]) for c in world.calls} == {
        ("outline", "/api/documents.list"), ("paperless", "/api/documents/"), ("karakeep", "/api/v1/bookmarks"),
        ("vikunja", "/api/v1/tasks")}


# -- sizes across the modules ---------------------------------------------------------

def test_the_limits_of_neighbouring_modules_agree():
    assert passages.MAX_PASSAGE_CHARS == store_module.MAX_CHUNK == 1600
    assert passages.MAX_TITLE_CHARS == 256 and passages.MAX_UPDATED_AT_CHARS == 40
    assert retrieval.DIMENSION == storage.DIMENSION == prov.EMBED_DIM == sync.DIMENSION
    assert storage.EMBEDDING_MODEL == prov.EMBED_MODEL
    assert sync.BATCH == store_module.EMBED_BATCH == 16
    assert api.MAX_QUERY_CHARS == store_module.MAX_QUERY == 512
    assert retrieval.MAX_CANDIDATES == 60 and api.MAX_LIMIT == 10
    assert set(config.SOURCES) == set(sources.ADAPTERS)
    # The longest embedding input (store.embed_input): a full title, a blank
    # line, a full passage, all four-byte characters; the provider takes it.
    longest = store_module.embed_input("\U0001d518" * passages.MAX_TITLE_CHARS,
                                       "\U0001d518" * passages.MAX_PASSAGE_CHARS)
    assert len(longest) <= prov._MAX_CHARS and len(longest.encode()) <= prov._MAX_BYTES


def test_the_largest_records_fit_every_bound_on_the_way(lab):
    world, deps, _ = lab
    paragraphs = [f"zebrafish {i} " + "\U0001d518" * 700 for i in range(12)]
    world.outline(9, "\U0001d518" * 300, "\n\n".join(paragraphs) + "\n\n# 漢字\n\n" + "漢" * 5000)
    assert run_sync(deps) == 0
    inputs = world.embedded()
    assert max(len(t) for t in inputs) <= prov._MAX_CHARS
    assert max(len(t.encode()) for t in inputs) <= prov._MAX_BYTES
    with serving(deps) as client:
        response = ask(client, "search", "zebrafish", limit=10)
        found = hits(response)
        assert any(h["title"] == "\U0001d518" * 256 for h in found)
        assert len(response.content) <= api.MAX_RESPONSE
