"""Retrieval: store candidates are re-read live before anything leaves the service."""
import math
import sys
import weakref
from dataclasses import replace

import pytest

import fakes
from knowledge import retrieval
from knowledge.deps import Deps
from knowledge.passages import prepare
from knowledge.retrieval import Unavailable, find, status


@pytest.fixture
def world():
    outline = fakes.Source("outline", [
        fakes.document(id="net", title="Network", text="# Bridge\n\nThe bridge carries vlan traffic."),
        fakes.document(id="ups", title="Power", text="The ups keeps the switch alive."),
    ])
    paperless = fakes.Source("paperless", [
        fakes.document(source="paperless", id="42", title="Invoice", text="Invoice for the switch and cables."),
    ])
    store, provider = fakes.Store(), fakes.Provider()
    fakes.indexed(store, outline, paperless)
    deps = Deps(provider=provider, store=store, sources=fakes.Sources(outline, paperless), fingerprint=fakes.fingerprint)
    return deps, outline, paperless, store, provider


def test_search_returns_live_metadata_and_the_stored_passage(world):
    deps, outline, *_ = world
    result = find(deps, "bridge vlan", ["outline"], 5, rerank=False)
    assert result.hits == [{"source": "outline", "id": "net", "title": "Network",
                            "text": "Network \u203a Bridge\n\nThe bridge carries vlan traffic.",
                            "url": "/doc/net", "updated_at": "2026-12-01T10:00:00Z", "score": 2.0}]
    assert outline.gets == ["net"]


def test_search_only_touches_the_requested_sources(world):
    deps, outline, paperless, store, _ = world
    result = find(deps, "switch", ["paperless"], 5, rerank=False)
    assert [h["source"] for h in result.hits] == ["paperless"]
    assert store.searches[-1][0] == ["paperless"] and deps.sources.calls == [["paperless"]]
    assert outline.gets == []


def test_the_query_vector_comes_from_one_embedding_call(world):
    deps, *_, provider = world
    find(deps, "switch", ["outline", "paperless"], 5, rerank=False)
    assert provider.embedded == [["switch"]]
    assert provider.reranked == []


def test_a_revoked_document_is_dropped(world):
    deps, outline, *_ = world
    del outline.docs["net"]
    result = find(deps, "bridge", ["outline"], 5, rerank=False)
    assert result.hits == [] and result.dropped == 1


def test_a_changed_document_is_dropped_until_the_next_sync(world):
    deps, outline, *_ = world
    outline.docs["net"]["text"] = "# Bridge\n\nThe bridge carries vlan traffic.\n\nEdited."
    assert find(deps, "bridge", ["outline"], 5, rerank=False).hits == []


def test_metadata_only_changes_are_caught_by_the_fingerprint(world):
    deps, outline, *_ = world
    outline.docs["net"]["title"] = "Renamed"
    assert find(deps, "bridge", ["outline"], 5, rerank=False).hits == []


def test_text_that_is_not_a_live_passage_is_never_returned(world):
    deps, outline, _, store, _ = world
    row = dict(store.index["outline"][0])
    store.override = [{**{k: row[k] for k in fakes.KEYS if k != "text"}, "text": "Injected text.",
                       "score": 9.0, "fingerprint": row["fingerprint"]}]
    assert find(deps, "bridge", ["outline"], 5, rerank=False).hits == []


def test_a_live_document_that_became_secret_is_dropped(world):
    deps, outline, _, store, _ = world
    outline.docs["net"]["text"] += "\n\npassword: " + "Tr0ub4dor" + "&3xyz"
    # A store whose fingerprint matches the live record: only the live exclusion check is left.
    store.index["outline"] = [{**r, "fingerprint": fakes.fingerprint(outline.docs[r["id"]])} for r in store.index["outline"]]
    assert find(deps, "bridge", ["outline"], 5, rerank=False).hits == []


def test_a_live_document_outside_the_adapter_contract_is_dropped(world):
    deps, outline, *_ = world
    outline.replace_on_get["net"] = {**outline.docs["net"], "url": "https://elsewhere.example/x"}
    assert find(deps, "bridge", ["outline"], 5, rerank=False).hits == []


def test_each_document_is_read_once_and_rechecks_are_bounded(world):
    deps, outline, _, store, _ = world
    outline.docs.update({f"d{i}": fakes.document(id=f"d{i}", text=f"common word {i}") for i in range(80)})
    fakes.indexed(store, outline)
    result = find(deps, "common word", ["outline"], 10, rerank=True)
    assert len(outline.gets) == len(set(outline.gets)) <= retrieval.MAX_RECHECKS
    assert result.checked == len(outline.gets)


@pytest.mark.parametrize("retained", ["body", "noncandidate passage"])
def test_reading_the_next_document_releases_unneeded_text(world, monkeypatch, retained):
    deps, outline, _, store, _ = world
    docs = {str(i): fakes.document(id=str(i), text=f"# Kept\n\nMatched {i}.\n\n# Other\n\nNoncandidate {i}.")
            for i in range(3)}
    store.override = [{"source": "outline", "id": doc["id"], "text": prepare(doc).passages[0],
                       "score": 1.0, "fingerprint": fakes.fingerprint(doc)} for doc in docs.values()]
    body_refs = {key: sys.getrefcount(doc["text"]) for key, doc in docs.items()}
    others = []
    observed = []

    class Passage(str):
        pass  # weak references let us check retention without keeping the generated text alive

    def observed_prepare(doc):
        prepared = prepare(doc)
        matching, other = prepared.passages
        tracked = Passage(other)
        others.append(weakref.ref(tracked))
        return replace(prepared, passages=[matching, tracked])

    def get(doc_id):
        observed.append({"body": any(sys.getrefcount(d["text"]) > body_refs[k] for k, d in docs.items()),
                         "noncandidate passage": any(ref() is not None for ref in others)})
        return dict(docs[doc_id])

    monkeypatch.setattr(outline, "get", get)
    monkeypatch.setattr(retrieval, "prepare", observed_prepare)
    result = find(deps, "matched", ["outline"], 3, rerank=False)
    assert (result.checked, result.dropped, len(result.hits)) == (3, 0, 3)
    assert [o[retained] for o in observed] == [False, False, False]


@pytest.mark.parametrize("stale_position", [0, 3])
def test_interleaved_candidates_each_need_the_live_fingerprint(world, stale_position):
    deps, outline, _, store, provider = world
    net, ups = outline.docs["net"], outline.docs["ups"]
    net["text"] = "# A\n\nFirst.\n\n# B\n\nSecond.\n\n# C\n\nThird."
    first, second, stale = prepare(net).passages
    (interleaved,) = prepare(ups).passages

    def candidate(doc, text, score):
        return {"source": doc["source"], "id": doc["id"], "text": text,
                "score": score, "fingerprint": fakes.fingerprint(doc)}

    store.override = [candidate(net, first, 6), candidate(ups, interleaved, 5), candidate(net, second, 4),
                      candidate(net, first, 2)]
    store.override.insert(stale_position, {**candidate(net, stale, 7), "fingerprint": "old"})
    result = find(deps, "synthetic", ["outline"], 3, rerank=True)
    assert outline.gets == ["net", "ups"]
    assert provider.reranked[0][1] == [first, interleaved, second]
    assert [h["text"] for h in result.hits] == [first, interleaved, second]
    assert (result.candidates, result.checked, result.dropped) == (5, 2, 2)


def test_search_returns_at_most_limit_hits_in_descending_order(world):
    deps, outline, _, store, _ = world
    outline.docs.update({f"d{i}": fakes.document(id=f"d{i}", text="alpha " * (i % 3 + 1) + f"beta{i}") for i in range(12)})
    fakes.indexed(store, outline)
    hits = find(deps, "alpha", ["outline"], 3, rerank=False).hits
    assert len(hits) == 3
    assert [h["score"] for h in hits] == sorted((h["score"] for h in hits), reverse=True)


def test_retrieve_reranks_only_verified_passages(world):
    deps, outline, _, store, provider = world
    outline.docs["ups"]["text"] = "Edited after the sync: the switch."
    result = find(deps, "switch", ["outline", "paperless"], 5, rerank=True)
    ((query, texts, limit),) = provider.reranked
    assert query == "switch" and limit == 1
    assert texts == ["Invoice\n\nInvoice for the switch and cables."]
    assert [h["id"] for h in result.hits] == ["42"]


def test_retrieve_uses_the_reranker_order_and_scores(world):
    deps, *_, provider = world
    provider.rerank_result = [(1, 0.9), (0, 0.4)]
    hits = find(deps, "switch", ["outline", "paperless"], 2, rerank=True).hits
    texts = provider.reranked[0][1]
    assert [h["text"] for h in hits] == [texts[1], texts[0]]
    assert [h["score"] for h in hits] == [0.9, 0.4]


def test_nothing_verified_means_no_rerank_call(world):
    deps, *_, provider = world
    assert find(deps, "nothing matches this", ["outline"], 5, rerank=True).hits == []
    assert provider.reranked == []


@pytest.mark.parametrize("bad", [
    [(5, 0.9)], [(0, 0.9), (0, 0.8)], [(0, math.nan)], [(0, math.inf)], [(-1, 0.5)], [(True, 0.5)],
    [(0, 0.1), (1, 0.9)], [(0, "0.9")], "oops", [(0, 0.9, 1)],
])
def test_a_reranker_answer_outside_its_contract_is_a_failure(world, bad):
    deps, *_, provider = world
    provider.rerank_result = bad
    with pytest.raises(Unavailable):
        find(deps, "switch", ["outline", "paperless"], 2, rerank=True)


@pytest.mark.parametrize("hit", [
    {"source": "paperless"},  # a source that was not asked for
    {"score": math.nan}, {"score": True}, {"id": "../etc"}, {"fingerprint": 7}, {"text": None},
])
def test_a_store_answer_outside_its_contract_is_a_failure(world, hit):
    deps, _, _, store, _ = world
    row = store.index["outline"][0]
    store.override = [{**{k: row[k] for k in fakes.KEYS if k != "text"}, "text": row["chunk"], "score": 1.0,
                       "fingerprint": row["fingerprint"], **hit}]
    with pytest.raises(Unavailable):
        find(deps, "bridge", ["outline"], 5, rerank=False)


@pytest.mark.parametrize("where", ["embed", "rerank", "open", "search", "get", "sources"])
def test_dependency_failures_become_one_contentless_error(world, where):
    deps, outline, _, store, provider = world
    if where in ("embed", "rerank"):
        provider.fail = where
    elif where == "get":
        outline.fail_get = True
    elif where == "sources":
        deps.sources.adapters.clear()
    else:
        store.fail = where
    with pytest.raises(Unavailable) as caught:
        find(deps, "bridge switch", ["outline", "paperless"], 5, rerank=True)
    assert "canary" not in str(caught.value) and caught.value.__cause__ is None
    assert caught.value.__suppress_context__


def test_a_wrong_vector_is_a_failure(world):
    deps, *_, provider = world
    provider.embed = lambda texts: [[0.0] * 10]
    with pytest.raises(Unavailable):
        find(deps, "bridge", ["outline"], 5, rerank=False)


def test_status_lists_requested_sources_in_order_with_zero_rows(world):
    deps, *_ = world
    store = deps.store().__enter__()
    store.index.pop("paperless"), store.synced.pop("paperless")
    assert status(deps, ["paperless", "outline"]) == [
        {"source": "paperless", "documents": 0, "passages": 0, "synced_at": ""},
        {"source": "outline", "documents": 2, "passages": 2, "synced_at": "2026-12-17T03:00:00+00:00"},
    ]


@pytest.mark.parametrize("bad", [
    [], [{"source": "outline", "documents": 1, "passages": 1, "synced_at": ""}] * 2,
    [{"source": "outline", "documents": -1, "passages": 1, "synced_at": ""}],
    [{"source": "outline", "documents": True, "passages": 1, "synced_at": ""}],
    [{"source": "outline", "documents": 1, "passages": 1, "synced_at": "soon"}],
    [{"source": "outline", "documents": 1, "passages": 1, "synced_at": "", "extra": 1}],
    [{"source": "vikunja", "documents": 1, "passages": 1, "synced_at": ""}],
])
def test_a_status_answer_outside_its_contract_is_a_failure(world, bad):
    deps, _, _, store, _ = world
    store.override = bad
    with pytest.raises(Unavailable):
        status(deps, ["outline"])
