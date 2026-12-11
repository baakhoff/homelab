"""The nine 3D tools through lab-mcp's real MCP endpoint, end to end.

Every call here is JSON-RPC over HTTP to app.build_app() - the token door,
the log wrapper and the MCP server the cluster runs - and every tool reaches
its service over a real loopback socket: the pretend Sculta worker of
test_sculta.py (or a real v0.4.6 worker when SCULTA_WORKER_URL names one)
and the fake Manyfold v0.154.1 of test_models.py. Nothing in between is
replaced: not revision_outputs, not the HTTP client.

Run from images/lab-mcp:  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. uv run --no-project --python 3.13 --with-requirements requirements.txt --with pytest --with reportlab pytest -q -p no:cacheprovider
"""

import inspect
import itertools
from collections import Counter

import httpx
import pytest
from starlette.testclient import TestClient

from lab_mcp import app, core, models, sculta, tools

NINE = ["sculta_eval", "sculta_preview", "sculta_export", "sculta_process", "sculta_inspect", "sculta_spec",
        "models_search", "models_get", "models_save"]
TOKEN = "integration-test-token-0123456789"
HEADERS = {"Authorization": f"Bearer {TOKEN}", "Accept": "application/json, text/event-stream",
           "Content-Type": "application/json"}


class Mcp:
    """An MCP client's side of lab-mcp: initialize, tools/list, tools/call."""

    def __init__(self, http: TestClient):
        self.http = http
        self.ids = itertools.count(1)

    def rpc(self, method: str, params: dict | None = None) -> dict:
        reply = self.http.post("/mcp", headers=HEADERS, json={
            "jsonrpc": "2.0", "id": next(self.ids), "method": method, "params": params or {}})
        assert reply.status_code == 200, reply.text
        answer = reply.json()
        assert "error" not in answer, answer
        return answer["result"]

    def call(self, name: str, **arguments) -> tuple[bool, str]:
        result = self.rpc("tools/call", {"name": name, "arguments": arguments})
        text = "\n".join(item["text"] for item in result["content"] if item["type"] == "text")
        return bool(result.get("isError")), text


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """lab-mcp's ASGI app with a loopback-only HTTP client for its tools."""
    monkeypatch.setenv("MCP_TOKEN", TOKEN)
    monkeypatch.setattr(core, "WORK", tmp_path)
    hosts: list[str] = []

    async def note(request):
        hosts.append(request.url.host)

    client = httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=httpx.Timeout(60, connect=5),
                               event_hooks={"request": [note]})
    core.set_client(client)
    with TestClient(app.build_app()) as http:
        mcp = Mcp(http)
        mcp.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                               "clientInfo": {"name": "test", "version": "0"}})
        yield mcp
        http.portal.call(client.aclose)
    core.set_client(None)
    assert set(hosts) <= {"127.0.0.1"}


# --- registration and discovery -------------------------------------------------


def test_the_nine_tools_are_published_once_each_with_their_real_inputs(lab):
    listed = lab.rpc("tools/list")
    assert "nextCursor" not in listed
    published = {tool["name"]: tool for tool in listed["tools"]}
    counts = Counter(tool["name"] for tool in listed["tools"])
    assert [name for name, count in counts.items() if count > 1] == []
    assert len(listed["tools"]) == len(tools.TOOLS)
    functions = {fn.__name__: fn for fn in sculta.SCULTA_TOOLS + models.MODEL_TOOLS}
    assert sorted(functions) == sorted(NINE)
    for name in NINE:
        assert counts[name] == 1, name
        tool, fn = published[name], functions[name]
        params = inspect.signature(fn).parameters
        schema = tool["inputSchema"]
        assert list(schema["properties"]) == list(params), name
        assert sorted(schema.get("required", [])) == sorted(
            key for key, param in params.items() if param.default is inspect.Parameter.empty), name
        for key, prop in schema["properties"].items():
            assert "type" in prop or "anyOf" in prop, (name, key, prop)  # the annotation resolved
        assert tool["description"] == inspect.getdoc(fn), name
