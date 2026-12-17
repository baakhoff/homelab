"""The shipped lab-mcp configuration and a synthetic opt-in; no cluster access."""

import asyncio
import sys
from pathlib import Path

import httpx
import pytest
import yaml

IMAGE = Path(__file__).resolve().parents[1]
MANIFESTS = IMAGE.parents[1] / "clusters/lab/lab-mcp"
ORIGIN = "http://knowledge.knowledge.svc.cluster.local"
TOOLS = {"knowledge_search", "knowledge_retrieve", "knowledge_status", "knowledge_sources"}
PEER = {"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "knowledge"}},
        "podSelector": {"matchLabels": {"app.kubernetes.io/name": "knowledge"}}}


@pytest.fixture
def container():
    dep = yaml.safe_load((MANIFESTS / "deployment.yaml").read_text())
    (container,) = dep["spec"]["template"]["spec"]["containers"]
    return container


def test_release_pins_version_and_defaults_off(container):
    assert (IMAGE / "VERSION").read_text().strip() == container["image"].split(":")[-1] == "0.4.0"
    assert [entry for entry in container["env"] if entry["name"].startswith("KNOWLEDGE_")] == [
        {"name": "KNOWLEDGE_URL", "value": ""},
    ]
    assert container["envFrom"] == [{"secretRef": {"name": "lab-mcp"}}]


def test_knowledge_egress_requires_both_selectors_and_one_port():
    docs = yaml.safe_load_all((MANIFESTS / "networkpolicy.yaml").read_text())
    routes = [rule for doc in docs for rule in doc["spec"].get("egress", [])
              if any("knowledge" in peer.get("namespaceSelector", {}).get("matchLabels", {}).values()
                     or "knowledge" in peer.get("podSelector", {}).get("matchLabels", {}).values()
                     for peer in rule.get("to", []))]
    assert routes == [{"to": [PEER], "ports": [{"protocol": "TCP", "port": 8080}]}]


@pytest.mark.parametrize(("url_override", "with_bearer", "expected"), [
    (None, False, set()), (None, True, set()), (ORIGIN, False, set()), (ORIGIN, True, TOOLS),
])
def test_manifest_settings_control_discovery(container, monkeypatch, tmp_path, url_override, with_bearer, expected):
    monkeypatch.syspath_prepend(str(IMAGE))
    env = {entry["name"]: entry["value"] for entry in container["env"]}
    # Resolve only the synthetic keys for the existing envFrom reference.
    assert container["envFrom"] == [{"secretRef": {"name": "lab-mcp"}}]
    monkeypatch.setenv("MCP_TOKEN", "x" * 32)
    monkeypatch.delenv("KNOWLEDGE_TOKEN", raising=False)
    if with_bearer:
        monkeypatch.setenv("KNOWLEDGE_TOKEN", "0" * 32)
    monkeypatch.setenv("KNOWLEDGE_URL", env["KNOWLEDGE_URL"] if url_override is None else url_override)

    from lab_mcp import app, core
    monkeypatch.setattr(core, "WORK", tmp_path)
    asgi = app.build_app()

    async def discover():
        headers = {"Authorization": "Bearer " + "x" * 32,
                   "Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2025-11-25"}
        async with asgi.app.router.lifespan_context(asgi.app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=asgi), base_url="http://test") as client:
                response = await client.post("/mcp", headers=headers,
                                             json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert response.status_code == 200
        return {tool["name"]: tool for tool in response.json()["result"]["tools"]}

    tools = asyncio.run(discover())
    assert tools.keys() & TOOLS == expected
    assert all(tools[name]["annotations"]["readOnlyHint"] is True for name in expected)
    assert {"api_call", "notes_search"} <= tools.keys()
