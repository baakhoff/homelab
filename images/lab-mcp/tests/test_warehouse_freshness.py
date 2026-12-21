"""warehouse_freshness: freshness.report as a tool, reading a ClickHouse on loopback.

The tool sends the report's two fixed queries through the warehouse's own
client (_clickhouse) and nothing else: the caller names a source, never SQL.
Stale, partial and missing evidence are judged as freshness.py says; a
warehouse that refuses, cannot be reached or has no password gives UNKNOWN
lines, never OK. Both MCP clients see the same tool on the real server.
All data is made up.
"""

import asyncio
import functools
import inspect
import socket

import pytest

from lab_mcp import app, core, freshness, services, tools
from test_freshness import AS_OF, block, healthy_rows, reply
from test_read_mcp_wire import mcp  # noqa: F401  (fixture)
from test_read_warehouse import json_reply, run_tool, warehouse, wire  # noqa: F401  (fixtures)
from test_release_tools import Rpc, sdk, sdk_call

HEADER = "Freshness as of 2026-12-21 16:00:00Z (warehouse clock, UTC)."
STALE_TELEGRAM = {("telegram", "main"): dict(
    last_attempt_at="2026-12-21 15:21:00.000", last_status="failed", last_error_kind="auth",
    last_success_at="2026-12-18 09:31:00.000", failures_since_success=78, failures_7d=78)}
PARTIAL_TELEGRAM_NO_GARMIN = {("telegram", "main"): dict(last_status="partial"), ("garmin", ""): None}
JSON_COMPACT = {"default_format": ["JSONCompact"]}


@pytest.fixture
def clickhouse(warehouse, wire):  # noqa: F811
    """Answers the clock query, then the evidence query, each by its exact SQL; anything else is a 400."""
    _, seen, routes = wire
    answers = {freshness.NOW_QUERY: json_reply(reply([AS_OF], columns=["now"]))}
    routes["POST", "/"] = lambda request: answers.get(request[3].decode(), (400, {}, b"unexpected SQL"))

    def evidence(table=None, status=200, body=b""):
        answers[freshness.QUERY] = (json_reply(table) if status == 200
                                    else (status, {"Content-Type": "text/plain"}, body))
        return seen

    return evidence


def sent(seen):
    return [(method, path, query, body.decode()) for method, path, query, body in seen]


# --- registration -------------------------------------------------------------------


def test_registered_once_after_warehouse_query_with_one_optional_source():
    names = [fn.__name__ for fn in tools.TOOLS]
    assert names.count("warehouse_freshness") == 1
    assert names[names.index("warehouse_query") + 1] == "warehouse_freshness"
    params = inspect.signature(tools.warehouse_freshness).parameters
    assert list(params) == ["source"] and params["source"].default == ""
    # Its only argument is a name from a fixed list: logged as given, like the other warehouse tools.
    assert "warehouse_freshness" not in app.PRIVATE_TOOLS | app.PROJECTED_TOOLS


def test_lab_services_names_it():
    text = asyncio.run(tools.lab_services())
    assert "warehouse_freshness" in text and "UNKNOWN" in text


# --- the tool against ClickHouse on loopback ------------------------------------------


def test_two_fixed_queries_judge_stale_and_missing_evidence(monkeypatch, clickhouse):
    seen = clickhouse(reply(*healthy_rows({**STALE_TELEGRAM, ("garmin", ""): None})))
    text = run_tool(monkeypatch, tools.warehouse_freshness)
    assert text.splitlines()[0] == HEADER
    assert block(text, "warehouse").startswith("warehouse: OK")
    # The newest try failed: that leads; the success three days back is aged on its own line.
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync FAILING, warehouse OK")
    assert "latest observed try 2026-12-21 15:21:00Z (39m ago): failed (auth)" in main
    assert "last observed complete success 2026-12-18 09:31:00Z (3d 6h 29m ago), 12 records: STALE" in main
    assert "garmin: UNKNOWN - nothing about it in the newest build" in text
    assert block(text, "homeassistant").startswith("homeassistant: raw arrival OK, ODS arrival OK, warehouse OK")
    assert sent(seen) == [("POST", "/", JSON_COMPACT, freshness.NOW_QUERY),
                          ("POST", "/", JSON_COMPACT, freshness.QUERY)]


def test_one_source_with_partial_evidence(monkeypatch, clickhouse):
    seen = clickhouse(reply(*healthy_rows(PARTIAL_TELEGRAM_NO_GARMIN)))
    text = run_tool(monkeypatch, tools.warehouse_freshness, source="telegram")
    main = block(text, "telegram/main")
    assert main.startswith("telegram/main: sync PARTIAL") and "partial: work left for the next run" in main
    assert "sync OK" not in text
    assert "garmin" not in text and "homeassistant" not in text
    assert [body for *_, body in sent(seen)] == [freshness.NOW_QUERY, freshness.QUERY]


@pytest.mark.parametrize("status, body", [
    (500, b"Code: 60. DB::Exception: Unknown table expression identifier"),
    (404, b"SYNTHETIC-BACKEND-MARKER first line\nsecond line"),
])
def test_a_refused_evidence_query_is_unknown_and_shows_none_of_the_reply(monkeypatch, clickhouse, status, body):
    seen = clickhouse(status=status, body=body)
    text = run_tool(monkeypatch, tools.warehouse_freshness)
    lines = text.splitlines()
    assert lines[0] == HEADER
    assert lines[1] == "The evidence could not be read: ClickHouse refused the query (its reply is not shown)."
    assert lines[2:6] == [f"{name}: UNKNOWN - not judged" for name in ("warehouse", "telegram", "garmin", "homeassistant")]
    assert "OK" not in text and len(seen) == 2
    for marker in ("SYNTHETIC-BACKEND-MARKER", "Code: 60", "Unknown table", "second line"):
        assert marker not in text


def test_a_reply_that_is_not_the_table_is_unknown(monkeypatch, clickhouse):
    clickhouse(status=200, table={"meta": [{"name": "source"}], "data": [["telegram"]]})
    text = run_tool(monkeypatch, tools.warehouse_freshness, source="garmin")
    assert "The evidence could not be read: the reply was not the expected table." in text
    assert "garmin: UNKNOWN - not judged" in text and "OK" not in text


def test_without_a_password_nothing_is_sent_and_nothing_judged(monkeypatch, clickhouse):
    seen = clickhouse(reply(*healthy_rows()))
    monkeypatch.delenv("CLICKHOUSE_PASSWORD")
    text = run_tool(monkeypatch, tools.warehouse_freshness)
    lines = text.splitlines()
    assert lines[0] == "Freshness: the warehouse clock could not be read, so nothing is judged."
    assert lines[1].startswith("Why: the warehouse has no password set on the server yet, so it cannot be used")
    assert "warehouse: UNKNOWN - not judged" in lines and "OK" not in text and seen == []


def test_an_unreachable_warehouse_is_unknown_and_its_address_is_not_shown(monkeypatch, clickhouse):
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    monkeypatch.setattr(services, "CLICKHOUSE_URL", f"http://127.0.0.1:{port}")
    text = run_tool(monkeypatch, tools.warehouse_freshness)
    assert "the warehouse could not be reached (ConnectError)" in text
    assert str(port) not in text and "127.0.0.1" not in text and "OK" not in text


@pytest.mark.parametrize("source", ["Telegram", "raw", "telegram; DROP TABLE x", " "])
def test_any_other_source_is_refused_before_any_query(monkeypatch, clickhouse, source):
    seen = clickhouse(reply(*healthy_rows()))
    with pytest.raises(core.ToolError, match="source must be one of telegram, garmin, homeassistant, warehouse"):
        run_tool(monkeypatch, tools.warehouse_freshness, source=source)
    assert seen == []


# --- both MCP clients, on the real server ---------------------------------------------


def test_both_clients_list_it_and_get_the_same_report(mcp, clickhouse):  # noqa: F811
    async def listed(session):
        page = await session.list_tools()
        return {tool.name: tool.model_dump(by_alias=True)["inputSchema"] for tool in page.tools}

    plain = Rpc(mcp.url)
    try:
        by_plain = {tool["name"]: tool["inputSchema"] for tool in plain.rpc("tools/list")["tools"]}
        for schema in (sdk(mcp, listed)["warehouse_freshness"], by_plain["warehouse_freshness"]):
            assert schema["properties"]["source"]["type"] == "string"
            assert schema["properties"]["source"]["default"] == "" and not schema.get("required")

        for call in (functools.partial(sdk_call, mcp), plain.call):
            seen = clickhouse(reply(*healthy_rows(STALE_TELEGRAM)))
            seen.clear()
            failed, text = call("warehouse_freshness", source="telegram")
            assert not failed and block(text, "telegram/main").startswith("telegram/main: sync FAILING, warehouse OK")
            assert [body for *_, body in sent(seen)] == [freshness.NOW_QUERY, freshness.QUERY]

            clickhouse(reply(*healthy_rows(PARTIAL_TELEGRAM_NO_GARMIN)))
            failed, text = call("warehouse_freshness")
            assert not failed and "partial: work left for the next run" in text
            assert "garmin: UNKNOWN - nothing about it in the newest build" in text

            clickhouse(status=503, body=b"synthetic overload")
            failed, text = call("warehouse_freshness", source="garmin")
            assert not failed and "garmin: UNKNOWN - not judged" in text and "OK" not in text

            seen.clear()
            failed, text = call("warehouse_freshness", source="SELECT 1")
            assert failed and "source must be one of" in text and seen == []
    finally:
        plain.close()
