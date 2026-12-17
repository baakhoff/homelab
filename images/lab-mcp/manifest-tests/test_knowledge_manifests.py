"""The shipped lab-mcp configuration and a synthetic opt-in; no cluster access."""

import asyncio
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


def knowledge_url(container):
    entries = [entry for entry in container["env"] if entry["name"].startswith("KNOWLEDGE_")]
    assert len(entries) == 1, "expected exactly one knowledge setting"
    (entry,) = entries
    assert set(entry) == {"name", "value"} and entry["name"] == "KNOWLEDGE_URL"
    assert entry["value"] in ("", ORIGIN)
    assert container["envFrom"] == [{"secretRef": {"name": "lab-mcp"}}]
    return entry["value"]


def test_deployment_image_matches_version(container):
    assert (IMAGE / "VERSION").read_text().strip() == container["image"].split(":")[-1]


def replace_knowledge_env(container, entries):
    container["env"] = [entry for entry in container["env"] if not entry["name"].startswith("KNOWLEDGE_")]
    container["env"].extend(entries)


@pytest.mark.parametrize("knowledge_env", [
    [],
    [{"name": "KNOWLEDGE_URL", "value": False}],
    [{"name": "KNOWLEDGE_URL", "value": None}],
    [{"name": "KNOWLEDGE_URL", "value": " " + ORIGIN}],
    [{"name": "KNOWLEDGE_URL", "value": ORIGIN + "/"}],
    [{"name": "KNOWLEDGE_URL", "value": "https://example.invalid"}],
    [{"name": "KNOWLEDGE_URL", "valueFrom": {"secretKeyRef": {"name": "lab-mcp", "key": "KNOWLEDGE_URL"}}}],
    [{"name": "KNOWLEDGE_URL", "value": ""}, {"name": "KNOWLEDGE_URL", "value": ""}],
    [{"name": "KNOWLEDGE_URL", "value": ""}, {"name": "KNOWLEDGE_SOURCES", "value": "outline"}],
])
def test_invalid_knowledge_env_is_rejected(container, knowledge_env):
    replace_knowledge_env(container, knowledge_env)
    with pytest.raises(AssertionError):
        knowledge_url(container)


@pytest.mark.parametrize("env_from", [[], [{"configMapRef": {"name": "lab-mcp"}}]])
def test_existing_secret_env_from_is_required(container, env_from):
    container["envFrom"] = env_from
    with pytest.raises(AssertionError):
        knowledge_url(container)


def test_knowledge_egress_requires_both_selectors_and_one_port():
    docs = yaml.safe_load_all((MANIFESTS / "networkpolicy.yaml").read_text())
    routes = [rule for doc in docs for rule in doc["spec"].get("egress", [])
              if any("knowledge" in peer.get("namespaceSelector", {}).get("matchLabels", {}).values()
                     or "knowledge" in peer.get("podSelector", {}).get("matchLabels", {}).values()
                     for peer in rule.get("to", []))]
    assert routes == [{"to": [PEER], "ports": [{"protocol": "TCP", "port": 8080}]}]


@pytest.mark.parametrize("url_override", [None, "", ORIGIN], ids=["checkout", "off", "opt-in"])
@pytest.mark.parametrize("with_bearer", [False, True], ids=["no-bearer", "bearer"])
def test_manifest_settings_control_discovery(container, monkeypatch, tmp_path, url_override, with_bearer):
    monkeypatch.syspath_prepend(str(IMAGE))
    if url_override is not None:
        replace_knowledge_env(container, [{"name": "KNOWLEDGE_URL", "value": url_override}])
    url = knowledge_url(container)
    if url_override is not None:
        assert url == url_override
    # Resolve only the synthetic keys for the existing envFrom reference.
    monkeypatch.setenv("MCP_TOKEN", "x" * 32)
    monkeypatch.delenv("KNOWLEDGE_TOKEN", raising=False)
    if with_bearer:
        monkeypatch.setenv("KNOWLEDGE_TOKEN", "0" * 32)
    monkeypatch.setenv("KNOWLEDGE_URL", url)
    expected = TOOLS if url == ORIGIN and with_bearer else set()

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
