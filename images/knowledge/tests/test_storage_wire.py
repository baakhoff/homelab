"""Wire tests: the exact Qdrant requests the store sends and how it fails on bad answers."""

import os
import sys

import pytest

from knowledge.storage import StoreError
from knowledge.storage.vectors import CONFIG

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "storage"))
from storage_backends import (  # noqa: E402
    API_KEY,
    OUTLINE,
    SYNTHETIC_ENV,
    Embedder,
    FakeBackend,
    RealBackend,
    doc,
    embed_text,
    replace,
    search,
    status,
)


@pytest.fixture
def fake(monkeypatch):
    backend = FakeBackend(monkeypatch)
    with backend.store() as store:
        store.setup()
    yield backend
    backend.close()


def requests(fake, method=None, suffix=None):
    return [r for r in fake.qdrant_server.requests
            if (method is None or r["method"] == method) and (suffix is None or r["path"].endswith(suffix))]


def test_setup_creates_an_on_disk_hybrid_collection_with_filter_indexes(fake):
    [create] = requests(fake, "PUT", "/collections/knowledge")
    assert create["body"] == CONFIG == {
        "vectors": {"dense": {"size": 3072, "distance": "Cosine", "on_disk": True}},
        "sparse_vectors": {"bm25": {"modifier": "idf", "index": {"on_disk": True}}},
        "on_disk_payload": True, "hnsw_config": {"on_disk": True}}
    indexes = requests(fake, "PUT", "/index")
    assert [(r["body"], r["query"]) for r in indexes] == [
        ({"field_name": "source", "field_schema": "keyword"}, "wait=true"),
        ({"field_name": "gens", "field_schema": "integer"}, "wait=true")]
    with fake.store() as store:
        store.setup()
    assert len(requests(fake, "PUT", "/collections/knowledge")) == 1
    assert {r["api_key"] for r in fake.qdrant_server.requests} == {API_KEY}


def test_every_write_waits_for_the_vector_store(fake):
    replace(fake, "outline", OUTLINE)
    replace(fake, "outline", [OUTLINE[0]])
    writes = [r for r in fake.qdrant_server.requests
              if (r["method"], r["path"].rsplit("/knowledge", 1)[-1]) in
              {("PUT", "/points"), ("POST", "/points/payload"), ("POST", "/points/delete")}]
    assert {r["path"].rsplit("/", 1)[-1] for r in writes} == {"points", "payload", "delete"}
    assert all(r["query"] == "wait=true" for r in writes)


def test_search_filters_both_retrievers_and_the_fusion_by_source_and_generation(fake):
    replace(fake, "outline", OUTLINE)
    replace(fake, "paperless", [doc("paperless", "p", ["Bleed the radiators."])])
    search(fake, ["outline"], "bleed radiators", limit=7)
    body = requests(fake, "POST", "/points/query")[-1]["body"]
    scope = {"must": [{"key": "source", "match": {"any": ["outline"]}}],
             "should": [{"must": [{"key": "source", "match": {"value": "outline"}},
                                  {"key": "gens", "match": {"value": 1}}]}]}
    assert body["filter"] == scope and body["limit"] == 7 and body["query"] == {"rrf": {"k": 60}}
    assert [(p["using"], p["filter"], p["limit"] >= 7) for p in body["prefetch"]] == [
        ("dense", scope, True), ("bm25", scope, True)]
    assert body["with_payload"] == ["source", "doc", "text"]
    assert "paperless" not in str(body)


def test_query_without_sparse_terms_uses_the_dense_retriever_alone(fake):
    replace(fake, "outline", OUTLINE)
    with fake.store() as store:
        hits = store.search(["outline"], "?!", embed_text("bleed radiators"), 3)
    body = requests(fake, "POST", "/points/query")[-1]["body"]
    assert "prefetch" not in body and body["using"] == "dense" and hits[0]["id"] == "boiler"


@pytest.mark.parametrize("breakage", ["status", "key", "redirect", "oversize", "down"])
def test_vector_store_failures_are_generic_and_content_free(fake, monkeypatch, breakage):
    replace(fake, "outline", OUTLINE)
    server = fake.qdrant_server
    if breakage == "status":
        server.fail[("POST", "/points/query")] = 500
    elif breakage == "key":
        monkeypatch.setenv("QDRANT_API_KEY", "other-synthetic-key")
    elif breakage == "redirect":
        server.redirect = True
    elif breakage == "oversize":
        server.oversize = True
    else:
        monkeypatch.setenv("QDRANT_URL", "http://127.0.0.1:9")
    before = len(server.requests)
    with pytest.raises(StoreError) as caught:
        search(fake, ["outline"], "bleed radiators")
    error = caught.value
    assert str(error) in {"vector store error", "collection was built with other vector settings"}
    assert error.__cause__ is None and (error.__context__ is None or error.__suppress_context__)
    assert "synthetic" not in str(error) and API_KEY not in repr(error)
    assert len(server.requests) - before == (2 if breakage == "status" else 0 if breakage == "down" else 1)


def test_unacknowledged_vector_writes_fail_closed(fake):
    replace(fake, "outline", OUTLINE)
    fake.qdrant_server.drop_upserts = True
    with pytest.raises(StoreError, match="incomplete"):
        replace(fake, "outline", [*OUTLINE, doc("outline", "new", ["Fresh page."])])
    assert status(fake, ["outline"])[0]["documents"] == 2


def test_vector_write_failure_keeps_snapshot_and_replay_succeeds(fake):
    replace(fake, "outline", OUTLINE)
    fake.qdrant_server.fail[("PUT", "/points")] = 500
    with pytest.raises(StoreError):
        replace(fake, "outline", [doc("outline", "new", ["Fresh page."])])
    assert status(fake, ["outline"])[0]["documents"] == 2
    fake.qdrant_server.fail.clear()
    replace(fake, "outline", [doc("outline", "new", ["Fresh page."])])
    assert [h["id"] for h in search(fake, ["outline"], "fresh page bleed radiators")] == ["new"]


def test_failed_stale_cleanup_is_reported_and_finished_by_the_next_run(fake):
    replace(fake, "outline", OUTLINE)
    fake.qdrant_server.fail[("POST", "/points/delete")] = 500
    with pytest.raises(StoreError):
        replace(fake, "outline", [OUTLINE[1]])
    assert status(fake, ["outline"])[0]["documents"] == 1
    assert [h["id"] for h in search(fake, ["outline"], "bleed radiators router")] == ["router"]
    assert fake.count("outline") == 3
    fake.qdrant_server.fail.clear()
    assert replace(fake, "outline", [OUTLINE[1]]).calls == []
    assert fake.count("outline") == 1


def test_replace_sends_bounded_batches(fake):
    embed = Embedder()
    replace(fake, "outline", [doc("outline", f"d{i:03d}", [f"page {i} part a", f"page {i} part b"])
                              for i in range(150)], embed)
    assert max(len(call) for call in embed.calls) == 16 and len(embed.texts) == 300
    assert max(len(r["body"]["points"]) for r in requests(fake, "PUT", "/points")) <= 16
    assert max(len(r["body"]["ids"]) for r in requests(fake, "POST", "/collections/knowledge/points")) <= 128


def test_one_large_document_still_gets_bounded_requests(fake):
    big = doc("outline", "manual", [f"section {i} of the long manual" for i in range(300)])
    replace(fake, "outline", [big])
    replace(fake, "outline", [big])
    assert max(len(r["body"]["ids"]) for r in requests(fake, "POST", "/collections/knowledge/points")) <= 128
    assert max(len(r["body"]["points"]) for r in requests(fake, "POST", "/points/payload")) <= 128
    assert status(fake, ["outline"])[0]["passages"] == 300 and fake.count("outline") == 300


@pytest.mark.parametrize("pghost,qdrant", [
    ("postgres.knowledge.svc.cluster.local", "http://127.0.0.1:6333"),
    ("127.0.0.1", "http://qdrant.knowledge.svc.cluster.local:6333"),
])
def test_real_store_harness_refuses_anything_but_loopback(monkeypatch, pghost, qdrant):
    for key, value in {**SYNTHETIC_ENV, "PGHOST": pghost, "QDRANT_URL": qdrant}.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(RuntimeError, match="loopback"):
        RealBackend()
