"""Wire tests: the exact Qdrant requests the store sends and how it fails on bad answers."""

import math
import os
import struct
import sys
import uuid

import pytest

from knowledge.storage import EMBEDDING_MODEL, StoreCleanupError, StoreError
from knowledge.storage.store import passage_key, point_id
from knowledge.storage.vectors import CONFIG

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "storage"))
from storage_backends import (
    API_KEY,
    OUTLINE,
    Embedder,
    FakeBackend,
    doc,
    embed_text,
    replace,
    search,
    status,
)
from storage_fakes import PASS


def _f32(x):
    return struct.unpack("<f", struct.pack("<f", x))[0]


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
        ({"field_name": "gen", "field_schema": "integer"}, "wait=true")]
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
    assert {r["path"].rsplit("/", 1)[-1] for r in writes} == {"points", "delete"}
    assert all(r["query"] == "wait=true" for r in writes)


def _source(source):
    return {"key": "source", "match": {"value": source}}


def test_each_attempt_writes_only_points_of_its_own_generation_and_cleans_up_fenced(fake):
    replace(fake, "outline", OUTLINE)
    fake.qdrant_server.requests.clear()
    fresh = doc("outline", "fresh", ["Fresh page."])
    replace(fake, "outline", [OUTLINE[1], fresh])
    keys = {passage_key(EMBEDDING_MODEL, "outline", d["id"], d["title"], d["chunks"][0]): d
            for d in (OUTLINE[1], fresh)}
    upserted = [p for r in requests(fake, "PUT", "/points") for p in r["body"]["points"]]
    assert {p["id"] for p in upserted} == {str(point_id(k, 2)) for k in keys}
    assert all(p["payload"] == {"source": "outline", "gen": 2, "doc": keys_doc["id"], "text": keys_doc["chunks"][0]}
               for p in upserted for k, keys_doc in keys.items() if p["id"] == str(point_id(k, 2)))
    [fetch] = requests(fake, "POST", "/collections/knowledge/points")
    assert fetch["body"] == {"ids": [str(point_id(k, 1)) for k in keys], "with_payload": ["source", "doc", "text"],
                             "with_vector": ["dense"]}
    deletes = [(r["body"], r["query"]) for r in requests(fake, "POST", "/points/delete")]
    assert deletes == [
        ({"filter": {"must": [_source("outline"), {"key": "gen", "match": {"value": 2}}]}}, "wait=true"),
        ({"filter": {"must": [_source("outline"), {"key": "gen", "range": {"lt": 2}}]}}, "wait=true")]


def test_reuse_looks_in_the_active_and_the_previous_failed_generation(fake):
    replace(fake, "outline", OUTLINE)
    with pytest.raises(RuntimeError):
        replace(fake, "outline", [doc("outline", "fresh", ["Fresh page."])], Embedder(fail_on_call=1))
    fake.qdrant_server.requests.clear()
    replace(fake, "outline", [doc("outline", "fresh", ["Fresh page."])])
    key = passage_key(EMBEDDING_MODEL, "outline", "fresh", "Title fresh", "Fresh page.")
    [fetch] = requests(fake, "POST", "/collections/knowledge/points")
    assert fetch["body"]["ids"] == [str(point_id(key, 1)), str(point_id(key, 2))]


def test_vectors_are_sent_as_binary32_unit_vectors(fake):
    replace(fake, "outline", OUTLINE, lambda texts: [[1e40] + [1e-50] * 3071 for _ in texts])
    search(fake, ["outline"], "bleed radiators")
    stored = [p["vector"]["dense"] for r in requests(fake, "PUT", "/points") for p in r["body"]["points"]]
    query = requests(fake, "POST", "/points/query")[-1]["body"]["prefetch"][0]["query"]
    for vector in [*stored, query]:
        assert all(_f32(x) == x for x in vector) and math.isclose(math.fsum(x * x for x in vector), 1, rel_tol=1e-5)
    assert stored[0][:2] == [1.0, 0.0]


def test_search_filters_both_retrievers_and_the_fusion_by_source_and_generation(fake):
    replace(fake, "outline", OUTLINE)
    replace(fake, "paperless", [doc("paperless", "p", ["Bleed the radiators."])])
    search(fake, ["outline"], "bleed radiators", limit=7)
    body = requests(fake, "POST", "/points/query")[-1]["body"]
    scope = {"must": [{"key": "source", "match": {"any": ["outline"]}}],
             "should": [{"must": [{"key": "source", "match": {"value": "outline"}},
                                  {"key": "gen", "match": {"value": 1}}]}]}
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


def _cleanup_only(body):
    return 500 if "range" in str(body) else None


def test_failed_stale_cleanup_is_reported_and_finished_by_the_next_run(fake):
    replace(fake, "outline", OUTLINE)
    fake.qdrant_server.fail[("POST", "/points/delete")] = _cleanup_only
    with pytest.raises(StoreError):
        replace(fake, "outline", [OUTLINE[1]])
    assert status(fake, ["outline"])[0]["documents"] == 1
    assert [h["id"] for h in search(fake, ["outline"], "bleed radiators router")] == ["router"]
    assert fake.generations("outline") == {1: 3, 2: 1}
    fake.qdrant_server.fail.clear()
    assert replace(fake, "outline", [OUTLINE[1]]).calls == []
    assert fake.generations("outline") == {3: 1}


def test_replace_sends_bounded_batches(fake):
    embed = Embedder()
    replace(fake, "outline", [doc("outline", f"d{i:03d}", [f"page {i} part a", f"page {i} part b"])
                              for i in range(150)], embed)
    assert max(len(call) for call in embed.calls) == 16 and len(embed.texts) == 300
    assert max(len(r["body"]["points"]) for r in requests(fake, "PUT", "/points")) <= 16
    assert requests(fake, "POST", "/collections/knowledge/points") == []  # first sync: no generation to reuse


def test_one_large_document_still_gets_bounded_requests(fake):
    big = doc("outline", "manual", [f"section {i} of the long manual" for i in range(300)])
    replace(fake, "outline", [big])
    fake.qdrant_server.requests.clear()
    assert replace(fake, "outline", [big]).calls == []
    assert max(len(r["body"]["ids"]) for r in requests(fake, "POST", "/collections/knowledge/points")) <= 64
    assert max(len(r["body"]["points"]) for r in requests(fake, "PUT", "/points")) <= 16
    assert status(fake, ["outline"])[0]["passages"] == 300 and fake.generations("outline") == {2: 300}


# --- malformed answers: every result shape is checked, failures are one fixed StoreError ----------

POINT = "00000000-0000-0000-0000-000000000001"


@pytest.mark.parametrize("result", [
    {}, {"points": {}}, {"points": None}, [], None, True, {"points": [None]}, {"points": [{}]},
    {"points": [{"id": "not-a-uuid", "score": 1.0, "payload": {}}]},
    {"points": [{"id": 7, "score": 1.0, "payload": {}}]},
    {"points": [{"id": POINT, "score": "1", "payload": {}}]},
    {"points": [{"id": POINT, "score": True, "payload": {}}]},
    {"points": [{"id": POINT, "score": 10 ** 400, "payload": {}}]},
    {"points": [{"id": POINT, "score": 1.0, "payload": []}]},
    {"points": [{"id": POINT, "score": 1.0}]},
])
def test_malformed_search_results_fail_closed(fake, result):
    replace(fake, "outline", OUTLINE)
    fake.qdrant_server.result[("POST", "/points/query")] = result
    with pytest.raises(StoreError, match=r"^vector store error$"):
        search(fake, ["outline"], "bleed radiators")


@pytest.mark.parametrize("result", [{}, {"count": None}, {"count": "3"}, {"count": True}, {"count": 3.0},
                                    {"count": -1}, [], None])
def test_malformed_counts_fail_closed_without_publishing(fake, result):
    replace(fake, "outline", OUTLINE)
    fake.qdrant_server.result[("POST", "/points/count")] = result
    with pytest.raises(StoreError, match=r"^vector store error$"):
        replace(fake, "outline", [OUTLINE[1]])
    assert status(fake, ["outline"])[0]["documents"] == 2


@pytest.mark.parametrize("route", [("PUT", "/points"), ("POST", "/points/delete")])
@pytest.mark.parametrize("result", [{"status": "acknowledged"}, {}, {"status": None}, True, None, []])
def test_writes_that_are_not_completed_fail_closed_without_publishing(fake, route, result):
    replace(fake, "outline", OUTLINE)
    fake.qdrant_server.result[route] = result
    with pytest.raises(StoreError, match=r"^vector store error$"):
        replace(fake, "outline", [doc("outline", "new", ["Fresh page."])])
    assert status(fake, ["outline"])[0]["documents"] == 2


def test_cleanup_that_is_only_acknowledged_is_reported(fake):
    replace(fake, "outline", OUTLINE)
    fake.qdrant_server.result[("POST", "/points/delete")] = (
        lambda body: {"status": "acknowledged"} if "range" in str(body) else PASS)
    with pytest.raises(StoreCleanupError, match=r"^snapshot published; vector cleanup failed$"):
        replace(fake, "outline", [OUTLINE[1]])
    assert status(fake, ["outline"])[0]["documents"] == 1


@pytest.mark.parametrize("result", [{}, None, {"ids": []}, [None], [{"id": "x", "payload": {}, "vector": {}}],
                                    [{"payload": {}, "vector": {}}], [{"id": POINT, "payload": [], "vector": {}}],
                                    [{"id": POINT, "payload": {}, "vector": []}]])
def test_malformed_retrieve_results_fail_closed(fake, result):
    replace(fake, "outline", OUTLINE)
    fake.qdrant_server.result[("POST", "/points")] = result
    with pytest.raises(StoreError, match=r"^vector store error$"):
        replace(fake, "outline", OUTLINE)
    assert status(fake, ["outline"])[0]["documents"] == 2


@pytest.mark.parametrize("route,result", [
    (("GET", "/exists"), {}), (("GET", "/exists"), {"exists": "yes"}), (("GET", "/exists"), None),
    (("PUT", "/index"), {"status": "acknowledged"}), (("PUT", "/index"), {}),
])
def test_malformed_setup_answers_fail_closed(fake, route, result):
    fake.qdrant_server.result[route] = result
    with fake.store() as store, pytest.raises(StoreError, match=r"^vector store error$"):
        store.setup()


def test_retrieved_vectors_that_cannot_be_reused_are_embedded_again(fake):
    replace(fake, "outline", OUTLINE)
    key = passage_key(EMBEDDING_MODEL, "outline", "router", "Title router", OUTLINE[1]["chunks"][0])
    stored = fake.points()[str(point_id(key, 1))]
    stored["vector"]["dense"] = [0.0] * 3072
    assert replace(fake, "outline", [OUTLINE[1]]).texts == ["Title router\n\nThe router firmware is updated monthly."]
    assert uuid.UUID(next(iter(fake.points()))) == point_id(key, 2)
