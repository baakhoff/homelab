"""Exercise the wiki tools against mocked Outline HTTP responses."""

import asyncio
import json

import httpx
import pytest

from lab_mcp import core

TARGET = "11111111-2222-4888-8888-555555555555"
LINKER = "22222222-3333-4444-9999-555555555555"
OTHER = "aaaaaaaa-bbbb-4ccc-9ddd-eeeeeeeeeeee"


@pytest.fixture
def outline(monkeypatch, tmp_path):
    monkeypatch.setenv("NOTES_URL", "http://127.0.0.1/api")
    monkeypatch.setenv("NOTES_PUBLIC_URL", "http://127.0.0.1:8080/")
    monkeypatch.setenv("OUTLINE_API_KEY", "outline-fixture")
    monkeypatch.setattr(core, "WORK", tmp_path)
    seen = []

    def run(tool, answers, **args):
        from lab_mcp import wiki

        pending = iter(answers)

        def handle(request):
            assert request.method == "POST" and request.url.host == "127.0.0.1"
            assert request.headers["authorization"] == "Bearer outline-fixture"
            seen.append((request.url.path, json.loads(request.content)))
            answer = next(pending, None)
            assert answer is not None, f"unexpected request: {seen[-1][0]}"
            if isinstance(answer, type) and issubclass(answer, httpx.HTTPError):
                raise answer("fixture transport failure", request=request)
            if isinstance(answer, httpx.Response):
                return answer
            return httpx.Response(200, json=answer)

        async def invoke():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                core.set_client(client)
                try:
                    return await getattr(wiki, tool)(**args)
                finally:
                    core.set_client(None)

        return asyncio.run(invoke())

    return run, seen


def list_page(rows, limit, offset, total):
    return {"data": rows, "pagination": {"limit": limit, "offset": offset, "total": total,
                                         "nextPath": "/api/documents.list?offset=999999999"}}


def backlink(doc_id=LINKER, **fields):
    return {"id": doc_id, "title": "Boiler\nmanual", "url": "/doc/boiler-abc123",
            "text": "full document text must stay out", **fields}


def test_backlinks_post_exact_filter_and_only_print_metadata(outline):
    run, seen = outline
    answer = run("notes_backlinks", [list_page([backlink()], 1, 4, 8)],
                 id=TARGET, limit=1, offset=4)
    assert seen == [("/api/documents.list", {"backlinkDocumentId": TARGET, "limit": 1, "offset": 4})]
    assert LINKER in answer and r'Boiler\nmanual' in answer
    assert "http://127.0.0.1:8080/doc/boiler-abc123" in answer
    assert "full document text must stay out" not in answer
    assert "offset=5" in answer and "999999999" not in answer


@pytest.mark.parametrize("id", ["", "some-page", TARGET.upper().replace("1111", "AAAA"), TARGET + "\n",
                                f" {TARGET}", [TARGET], f"{TARGET},{OTHER}",
                                "11111111-2222-0888-7888-555555555555"])
def test_invalid_backlink_uuid_never_lists_anything(outline, id):
    run, seen = outline
    with pytest.raises(core.ToolError, match="canonical.*UUID"):
        run("notes_backlinks", [], id=id)
    assert seen == []


@pytest.mark.parametrize("kwargs", [{"offset": True}, {"offset": -1}, {"offset": 5001},
                                     {"limit": False}, {"limit": 0}, {"limit": 26}])
def test_invalid_pagination_never_sends_request(outline, kwargs):
    run, seen = outline
    with pytest.raises(core.ToolError, match="limit|offset"):
        run("notes_backlinks", [], id=TARGET, **kwargs)
    assert seen == []


@pytest.mark.parametrize("pagination", [None, {}, {"limit": 1, "offset": 0, "total": True},
                                        {"limit": 1, "offset": 0, "total": 0},
                                        {"limit": 1, "offset": 1, "total": 8},
                                        {"limit": 1, "offset": 0, "total": 2**80},
                                        {"nextPath": "//invalid/documents?offset=9000"}])
def test_full_page_without_consistent_total_does_not_claim_complete(outline, pagination):
    run, seen = outline
    response = {"data": [backlink()]}
    if pagination is not None:
        response["pagination"] = pagination
    answer = run("notes_backlinks", [response], id=TARGET, limit=1)
    assert "unverified" in answer and "offset=1" in answer
    assert "complete" not in answer.lower() and "9000" not in answer
    assert len(seen) == 1


def test_verified_last_page_is_not_followed_even_if_outline_sends_next_path(outline):
    run, seen = outline
    answer = run("notes_backlinks", [list_page([backlink()], 1, 0, 1)], id=TARGET, limit=1)
    assert "End of results" in answer and "offset=1" not in answer
    assert len(seen) == 1


def test_verified_empty_page(outline):
    run, _ = outline
    answer = run("notes_backlinks", [list_page([], 10, 0, 0)], id=TARGET)
    assert "No visible backlinks" in answer


@pytest.mark.parametrize("response", [
    {"data": [None]}, {"data": {}}, {"data": [backlink(), backlink()]}, {"data": [backlink("slug")]},
    httpx.Response(206, json={"data": []}), httpx.Response(401, text="raw error text"),
])
def test_backlinks_fail_instead_of_printing_invalid_results(outline, response):
    run, _ = outline
    with pytest.raises(core.ToolError, match="Outline") as caught:
        run("notes_backlinks", [response], id=TARGET)
    assert "raw error text" not in str(caught.value)


def test_untrusted_title_and_link_cannot_expand_page_or_inject_rows(outline):
    run, _ = outline
    entries = [backlink(f"{i:08x}-9999-4999-8999-aaaaaaaaaaaa", title="zz\n" * 1000,
                        url="//invalid/doc/unsafe") for i in range(25)]
    text = run("notes_backlinks", [list_page(entries, 25, 5000, 10_000)],
               id=TARGET, limit=25, offset=5000)
    assert len(text) < 10_000
    assert "truncated" in text and "link unavailable" in text
    assert "//invalid" not in text and "offset=5025" not in text and "offset cap" in text
