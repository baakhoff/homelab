"""The package tools (lab_mcp/packages.py) as the server offers them.

packages.py exports PACKAGE_TOOLS and registers nothing: tools.py adds them
next to the model tools, and app.py logs them as private tools. These tests
check that wiring: each tool once, where an agent finds it (the tool list,
lab_services, api_find("models")), log lines with sizes and kinds only, and
which switch values turn saving on, together with the geometry switch, in
the order the runbook (docs/runbooks/geometry-worker.md) sets them.

What a package save does against Manyfold is in tests/test_packages.py.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from lab_mcp import app, core, geometry, packages, tools

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ["models_package_save", "models_package_verify"]

# The literal switch values. manifest-tests/test_geometry_manifests.py pins
# the same ones in clusters/lab/lab-mcp/deployment.yaml (as shipped) and in
# the runbook's commits (turning it on); here they must do what the docs say.
# MANYFOLD_SAVE_ENABLED comes from the Secret, models_save's own switch.
SERVICE_URL = "http://geometry.geometry.svc.cluster.local"
SHIPPED = {"GEOMETRY_WORKER_URL": "", "MANYFOLD_PACKAGE_SAVE_ENABLED": "false"}
COMMIT_2 = {**SHIPPED, "GEOMETRY_WORKER_URL": SERVICE_URL}
COMMIT_3 = {**COMMIT_2, "MANYFOLD_PACKAGE_SAVE_ENABLED": "true"}
SWITCHES = ("GEOMETRY_WORKER_URL", "MANYFOLD_PACKAGE_SAVE_ENABLED", "MANYFOLD_SAVE_ENABLED")


def run(coro):
    return asyncio.run(coro)


# --- registration and discovery -----------------------------------------------------


def test_each_package_tool_is_registered_once_right_after_the_model_tools():
    names = [fn.__name__ for fn in tools.TOOLS]
    assert [names.count(name) for name in PACKAGE] == [1, 1]
    at = names.index("models_preview")
    assert names[at + 1:at + 3] == PACKAGE
    assert tools.TOOLS[at + 1:at + 3] == packages.PACKAGE_TOOLS


def test_both_are_private_and_neither_is_a_warehouse_run():
    assert set(PACKAGE) <= app.PRIVATE_TOOLS
    assert not set(PACKAGE) & app.PROJECTED_TOOLS


def test_the_tool_list_publishes_their_inputs_and_both_switches():
    server = MCPServer("lab")
    for fn in tools.TOOLS:
        server.tool(structured_output=False)(app._logged(fn))
    listed = {tool.name: tool for tool in run(server.list_tools())}
    save, verify = listed["models_package_save"], listed["models_package_verify"]
    assert set(save.input_schema["required"]) == {"name", "source", "preview", "exports"}
    assert {"params", "qa", "model_id", "tags"} <= set(save.input_schema["properties"])
    assert "MANYFOLD_PACKAGE_SAVE_ENABLED=true" in save.description
    assert "MANYFOLD_SAVE_ENABLED=true" in save.description
    assert set(verify.input_schema["required"]) == {"model_id", "revision", "manifest_sha256"}
    assert "only reads" in verify.description


def test_lab_services_names_both_and_says_saving_needs_both_switches():
    text = run(tools.lab_services())
    assert "models_package_save" in text and "models_package_verify" in text
    assert "MANYFOLD_PACKAGE_SAVE_ENABLED=true as well as MANYFOLD_SAVE_ENABLED=true" in text
    assert "models_package_verify re-reads a package" in text and "(read only, safe to repeat)" in text


def test_the_models_guide_describes_both_calls_and_when_not_to_repeat_a_save(monkeypatch):
    monkeypatch.setenv("MANYFOLD_CLIENT_ID", "client-fixture")
    monkeypatch.setenv("MANYFOLD_CLIENT_SECRET", "secret-fixture")
    guide = run(tools.api_find("models"))
    assert "models_package_save(name, source, preview, exports" in guide
    assert "models_package_verify(model_id, revision, manifest_sha256)" in guide
    assert "MANYFOLD_PACKAGE_SAVE_ENABLED=true" in guide
    assert "never retried" in guide and "not proof" in guide


# --- what they log -------------------------------------------------------------------

SECRETS = ("Secret Bracket", "secret-src", "secret-prev.png", "secret-a.stl", "secret-tag")


def test_a_switched_off_save_logs_disabled_and_sizes_only(monkeypatch, capsys):
    monkeypatch.setenv("MANYFOLD_SAVE_ENABLED", "true")
    monkeypatch.setenv("MANYFOLD_PACKAGE_SAVE_ENABLED", "false")
    with pytest.raises(core.ToolError):
        run(app._logged(packages.models_package_save)(
            name="Secret Bracket", source="secret-src", preview="secret-prev.png", exports=["secret-a.stl"],
            params={"width": 3}, model_id="4711", tags=["secret-tag"],
        ))
    output = capsys.readouterr().out
    line = json.loads(output)
    assert line["tool"] == "models_package_save" and line["ok"] is False and line["error"] == "ToolError"
    assert line["args"] == {"name": "<14 chars>", "source": "<10 chars>", "preview": "<15 chars>",
                            "exports": "<1 items>", "params": "<1 items>", "model_id": "<4 chars>",
                            "tags": "<1 items>"}
    assert line["run"] == {"failure_kind": "disabled"}
    assert not any(secret in output for secret in SECRETS)


def test_a_refused_verify_logs_only_the_error_kind(capsys):
    with pytest.raises(core.ToolError):
        run(app._logged(packages.models_package_verify)(
            model_id="4711", revision="secret-tag", manifest_sha256="0" * 64,
        ))
    output = capsys.readouterr().out
    line = json.loads(output)
    assert line["tool"] == "models_package_verify" and line["error"] == "ToolError"
    assert line["args"] == {"model_id": "<4 chars>", "revision": "<10 chars>", "manifest_sha256": "<64 chars>"}
    assert "run" not in line and "secret-tag" not in output


# --- the switch values, as the Deployment ships them and the runbook sets them ----------

_STATE = """
import asyncio, json
from lab_mcp import geometry, packages, sculta, tools
names = [fn.__name__ for fn in tools.TOOLS]
facts = {}
sculta.RUN.set(facts)
try:
    asyncio.run(packages.models_package_save(name="", source="", preview="", exports=[]))
except Exception:
    pass
print(json.dumps({
    "geometry_tools": len(set(names) & geometry.TOOL_NAMES),
    "package_tools": [name for name in names if name.startswith("models_package_")],
    "saving": facts.get("failure_kind") != "disabled",
    "services_note": geometry.SERVICE_NOTE in asyncio.run(tools.lab_services()),
}))
"""


def state(values: dict[str, str], secret: str | None, work: Path) -> dict:
    """What a fresh server offers with these values: the variables are read at import."""
    env = {key: value for key, value in os.environ.items() if key not in SWITCHES}
    env.update(values, PYTHONPATH=str(ROOT), PYTHONDONTWRITEBYTECODE="1", WORK_DIR=str(work), MCP_TOKEN="t" * 32)
    if secret is not None:
        env["MANYFOLD_SAVE_ENABLED"] = secret
    out = subprocess.run([sys.executable, "-c", _STATE], cwd=ROOT, env=env, capture_output=True, text=True,
                         timeout=60, check=True)
    return json.loads(out.stdout)


@pytest.mark.parametrize("values, secret, geometry_tools, saving", [
    pytest.param(SHIPPED, "true", 0, False, id="shipped"),
    pytest.param(SHIPPED, None, 0, False, id="shipped-without-the-secret-switch"),
    pytest.param(COMMIT_2, "true", 25, False, id="commit-2-the-tools"),
    pytest.param(COMMIT_3, "true", 25, True, id="commit-3-package-saving"),
    pytest.param(COMMIT_3, None, 25, False, id="commit-3-without-the-secret-switch"),
    pytest.param(COMMIT_3, "false", 25, False, id="commit-3-with-the-secret-switch-off"),
])
def test_each_step_of_the_runbook_does_what_it_says(values, secret, geometry_tools, saving, tmp_path):
    got = state(values, secret, tmp_path)
    assert got == {"geometry_tools": geometry_tools, "package_tools": PACKAGE, "saving": saving,
                   "services_note": geometry_tools == len(geometry.TOOL_NAMES)}


@pytest.mark.parametrize("value", ["yes", "1", "on", "false", ""])
def test_any_other_package_switch_value_keeps_saving_off(value, tmp_path):
    got = state({**COMMIT_3, "MANYFOLD_PACKAGE_SAVE_ENABLED": value}, "true", tmp_path)
    assert got["saving"] is False and got["package_tools"] == PACKAGE
