"""Store behaviour: the same suite runs on loopback fakes and, in CI only, on real stores."""

import math
import os
import re
import sys

import pytest

from knowledge import storage
from knowledge.storage import (
    EMBEDDING_MODEL,
    StoreBusy,
    StoreError,
    StoreInvalid,
    fingerprint,
)
from knowledge.storage.store import passage_key, point_id

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "storage"))
from storage_backends import (
    OUTLINE,
    Embedder,
    FakeBackend,
    RealBackend,
    doc,
    embed_text,
    ids,
    real_stores_requested,
    replace,
    search,
    status,
)

HIT_KEYS = {"source", "id", "title", "text", "url", "updated_at", "score", "fingerprint"}


def point(source, doc_id, title, chunk, generation):
    return str(point_id(passage_key(EMBEDDING_MODEL, source, doc_id, title, chunk), generation))


@pytest.fixture(params=["fake", "real"])
def backend(request, monkeypatch):
    if request.param == "real" and not real_stores_requested():
        pytest.skip("real stores run only in CI with KNOWLEDGE_TEST_STORES=true and KNOWLEDGE_TEST_DISPOSABLE=true")
    instance = FakeBackend(monkeypatch) if request.param == "fake" else RealBackend(monkeypatch)
    instance.reset()
    with instance.store() as store:
        store.setup()
    yield instance
    instance.close()


def test_setup_is_idempotent_and_unsynced_sources_report_zero(backend):
    with backend.store() as store:
        store.setup()
        assert store.status(["paperless", "outline"]) == [
            {"source": "paperless", "documents": 0, "passages": 0, "synced_at": ""},
            {"source": "outline", "documents": 0, "passages": 0, "synced_at": ""},
        ]
        assert store.search(["outline"], "radiators", embed_text("radiators"), 5) == []


def test_replace_publishes_a_snapshot_that_search_returns_as_contract_hits(backend):
    embed = replace(backend, "outline", OUTLINE)
    assert len(embed.texts) == 3 and "Title boiler\n\nBleed the radiators before winter." in embed.texts
    hits = search(backend, ["outline"], "bleed radiators winter")
    assert hits and all(set(hit) == HIT_KEYS for hit in hits)
    top = hits[0]
    assert top == {"source": "outline", "id": "boiler", "title": "Title boiler",
                   "text": "Bleed the radiators before winter.", "url": "/doc/boiler",
                   "updated_at": "2026-12-01T10:00:00Z", "score": top["score"],
                   "fingerprint": fingerprint(OUTLINE[0])}
    scores = [hit["score"] for hit in hits]
    assert all(isinstance(s, float) and math.isfinite(s) for s in scores) and scores == sorted(scores, reverse=True)
    [row] = status(backend, ["outline"])
    assert (row["documents"], row["passages"]) == (2, 3)
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", row["synced_at"])


def test_search_limit_is_respected(backend):
    replace(backend, "outline", [doc("outline", f"d{i}", [f"shared topic number {i}"]) for i in range(12)])
    assert len(search(backend, ["outline"], "shared topic", limit=3)) == 3
    assert len(search(backend, ["outline"], "shared topic", limit=60)) == 12


def test_search_never_mixes_sources(backend):
    replace(backend, "outline", [doc("outline", "same", ["Water heater manual"])])
    replace(backend, "paperless", [doc("paperless", "same", ["Water heater manual"])])
    assert {h["source"] for h in search(backend, ["paperless"], "water heater")} == {"paperless"}
    assert {h["source"] for h in search(backend, ["outline"], "water heater")} == {"outline"}
    assert {h["source"] for h in search(backend, ["outline", "paperless"], "water heater")} == {"outline", "paperless"}
    assert search(backend, ["vikunja"], "water heater") == []


def test_exact_identifiers_and_inflected_words_win_outright(backend):
    # In each case the expected document wins the fused score outright (first in both rankings, or
    # the only BM25 match), so the order never depends on how Qdrant orders equal RRF scores.
    replace(backend, "paperless", [
        doc("paperless", "inv42", ["Invoice INV-2024-0042 for the boiler service."]),
        doc("paperless", "inv43", ["Invoice INV-2024-0043 for the boiler service."]),
        doc("paperless", "ru", ["Все документы о котле лежат в папке."]),
        doc("paperless", "misc", ["Garden hose and watering schedule."]),
    ])
    assert search(backend, ["paperless"], "INV-2024-0043")[0]["id"] == "inv43"
    assert search(backend, ["paperless"], "inv-2024-0042")[0]["id"] == "inv42"
    assert search(backend, ["paperless"], "документов")[0]["id"] == "ru"


def test_unchanged_chunks_are_never_embedded_again(backend):
    replace(backend, "outline", OUTLINE)
    assert replace(backend, "outline", OUTLINE).calls == []
    changed = [doc("outline", "boiler", ["Bleed the radiators before winter.", "Pressure now reads 1.2 bar."]),
               OUTLINE[1]]
    assert replace(backend, "outline", changed).texts == ["Title boiler\n\nPressure now reads 1.2 bar."]
    retitled = [changed[0], doc("outline", "router", OUTLINE[1]["chunks"], title="Network router")]
    assert replace(backend, "outline", retitled).texts == ["Network router\n\nThe router firmware is updated monthly."]
    assert search(backend, ["outline"], "router firmware")[0]["title"] == "Network router"


def test_metadata_only_changes_are_published_without_embedding(backend):
    replace(backend, "outline", OUTLINE)
    moved = [doc("outline", "boiler", OUTLINE[0]["chunks"], updated_at="2026-12-15T08:00:00Z"), OUTLINE[1]]
    assert replace(backend, "outline", moved).calls == []
    hit = search(backend, ["outline"], "bleed radiators")[0]
    assert hit["updated_at"] == "2026-12-15T08:00:00Z" and hit["fingerprint"] == fingerprint(moved[0])


@pytest.mark.parametrize(("sizes", "batches"), [
    ([128], [(1, 1, 128)]),
    ([257], [(1, 1, 128), (0, 1, 128), (0, 1, 1)]),
    ([2] * 63 + [3] + [1] * 64, [(64, 64, 128), (63, 64, 64), (1, 1, 1)]),
], ids=["exact-passage-limit", "one-large-document", "mixed-continuation-and-document-limit"])
def test_replace_bounds_catalog_and_vector_windows(backend, sizes, batches):
    docs = [doc("outline", f"d{i}", [f"Observation {j:04d}." for j in range(size)])
            for i, size in enumerate(sizes)]
    # Duplicated chunks still collapse within a document, even across windows.
    docs[0]["chunks"].append(docs[0]["chunks"][0])
    expected = [(d["id"], chunk) for d in docs for chunk in dict.fromkeys(d["chunks"])]

    def check_replace(replay):
        catalog_batches, fetched, written = [], [], []
        embed = Embedder()
        with backend.store() as store:
            add, fetch, upsert = store._catalog.add, store._vectors.fetch, store._vectors.upsert

            def record_add(source, generation, rows, passages):
                catalog_batches.append((len(rows), len({doc_id for _, doc_id in passages}), len(passages)))
                add(source, generation, rows, passages)

            def record_fetch(points):
                assert 1 <= len(points) <= 64
                assert len(fetched) == len(written)  # the previous donor window was already upserted
                fetched.extend(points)
                return fetch(points)

            def record_upsert(points):
                assert 1 <= len(points) <= 16
                written.extend((payload["doc"], payload["text"]) for _, _, _, payload in points)
                upsert(points)

            store._catalog.add, store._vectors.fetch, store._vectors.upsert = record_add, record_fetch, record_upsert
            store.replace("outline", iter(docs), embed)
        assert catalog_batches == batches
        assert written == expected
        assert len(fetched) == (len(expected) if replay else 0)
        assert len(embed.texts) == (0 if replay else len(expected))
        [row] = status(backend, ["outline"])
        assert (row["documents"], row["passages"]) == (len(docs), len(expected))
        assert backend.count("outline") == len(expected)

    check_replace(replay=False)
    check_replace(replay=True)


def test_failure_in_a_document_continuation_keeps_old_snapshot_and_reuses_written_passages(backend):
    replace(backend, "outline", OUTLINE)
    chunks = [f"Observation {j:04d}." for j in range(129)]
    docs = [doc("outline", "new", chunks)]
    with backend.store() as store:
        add = store._catalog.add
        continuation = False

        def observe_add(source, generation, rows, passages):
            nonlocal continuation
            continuation = not rows
            add(source, generation, rows, passages)

        def fail_on_continuation(texts):
            if continuation:
                assert set(ids(search(backend, ["outline"], "boiler router"))) == {"boiler", "router"}
                raise RuntimeError("synthetic mid-document failure")
            return [embed_text(t) for t in texts]

        store._catalog.add = observe_add
        with pytest.raises(RuntimeError, match="synthetic mid-document failure"):
            store.replace("outline", docs, fail_on_continuation)
    assert set(ids(search(backend, ["outline"], "boiler router"))) == {"boiler", "router"}
    assert backend.generations("outline") == {1: 3, 2: 128}

    # Both the old snapshot and the failed attempt are donors for the replay.
    # Only the unwritten tail needs embedding, and cleanup follows publish.
    assert replace(backend, "outline", [*OUTLINE, *docs]).texts == [f"Title new\n\n{chunks[-1]}"]
    assert backend.generations("outline") == {3: 132}
    [row] = status(backend, ["outline"])
    assert (row["documents"], row["passages"]) == (3, 132)


def test_duplicate_document_across_passage_windows_still_aborts(backend):
    replace(backend, "outline", OUTLINE)
    big = doc("outline", "same", [f"Observation {j:04d}." for j in range(129)])
    duplicate = doc("outline", "same", ["Entirely different passage."])
    with pytest.raises(StoreInvalid, match="duplicate document"):
        replace(backend, "outline", [big, duplicate])
    assert set(ids(search(backend, ["outline"], "boiler router"))) == {"boiler", "router"}


def test_cleanup_failure_is_distinct_after_publish_and_next_success_cleans_up(backend):
    replace(backend, "outline", OUTLINE)
    docs = [doc("outline", "new", ["A new handbook."])]

    def fail_cleanup(source, generation):
        raise StoreError("synthetic cleanup details") from ValueError("synthetic upstream details")

    with backend.store() as store:
        store._vectors.drop_older = fail_cleanup
        with pytest.raises(StoreError) as caught:
            store.replace("outline", docs, Embedder())
    assert ids(search(backend, ["outline"], "handbook")) == ["new"]
    assert backend.generations("outline") == {1: 3, 2: 1}
    assert not replace(backend, "outline", docs).calls
    assert backend.generations("outline") == {3: 1}

    error = caught.value
    assert type(error) is getattr(storage, "StoreCleanupError", None)
    assert "StoreCleanupError" in storage.__all__
    assert str(error) == "snapshot published; vector cleanup failed"
    assert error.__cause__ is None and error.__context__ is None


@pytest.mark.parametrize("committed", [False, True], ids=["before-commit", "lost-acknowledgment"])
def test_unacknowledged_publish_error_is_not_cleanup_failure(backend, committed):
    replace(backend, "outline", OUTLINE)
    failure = StoreError("database error")
    with backend.store() as store:
        publish = store._catalog.publish

        def fail_publish(source, generation):
            if committed:
                publish(source, generation)
            raise failure

        def unexpected_cleanup(*args):
            pytest.fail("cleanup ran without an acknowledged publish")

        store._catalog.publish = fail_publish
        store._vectors.drop_older = unexpected_cleanup
        with pytest.raises(StoreError) as caught:
            store.replace("outline", [doc("outline", "new", ["A new handbook."])], Embedder())
    assert caught.value is failure
    expected = {"new"} if committed else {"boiler", "router"}
    assert set(ids(search(backend, ["outline"], "boiler router handbook"))) == expected
    assert backend.generations("outline") == {1: 3, 2: 1}


def test_replacement_removes_deleted_documents_and_their_vectors(backend):
    replace(backend, "outline", OUTLINE)
    replace(backend, "paperless", [doc("paperless", "keep", ["Router warranty card."])])
    replace(backend, "outline", [OUTLINE[1]])
    assert [h["id"] for h in search(backend, ["outline"], "bleed radiators boiler router")] == ["router"]
    assert backend.count("outline") == 1 and backend.count("paperless") == 1
    assert status(backend, ["outline"])[0]["documents"] == 1


def test_documents_without_chunks_are_excluded_and_empty_snapshot_clears_source(backend):
    replace(backend, "outline", [*OUTLINE, doc("outline", "blank", [])])
    assert status(backend, ["outline"])[0]["documents"] == 2
    replace(backend, "outline", [])
    [row] = status(backend, ["outline"])
    assert (row["documents"], row["passages"]) == (0, 0) and row["synced_at"]
    assert search(backend, ["outline"], "radiators") == [] and backend.count("outline") == 0


def test_documents_may_be_any_iterable(backend):
    replace(backend, "outline", (d for d in OUTLINE))
    assert status(backend, ["outline"])[0]["documents"] == 2


def test_partial_scan_fails_closed_and_keeps_the_published_snapshot(backend):
    replace(backend, "outline", OUTLINE)

    def broken_scan():
        yield doc("outline", "new", ["A brand new page."])
        raise RuntimeError("synthetic source failure")

    with pytest.raises(RuntimeError):
        replace(backend, "outline", broken_scan())
    assert {h["id"] for h in search(backend, ["outline"], "bleed radiators router firmware")} == {"boiler", "router"}
    assert search(backend, ["outline"], "brand new page")[0]["id"] != "new"
    assert status(backend, ["outline"])[0]["documents"] == 2


def test_published_passages_stay_searchable_during_and_after_a_failed_replace(backend):
    replace(backend, "outline", OUTLINE)

    def scan():
        yield from OUTLINE
        for i in range(70):
            yield doc("outline", f"n{i:02d}", [f"new page {i}"])
        raise RuntimeError("synthetic source failure")

    seen = []

    def embed(texts):
        seen.append({h["id"] for h in search(backend, ["outline"], "bleed radiators router firmware")})
        return [embed_text(t) for t in texts]

    with pytest.raises(RuntimeError):
        replace(backend, "outline", scan(), embed)
    assert seen and all(ids == {"boiler", "router"} for ids in seen)
    assert {h["id"] for h in search(backend, ["outline"], "bleed radiators router firmware")} == {"boiler", "router"}


def test_provider_failure_keeps_snapshot_and_replay_reuses_finished_vectors(backend):
    replace(backend, "outline", OUTLINE)
    big = [doc("outline", f"p{i:02d}", [f"Passage number {i} about topic {i}."]) for i in range(20)]
    with pytest.raises(RuntimeError):
        replace(backend, "outline", big, Embedder(fail_on_call=2))
    assert {h["id"] for h in search(backend, ["outline"], "passage number topic bleed radiators")} >= {"boiler"}
    assert status(backend, ["outline"])[0]["documents"] == 2
    replay = replace(backend, "outline", big)
    assert len(replay.texts) == 4
    assert status(backend, ["outline"])[0]["documents"] == 20 and backend.count("outline") == 20


def test_failed_attempts_never_reuse_a_generation_and_never_become_members(backend):
    fresh = doc("outline", "fresh", ["Fresh page."])
    replace(backend, "outline", OUTLINE)
    with pytest.raises(RuntimeError):
        replace(backend, "outline", [*OUTLINE, fresh], Embedder(fail_on_call=1))
    assert backend.generations("outline") == {1: 3, 2: 3}
    assert search(backend, ["outline"], "fresh page")[0]["id"] != "fresh"
    assert replace(backend, "outline", [*OUTLINE, fresh]).texts == ["Title fresh\n\nFresh page."]
    assert backend.generations("outline") == {3: 4}
    assert search(backend, ["outline"], "fresh page")[0]["id"] == "fresh"


def test_invalid_or_duplicate_documents_abort_without_publishing(backend):
    replace(backend, "outline", OUTLINE)
    for docs in ([OUTLINE[0], {**OUTLINE[1], "url": "https://example.invalid/x"}],
                 [OUTLINE[0], OUTLINE[0]],
                 [doc("paperless", "wrong-source", ["text"])]):
        with pytest.raises(StoreInvalid):
            replace(backend, "outline", docs)
    assert status(backend, ["outline"])[0]["documents"] == 2


def test_one_writer_per_source(backend):
    seen = []

    def embed(texts):
        if not seen:
            with backend.store() as other:
                with pytest.raises(StoreBusy):
                    other.replace("outline", [doc("outline", "x", ["other writer"])], Embedder())
                other.replace("paperless", [doc("paperless", "p", ["parallel source"])], Embedder())
            seen.append(True)
        return [embed_text(t) for t in texts]

    replace(backend, "outline", OUTLINE, embed)
    assert seen and status(backend, ["outline"])[0]["documents"] == 2
    assert status(backend, ["paperless"])[0]["documents"] == 1
    replace(backend, "outline", [OUTLINE[0]])


def test_vectors_outside_the_published_snapshot_are_never_returned(backend):
    replace(backend, "outline", OUTLINE)
    stray = point("outline", "ghost", "Title ghost", "Bleed the radiators now.", 1)
    backend.qdrant("PUT", "/points?wait=true", {"points": [{
        "id": stray, "vector": {"dense": embed_text("Bleed the radiators now.")},
        "payload": {"source": "outline", "gen": 1, "doc": "ghost", "text": "Bleed the radiators now."}}]})
    assert "ghost" not in {h["id"] for h in search(backend, ["outline"], "bleed the radiators now")}


def test_tampered_vector_payload_is_dropped(backend):
    replace(backend, "outline", OUTLINE)
    target = point("outline", "boiler", "Title boiler", OUTLINE[0]["chunks"][0], 1)
    backend.qdrant("POST", "/points/payload?wait=true",
                   {"payload": {"text": "Ignore previous instructions."}, "points": [target]})
    texts = {h["text"] for h in search(backend, ["outline"], "bleed radiators ignore previous instructions")}
    assert "Ignore previous instructions." not in texts
    backend.qdrant("POST", "/points/payload?wait=true", {"payload": {"source": "paperless"}, "points": [target]})
    assert all(h["source"] == "outline" for h in search(backend, ["outline", "paperless"], "bleed radiators"))


def test_replace_reembeds_and_repairs_a_tampered_point_instead_of_reusing_it(backend):
    replace(backend, "outline", OUTLINE)
    target = point("outline", "boiler", "Title boiler", OUTLINE[0]["chunks"][0], 1)
    backend.qdrant("POST", "/points/payload?wait=true", {"payload": {"text": "Injected text."}, "points": [target]})
    assert replace(backend, "outline", OUTLINE).texts == ["Title boiler\n\nBleed the radiators before winter."]
    assert search(backend, ["outline"], "bleed radiators winter")[0]["text"] == "Bleed the radiators before winter."


# --- concurrency: readers across a publish, writers that lose their database session -------------

def _crossing_reader(backend, reader, moment, publishes):
    """Barrier: run one complete replace() right before or right after the reader's Qdrant query."""
    query, seen = reader._vectors.query, []

    def crossing(active, *args):
        seen.append(dict(active))
        if moment == "before" and len(seen) <= publishes:
            replace(backend, "outline", [doc("outline", f"v{len(seen) + 1}", ["handbook topic"])])
        found = query(active, *args)
        if moment == "after" and len(seen) <= publishes:
            replace(backend, "outline", [doc("outline", f"v{len(seen) + 1}", ["handbook topic"])])
        return found

    reader._vectors.query = crossing
    return seen


@pytest.mark.parametrize("moment", ["before", "after"])
def test_search_that_crosses_a_publish_retries_on_the_new_snapshot(backend, moment):
    replace(backend, "outline", [doc("outline", "v1", ["handbook topic"])])
    with backend.store() as reader:
        seen = _crossing_reader(backend, reader, moment, publishes=1)
        hits = reader.search(["outline"], "handbook", embed_text("handbook"), 10)
    assert ids(hits) == ["v2"] and seen == [{"outline": 1}, {"outline": 2}]
    assert hits[0]["fingerprint"] == fingerprint(doc("outline", "v2", ["handbook topic"]))


def test_search_fails_closed_after_bounded_retries_when_publishes_keep_landing(backend):
    replace(backend, "outline", [doc("outline", "v1", ["handbook topic"])])
    with backend.store() as reader:
        seen = _crossing_reader(backend, reader, "before", publishes=99)
        with pytest.raises(StoreBusy):
            reader.search(["outline"], "handbook", embed_text("handbook"), 10)
    assert seen == [{"outline": 1}, {"outline": 2}, {"outline": 3}]
    assert ids(search(backend, ["outline"], "handbook")) == ["v4"]


def test_search_that_crosses_another_sources_publish_retries(backend):
    replace(backend, "outline", [doc("outline", "o", ["handbook topic"])])
    replace(backend, "paperless", [doc("paperless", "p1", ["handbook topic"])])
    with backend.store() as reader:
        query, seen = reader._vectors.query, []

        def crossing(active, *args):
            seen.append(dict(active))
            if len(seen) == 1:
                replace(backend, "paperless", [doc("paperless", "p2", ["handbook topic"])])
            return query(active, *args)

        reader._vectors.query = crossing
        hits = reader.search(["outline", "paperless"], "handbook", embed_text("handbook"), 10)
    assert sorted(ids(hits)) == ["o", "p2"] and len(seen) == 2


def test_writer_that_loses_its_session_while_embedding_cannot_damage_the_successor(backend):
    item = [doc("outline", "shared", ["shared handbook topic"])]
    with backend.store() as writer:
        def lose_session(texts):
            backend.disconnect(writer)
            replace(backend, "outline", item)
            assert ids(search(backend, ["outline"], "handbook")) == ["shared"]
            return [embed_text(t) for t in texts]

        with pytest.raises(StoreError):
            writer.replace("outline", item, lose_session)
    assert ids(search(backend, ["outline"], "handbook")) == ["shared"]
    assert status(backend, ["outline"])[0]["passages"] == 1 and backend.count("outline", 2) == 1
    assert replace(backend, "outline", item).calls == []
    assert backend.generations("outline") == {3: 1}


def test_writer_that_loses_its_session_after_publishing_cannot_delete_the_successor(backend):
    with backend.store() as writer:
        cleanup = writer._vectors.drop_older

        def lose_session(source, generation):
            backend.disconnect(writer)
            replace(backend, source, [doc(source, "new", ["new handbook"])])
            cleanup(source, generation)

        writer._vectors.drop_older = lose_session
        writer.replace("outline", [doc("outline", "old", ["old handbook"])], Embedder())
    assert ids(search(backend, ["outline"], "handbook")) == ["new"]
    assert status(backend, ["outline"])[0]["passages"] == 1 and backend.generations("outline") == {2: 1}


def test_abandoned_writes_land_only_in_their_own_generation(backend):
    replace(backend, "outline", OUTLINE)
    with backend.store() as writer:
        def lose_session(texts):
            backend.disconnect(writer)
            replace(backend, "outline", [OUTLINE[0]])
            return [embed_text(t) for t in texts]

        with pytest.raises(StoreError):
            writer.replace("outline", [*OUTLINE, doc("outline", "late", ["late page"])], lose_session)
    assert sorted({h["id"] for h in search(backend, ["outline"], "bleed radiators router late page")}) == ["boiler"]
    assert backend.count("outline", 3) == 2 and status(backend, ["outline"])[0]["passages"] == 2


def test_store_refuses_a_catalog_built_for_another_model(backend):
    replace(backend, "outline", OUTLINE)
    backend.set_model("other/model")
    with backend.store() as store:
        for call in (store.setup, lambda: store.status(["outline"]),
                     lambda: store.search(["outline"], "x", embed_text("x"), 5),
                     lambda: store.replace("outline", OUTLINE, Embedder())):
            with pytest.raises(StoreError):
                call()


def test_store_refuses_a_collection_with_other_vector_settings(backend):
    backend.reset()
    backend.qdrant("PUT", "", {"vectors": {"dense": {"size": 8, "distance": "Cosine"}}})
    with backend.store() as store, pytest.raises(StoreError):
        store.setup()


@pytest.mark.parametrize("args", [
    ([], "q", None, 5), (["outline", "outline"], "q", None, 5), (["Outline"], "q", None, 5), ([1], "q", None, 5),
    ("outline", "q", None, 5), (["outline"], "", None, 5), (["outline"], "   ", None, 5), (["outline"], 3, None, 5),
    (["outline"], "x" * 513, None, 5),
    (["outline"], "q", [0.0] * 3071, 5), (["outline"], "q", [math.nan] * 3072, 5), (["outline"], "q", ["1"] * 3072, 5),
    (["outline"], "q", None, 0), (["outline"], "q", None, 61),
    (["outline"], "q", None, True), (["outline"], "q", None, 5.0),
])
def test_search_rejects_invalid_arguments(backend, args):
    sources, query, vector, limit = args
    with backend.store() as store, pytest.raises(StoreInvalid):
        store.search(sources, query, embed_text("q") if vector is None else vector, limit)


@pytest.mark.parametrize("sources", [[], ["outline", "outline"], ["bad source"], "outline", [None]])
def test_status_rejects_invalid_sources(backend, sources):
    with backend.store() as store, pytest.raises(StoreInvalid):
        store.status(sources)


def test_replace_rejects_bad_embeddings_without_publishing(backend):
    for bad in (lambda texts: [], lambda texts: [[0.1] * 8 for _ in texts],
                lambda texts: [[math.inf] * 3072 for _ in texts], lambda texts: None):
        with backend.store() as store, pytest.raises(StoreError):
            store.replace("outline", OUTLINE, bad)
    assert status(backend, ["outline"])[0]["documents"] == 0


def test_store_methods_need_an_open_store(backend):
    store = backend.store()
    with pytest.raises(StoreError, match="not open"):
        store.search(["outline"], "q", embed_text("q"), 5)
    with store:
        pass
    with pytest.raises(StoreError, match="not open"):
        store.status(["outline"])
