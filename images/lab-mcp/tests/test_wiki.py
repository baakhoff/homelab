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


def test_backlinks_allow_ascii_tilde_only_in_an_accepted_doc_path(outline):
    run, _ = outline
    path = "/doc/boiler-~-manual-abc123"
    rejected = [f"//invalid{path}", path + "?other=1", path.replace("~", "%7E")]
    docs = [backlink(url=path)] + [
        backlink(f"{i:08x}-9999-4999-8999-aaaaaaaaaaaa", url=url)
        for i, url in enumerate(rejected)
    ]
    text = run("notes_backlinks", [list_page(docs, 10, 0, len(docs))], id=TARGET)
    assert f"http://127.0.0.1:8080{path}\n" in text
    assert text.count("(link unavailable)") == len(rejected)
    assert all(url not in text for url in rejected)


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


CONFIRM = "archive with descendants"
ARCHIVED_AT = "2026-01-02T03:04:05.123Z"
INFO = ("/api/documents.info", {"id": TARGET})
CHILDREN = ("/api/documents.list", {"parentDocumentId": TARGET, "limit": 1, "offset": 0,
                                     "statusFilter": ["published", "draft", "archived"]})
ARCHIVE = ("/api/documents.archive", {"id": TARGET})


def document(id=TARGET, archived_at=None, **fields):
    return {"data": {"id": id, "title": 'Device\n"details"', "archivedAt": archived_at,
                     "deletedAt": None, "text": "not for display", **fields}}


def test_default_archive_is_preview_of_exact_title_and_id_only(outline):
    run, seen = outline
    text = run("notes_archive", [document()], id=TARGET)
    assert seen == [INFO]
    assert TARGET in text and r'"Device\n\"details\""' in text
    assert "Dry run" in text and CONFIRM in text and "subtree" in text
    assert "hidden" in text and "Restore" in text and "not for display" not in text


@pytest.mark.parametrize("confirm", [True, 1, 0, None, [], "", "true", "TRUE", "false", "yes",
                                      CONFIRM + " ", CONFIRM.upper()])
def test_malformed_archive_confirmation_never_sends_a_request(outline, confirm):
    run, seen = outline
    with pytest.raises(core.ToolError, match="confirm"):
        run("notes_archive", [], id=TARGET, confirm=confirm)
    assert seen == []


@pytest.mark.parametrize("id", ["", [TARGET], TARGET + "\n", "https://invalid/doc/slug", f"{TARGET},{OTHER}"])
def test_archive_rejects_anything_but_a_single_document_uuid(outline, id):
    run, seen = outline
    with pytest.raises(core.ToolError, match="canonical.*UUID"):
        run("notes_archive", [], id=id, confirm=CONFIRM)
    assert seen == []


@pytest.mark.parametrize("reply", [
    httpx.Response(404, text="not for display"), document(id=OTHER), {"data": None},
    {"data": {"id": TARGET, "title": "Missing archive state"}},
    document(archived_at=True), document(archived_at="not a timestamp"),
    document(title="x" * 2000), document(deletedAt=ARCHIVED_AT),
    httpx.Response(200, content=(f'{{"data":{{"id":"{OTHER}","id":"{TARGET}",'
                                '"title":"duplicate id","archivedAt":null}}').encode()),
])
def test_archive_fails_closed_when_target_is_not_verifiable(outline, reply):
    run, seen = outline
    with pytest.raises(core.ToolError, match="nothing was written") as caught:
        run("notes_archive", [reply], id=TARGET, confirm=CONFIRM)
    assert seen == [INFO] and "not for display" not in str(caught.value)


def test_already_archived_note_is_not_written_again(outline):
    run, seen = outline
    text = run("notes_archive", [document(archived_at=ARCHIVED_AT)], id=TARGET, confirm=CONFIRM)
    assert "Already archived" in text and TARGET in text and "Restore" in text
    assert seen == [INFO]


def test_archive_refuses_when_visible_child_exists(outline):
    run, seen = outline
    with pytest.raises(core.ToolError, match="visible child"):
        run("notes_archive", [document(), list_page([backlink()], 1, 0, 1)], id=TARGET, confirm=CONFIRM)
    assert seen == [INFO, CHILDREN]


@pytest.mark.parametrize("children", [
    {"data": []}, {"data": {}}, list_page([], 1, 0, 2), list_page([], 1, 1, 0),
    list_page([], True, 0, 0), list_page([], 1, 0, "0"),
    httpx.Response(206, json=list_page([], 1, 0, 0)), httpx.ReadTimeout,
])
def test_archive_refuses_unverifiable_children_check(outline, children):
    run, seen = outline
    with pytest.raises(core.ToolError, match="could not verify.*children"):
        run("notes_archive", [document(), children], id=TARGET, confirm=CONFIRM)
    assert seen == [INFO, CHILDREN]


def test_confirmed_archive_writes_once_then_reads_back_exact_target(outline):
    run, seen = outline
    archived = document(archived_at=ARCHIVED_AT)
    text = run("notes_archive", [document(), list_page([], 1, 0, 0), archived, archived], id=TARGET, confirm=CONFIRM)
    assert seen == [INFO, CHILDREN, ARCHIVE, INFO]
    assert f"[id {TARGET}]" in text and "Verified archived" in text
    assert "Restore" in text and "hidden" in text and "not for display" not in text


@pytest.mark.parametrize("ack,readback,detail", [
    (document(archived_at=ARCHIVED_AT), document(), "not archived"),
    (document(archived_at=ARCHIVED_AT), document(id=OTHER, archived_at=ARCHIVED_AT), "could not verify"),
    (document(archived_at=ARCHIVED_AT), httpx.ReadTimeout, "could not verify"),
    (document(archived_at=ARCHIVED_AT), document(archived_at="2026-01-02T03:04:06.000Z"), "different archive time"),
    (document(id=OTHER, archived_at=ARCHIVED_AT), document(archived_at=ARCHIVED_AT), "is archived"),
    (document(), document(archived_at=ARCHIVED_AT), "is archived"),
    (httpx.Response(502, text="not for display"), document(), "not archived"),
    (httpx.ReadTimeout, document(archived_at=ARCHIVED_AT), "is archived"),
])
def test_uncertain_archive_reports_outcome_and_never_retries_post(outline, ack, readback, detail):
    run, seen = outline
    with pytest.raises(core.ToolError, match=f"outcome unconfirmed.*{detail}") as caught:
        run("notes_archive", [document(), list_page([], 1, 0, 0), ack, readback], id=TARGET, confirm=CONFIRM)
    assert seen == [INFO, CHILDREN, ARCHIVE, INFO]
    assert "do not retry" in str(caught.value) and "not for display" not in str(caught.value)


def test_archive_suppresses_a_concurrent_duplicate_for_the_same_id(outline):
    from lab_mcp.wiki import notes_archive

    _, seen = outline

    async def scenario():
        archive_started = asyncio.Event()
        allow_archive_response = asyncio.Event()
        archived = document(archived_at=ARCHIVED_AT)

        async def handle(request):
            call = (request.url.path, json.loads(request.content))
            seen.append(call)
            if call == INFO:
                answer = archived if allow_archive_response.is_set() else document()
            elif call == CHILDREN:
                answer = list_page([], 1, 0, 0)
            elif call == ARCHIVE:
                assert not archive_started.is_set(), "a duplicate POST reached Outline"
                archive_started.set()
                await allow_archive_response.wait()
                answer = archived
            else:
                pytest.fail(f"unexpected request {call}")
            return httpx.Response(200, json=answer)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            core.set_client(client)
            try:
                first = asyncio.create_task(notes_archive(TARGET, CONFIRM))
                try:
                    async with asyncio.timeout(2):
                        await archive_started.wait()
                    with pytest.raises(core.ToolError, match="already in progress"):
                        await notes_archive(TARGET, CONFIRM)
                finally:
                    allow_archive_response.set()
                    assert "Verified archived" in await first
                assert "Already archived" in await notes_archive(TARGET, CONFIRM)
            finally:
                core.set_client(None)

    asyncio.run(scenario())
    assert seen == [INFO, CHILDREN, ARCHIVE, INFO, INFO]


def test_archive_confirmation_schema_and_validation_survive_mcp_registration(outline):
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError as MCPToolError
    from mcp.types import CallToolResult, TextContent

    from lab_mcp.app import _logged
    from lab_mcp.wiki import notes_archive

    _, seen = outline

    async def scenario():
        def handle(request):
            seen.append((request.url.path, json.loads(request.content)))
            return httpx.Response(200, json=document())

        server = MCPServer("wiki-fixture")
        server.tool(structured_output=False)(_logged(notes_archive))
        [tool] = await server.list_tools()
        schema = tool.input_schema["properties"]["confirm"]
        assert schema["default"] is False and schema["enum"] == [False, CONFIRM]
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            core.set_client(client)
            try:
                for value in (0, 0.0, True, "true", "false", 1, CONFIRM + " "):
                    with pytest.raises(MCPToolError, match="confirm"):
                        await server.call_tool("notes_archive", {"id": TARGET, "confirm": value})
                assert seen == []
                answer = await server.call_tool("notes_archive", {"id": TARGET})
                assert isinstance(answer, CallToolResult)
                [payload] = answer.content
                assert isinstance(payload, TextContent) and "Dry run" in payload.text
            finally:
                core.set_client(None)

    asyncio.run(scenario())
    assert seen == [INFO]
