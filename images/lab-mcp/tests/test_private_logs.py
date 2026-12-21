"""What the production logs keep when private text passes through the real server.

app.build_app() runs on loopback and both MCP clients call it: the SDK's own
client and plain JSON-RPC. A note's section and passage selectors, the text a
note write sends, a package's provenance, warehouse_freshness's source and
arguments the server rejects are logged by size or field name only, on
success and on failure, in lab-mcp's JSON lines (stdout) and in the Python
log records (the SDK's and httpx's). The diagnostics stay: the document id,
the error kind and lab-mcp's own error message, and the SDK's line naming the
failed tool. All data is made up.
"""

import asyncio
import functools
import json
import logging
import re

import pytest

from lab_mcp import app
from test_freshness import healthy_rows, reply
from test_read_mcp_wire import mcp  # noqa: F401  (fixture)
from test_read_notes import outline  # noqa: F401  (fixture)
from test_read_warehouse import json_reply, warehouse, wire  # noqa: F401  (fixture)
from test_release_tools import Rpc, lab_lines, sdk_call
from test_warehouse_freshness import clickhouse  # noqa: F401  (fixture)

HEADING = "Synthetic heading qz7"
PASSAGE = "synthetic passage qz8"
REPLACEMENT = "synthetic replacement qz9"
AUTHOR = "Synthetic maker qz5"
ORIGIN = "https://qz6.example/bracket.stl"
LABEL = "Synthetic private label qz4"
MARKERS = ["qz4", "qz5", "qz6", "qz7", "qz8", "qz9"]
SIZE = re.compile(r"<\d+ (?:chars|items)>")
REFUSED_SOURCE = ("source must be one of telegram, garmin, homeassistant, warehouse, "
                  "or empty for all")


@pytest.fixture
def clients(mcp):  # noqa: F811
    plain = Rpc(mcp.url)
    try:
        yield {"sdk": functools.partial(sdk_call, mcp), "rpc": plain.call}
    finally:
        plain.close()


def assert_markers_absent(capfd, caplog) -> list[dict]:
    out, err = capfd.readouterr()
    for captured in (out, err, caplog.text):
        for marker in MARKERS:
            assert marker not in captured.lower(), (marker, captured[-2000:])
    return lab_lines(out)


@pytest.mark.parametrize("client", ["sdk", "rpc"])
def test_note_selectors_and_written_text_are_logged_by_size(client, clients, outline, capfd, caplog):  # noqa: F811
    caplog.set_level(logging.INFO)
    call = clients[client]
    doc, _, routes = outline
    doc["text"] = f"## {HEADING}\n{PASSAGE} once.\n"

    def update(request):
        sent = json.loads(request[3])
        doc.update(text=sent["text"], revision=doc["revision"] + 1)
        return json_reply({"data": doc})

    routes["POST", "/documents.update"] = update
    capfd.readouterr()

    bad, text = call("notes_read", id="d1", section=HEADING)
    assert not bad and PASSAGE in text, text
    bad, text = call("notes_read", id="d1", section=HEADING + "\nsecond line")
    assert bad and "section must be non-empty, single-line heading text" in text, text
    bad, text = call("notes_read", id="d1", section="Absent qz7")
    assert not bad and text.endswith("[section heading not found]"), text
    bad, text = call("notes_read", id="d1", find=PASSAGE)
    assert not bad and "[match at start=" in text, text
    bad, text = call("notes_write", id="d1", find="absent qz8", text=REPLACEMENT)
    assert bad and "the passage was not found; nothing changed" in text, text
    bad, text = call("notes_write", id="d1", find=PASSAGE, text=REPLACEMENT)
    assert not bad and "verified at revision 4" in text, text
    # Rejected by the SDK's own argument check: a caller's value of the wrong type.
    bad, text = call("notes_read", id="d1", section=[HEADING])
    assert bad, text

    lines = assert_markers_absent(capfd, caplog)
    notes = [line for line in lines if line["tool"] in {"notes_read", "notes_write"}]
    assert [(line["tool"], line["ok"]) for line in notes] == [
        ("notes_read", True), ("notes_read", False), ("notes_read", True), ("notes_read", True),
        ("notes_write", False), ("notes_write", True),
    ]
    for line in notes:
        assert line["args"]["id"] == "d1", line  # the document stays identifiable
        for key in ("section", "find", "text"):
            assert key not in line["args"] or SIZE.fullmatch(line["args"][key]), (key, line)
    assert notes[1]["args"]["section"] == f"<{len(HEADING) + len(chr(10) + 'second line')} chars>"
    assert notes[1]["error"] == "ToolError: section must be non-empty, single-line heading text"
    assert notes[4]["error"].startswith("ToolError: the passage was not found; nothing changed")
    # The SDK still says which tool failed and which argument it rejected.
    assert "Tool 'notes_read' failed" in caplog.text and "Tool 'notes_write' failed" in caplog.text
    assert "Tool 'notes_read' rejected arguments: ['section']" in caplog.text


@pytest.mark.parametrize("client", ["sdk", "rpc"])
def test_provenance_is_logged_by_size_when_saving_is_off_refused_or_rejected(client, clients, outline, monkeypatch,
                                                                            capfd, caplog):  # noqa: F811
    caplog.set_level(logging.INFO)
    call = clients[client]
    provenance = {"original_url": ORIGIN, "author": AUTHOR, "license": "CC-BY-4.0", "original_sha256": "0" * 64}
    args = {"name": "Bracket qz5", "source": "", "preview": "view-qz6.png", "exports": ["bracket-qz6.stl"]}
    capfd.readouterr()

    monkeypatch.setenv("MANYFOLD_SAVE_ENABLED", "false")
    bad, text = call("models_package_save", **args, provenance=provenance)
    assert bad, text
    monkeypatch.setenv("MANYFOLD_SAVE_ENABLED", "true")
    monkeypatch.setenv("MANYFOLD_PACKAGE_SAVE_ENABLED", "true")
    bad, text = call("models_package_save", **args, provenance={**provenance, "original_url": "ftp://qz6.example/x"})
    assert bad, text
    bad, text = call("models_package_save", **args, provenance=f"{AUTHOR} {ORIGIN}")
    assert bad, text
    # A tool outside the private set, so the capture is shown to be real.
    bad, text = call("notes_read", id="d1")
    assert not bad, text

    lines = assert_markers_absent(capfd, caplog)
    saves = [line for line in lines if line["tool"] == "models_package_save"]
    assert [line["ok"] for line in saves] == [False, False]
    for line in saves:
        assert re.fullmatch(r"\w+", line["error"]), line
        assert line["args"]["provenance"] == "<4 items>", line
        assert all(isinstance(v, (bool, int, float)) or SIZE.fullmatch(v) for v in line["args"].values()), line
    control, = [line for line in lines if line["tool"] == "notes_read"]
    assert control["args"]["id"] == "d1" and control["ok"] is True
    assert "HTTP Request: POST http://127.0.0.1:" in caplog.text


@pytest.mark.parametrize("client", ["sdk", "rpc"])
def test_a_rejected_freshness_source_is_logged_by_size(client, clients, clickhouse, capfd, caplog):  # noqa: F811
    caplog.set_level(logging.INFO)
    call = clients[client]
    seen = clickhouse(reply(*healthy_rows()))
    capfd.readouterr()

    rejected = [LABEL, "telegram qz4", "SELECT 'qz4' FROM ods.source_freshness"]
    for source in rejected:
        bad, text = call("warehouse_freshness", source=source)
        assert bad and REFUSED_SOURCE in text and "qz4" not in text.lower(), text
    assert seen == []  # refused before any query: none of it reached the warehouse
    # Rejected by the SDK's own argument check: not a string at all.
    bad, text = call("warehouse_freshness", source=[LABEL])
    assert bad and seen == [], text
    bad, text = call("warehouse_freshness", source="garmin")
    assert not bad and "garmin" in text, text
    bad, text = call("warehouse_freshness")
    assert not bad and "telegram" in text, text
    assert len(seen) == 4  # the two fixed queries, twice

    lines = assert_markers_absent(capfd, caplog)
    fresh = [line for line in lines if line["tool"] == "warehouse_freshness"]
    assert [(line["ok"], line["args"]) for line in fresh] == [
        *[(False, {"source": f"<{len(source)} chars>"}) for source in rejected],
        (True, {"source": "<6 chars>"}),
        (True, {}),
    ]
    assert [line["error"] for line in fresh[:3]] == [f"ToolError: {REFUSED_SOURCE}"] * 3
    # The SDK still says which tool failed and which argument it rejected.
    assert "Tool 'warehouse_freshness' failed" in caplog.text
    assert "Tool 'warehouse_freshness' rejected arguments: ['source']" in caplog.text


def test_only_warehouse_freshness_logs_its_source_by_size(capfd):
    async def other_tool(source: str = "", id: str = "") -> str:
        return "done"

    async def warehouse_freshness(source: str = "", id: str = "") -> str:
        return "done"

    capfd.readouterr()
    for fn in (other_tool, warehouse_freshness):
        assert asyncio.run(app._logged(fn)(source="telegram", id="d1")) == "done"
    other, fresh = lab_lines(capfd.readouterr().out)
    assert (other["tool"], other["args"]) == ("other_tool", {"source": "telegram", "id": "d1"})
    assert (fresh["tool"], fresh["args"]) == ("warehouse_freshness", {"source": "<8 chars>", "id": "d1"})
