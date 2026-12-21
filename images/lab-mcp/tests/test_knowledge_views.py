"""Exercise the real MCP wrapper and knowledge client against a synthetic loopback worker."""

import json

import pytest

from test_knowledge import BAD_RESPONSE, EVIDENCE, HIT, INVALID_ARGUMENTS, wire
from test_release_tools import sdk_call


def _reply(wire, hits):
    wire.body = json.dumps({"hits": hits}).encode()


def _result(reply):
    error, text = reply
    assert not error, text
    notice, data = text.split("\n", 1)
    assert notice == EVIDENCE
    return json.loads(data)


def _calls(wire):
    return [(method, path, json.loads(body)) for method, path, _, body in wire.seen]


def _group(*hits):
    return {"source": hits[0]["source"], "id": hits[0]["id"], "hits": list(hits)}


def test_context_groups_only_exact_document_identity_preserving_passage_citations(wire):
    other_source = {**HIT, "source": "paperless", "score": 0.6}
    other_id = {**HIT, "id": str(HIT["id"]).lower(), "score": 0.5}
    next_passage = {**HIT, "text": "Another validated passage", "score": 0.4}
    duplicate = {**HIT, "score": 0.3}
    hits = [HIT, other_source, other_id, next_passage, duplicate]
    _reply(wire, hits)
    lab = wire.start()
    args = {"query": "synthetic", "sources": ["outline", "paperless"], "limit": 5}
    # Cover both raw MCP and the supported SDK, using the existing routes and payloads.
    for reply in (lab.plain.call("knowledge_search", view="context", **args),
                  sdk_call(lab, "knowledge_retrieve", view="context", **args)):
        assert _result(reply) == {"view": "context", "documents": [
            _group(HIT, next_passage), _group(other_source), _group(other_id)
        ]}
    assert _calls(wire) == [("POST", "/v1/search", args), ("POST", "/v1/retrieve", args)]


def test_context_does_not_join_conflicting_document_metadata(wire):
    _reply(wire, [HIT, {**HIT, "text": "SYNTHETIC_MISMATCH", "updated_at": "", "score": 0.4}])
    reply = wire.start().plain.call("knowledge_search", query="x", view="context")
    assert reply == (True, "Error executing tool knowledge_search: " + BAD_RESPONSE)
    assert len(wire.seen) == 1


def test_invalid_view_arguments_stop_before_sdk_coercion_or_network(wire, caplog, capsys):
    lab = wire.start()
    for view in ("SYNTHETIC_REJECTED", " context", "CONTEXT", None, 0, True, ["context"], {"x": "context"}):
        assert lab.plain.call("knowledge_search", query="x", view=view) == (True, INVALID_ARGUMENTS)
    assert lab.plain.call("knowledge_sources", view="context") == (True, INVALID_ARGUMENTS)
    assert not wire.seen
    assert "SYNTHETIC_REJECTED" not in capsys.readouterr().out + caplog.text


def test_document_filter_is_exact_and_only_narrows_the_returned_hit_window(wire):
    other_source = {**HIT, "source": "paperless", "score": 0.6}
    other_id = {**HIT, "id": str(HIT["id"]).lower(), "score": 0.5}
    hits = [HIT, other_source, other_id]
    _reply(wire, hits)
    lab = wire.start()
    args = {"query": "synthetic", "sources": [], "limit": 3}
    keep = {"source": "outline", "id": HIT["id"]}
    assert _result(lab.plain.call("knowledge_search", document=keep, **args)) == {"hits": [HIT]}
    assert _result(sdk_call(lab, "knowledge_retrieve", document=keep, view="context", **args)) == {
        "view": "context", "documents": [_group(HIT)]
    }
    absent = {**keep, "id": "not-in-the-window"}
    assert _result(lab.plain.call("knowledge_search", document=absent, **args)) == {"hits": []}
    legacy = (False, EVIDENCE + "\n" + json.dumps({"hits": hits}, ensure_ascii=False))
    assert lab.plain.call("knowledge_search", **args) == legacy
    assert lab.plain.call("knowledge_search", view="hits", document=None, **args) == legacy
    assert _calls(wire) == [("POST", "/v1/" + route, args) for route in
                            ("search", "retrieve", "search", "search", "search")]


def test_invalid_document_filters_are_not_coerced_logged_or_sent(wire, caplog, capsys):
    lab = wire.start()
    keep = {"source": "outline", "id": HIT["id"]}
    for document in (True, [], json.dumps(keep), {}, {"id": HIT["id"]}, {"source": "outline"},
                     {**keep, "SYNTHETIC_REJECTED": 1}, {**keep, "source": "OUTLINE"},
                     {**keep, "source": "SYNTHETIC_REJECTED"}, {**keep, "source": ["outline"]},
                     *({**keep, "id": val} for val in (1, True, None, "", "x" * 129, "a/b", "a\n", " a"))):
        assert lab.plain.call("knowledge_retrieve", query="x", document=document) == (True, INVALID_ARGUMENTS)
    assert lab.plain.call("knowledge_search", query="x", sources=["paperless"], document=keep) == (
        True, INVALID_ARGUMENTS
    )
    assert not wire.seen
    assert "SYNTHETIC_REJECTED" not in capsys.readouterr().out + caplog.text


@pytest.mark.parametrize("patch", [
    {"source": "paperless"},  # valid source name, but not requested
    {"fingerprint": "SYNTHETIC_NOT_PUBLIC"},
    {"url": "//example.invalid/not-a-relative-citation"},
    {"updated_at": "2026-01-02T03:04:05+00:60"},
    {"text": " "},
    {"score": 0.8},  # would violate the original rank order
])
def test_document_filter_cannot_hide_an_invalid_worker_hit(wire, patch):
    _reply(wire, [HIT, {**HIT, "id": "other", "score": 0.5, **patch}])
    reply = wire.start().plain.call("knowledge_search", query="synthetic", sources=["outline"], view="context",
                                   document={"source": "outline", "id": HIT["id"]})
    assert reply == (True, "Error executing tool knowledge_search: " + BAD_RESPONSE)
    assert len(wire.seen) == 1


def test_timeline_orders_proven_last_edits_by_instant_not_text_or_rank(wire):
    def hit(source, doc_id, ts, score):
        return {**HIT, "source": source, "id": doc_id, "updated_at": ts, "score": score}

    older = hit("vikunja", "1", "2026-01-02T02:03:04+04:00", 1)
    ambiguous_date = hit("outline", "naive", "2026-01-02T03:04:05", 0.9)
    creation_fallback = hit("karakeep", "saved", "2026-01-03T12:00:00Z", 0.8)
    no_date = hit("outline", "undated", "", 0.7)
    day_only = hit("outline", "day", "2026-01-03", 0.6)
    newest = hit("outline", "newest", "2026-01-01T23:03:05-01:00", 0.5)
    repeat = {**newest, "text": "A second citation from the same edit", "score": 0.4}
    same_instant = hit("paperless", "2", "2026-01-02T00:03:05Z", 0.3)
    _reply(wire, [older, ambiguous_date, creation_fallback, no_date, day_only, newest, repeat, same_instant])
    lab = wire.start()
    args = {"query": "x", "sources": [], "limit": 8}
    assert _result(lab.plain.call("knowledge_retrieve", view="timeline", **args)) == {
        "view": "timeline", "last_edits": [_group(newest, repeat), _group(same_instant), _group(older)]
    }
    assert _calls(wire) == [("POST", "/v1/retrieve", args)]


def test_timeline_with_no_evidenced_edit_does_not_fall_back_to_rank_or_another_source(wire):
    _reply(wire, [{**HIT, "updated_at": ""}])
    lab = wire.start()
    args = {"query": "x", "sources": ["outline"], "limit": 1}
    assert _result(lab.plain.call("knowledge_search", view="timeline", **args)) == {
        "view": "timeline", "last_edits": []
    }
    assert _calls(wire) == [("POST", "/v1/search", args)]


def test_timeline_does_not_retry_or_widen_a_disabled_source(wire):
    wire.status, wire.body = 422, b'{"message":"SYNTHETIC_BACKEND_ERROR"}'
    lab = wire.start()
    args = {"query": "x", "sources": ["vikunja"], "limit": 1}
    assert lab.plain.call("knowledge_search", view="timeline", document={"source": "vikunja", "id": "1"},
                          **args) == (True, "Error executing tool knowledge_search: " + BAD_RESPONSE)
    assert _calls(wire) == [("POST", "/v1/search", args)]
