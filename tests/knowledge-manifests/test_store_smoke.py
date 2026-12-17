"""Offline checks for the runner command; do not start Docker here."""
import pytest

from test_knowledge_manifests import checkout


def store_command(name):
    from store_smoke import run_command

    store = checkout()[name]
    return store, run_command(store, "synthetic-knowledge-smoke")


@pytest.mark.parametrize("name", ["postgres", "qdrant"])
def test_smoke_uses_exact_manifest_image_and_hardening(name):
    store, cmd = store_command(name)
    spec = store["spec"]["template"]["spec"]
    (container,) = spec["containers"]
    ids = spec["securityContext"]
    assert cmd[:2] == ["docker", "run"]
    assert cmd[cmd.index(container["image"]) + 1:] == container.get("args", [])
    assert cmd.count("--read-only") == 1
    assert cmd[cmd.index("--user") + 1] == f"{ids['runAsUser']}:{ids['runAsGroup']}"
    assert cmd[cmd.index("--group-add") + 1] == str(ids["fsGroup"])
    assert cmd[cmd.index("--cap-drop") + 1] == "ALL"
    assert cmd[cmd.index("--security-opt") + 1] == "no-new-privileges"
    assert cmd[cmd.index("--network") + 1] == "none"
    assert "--publish" not in cmd and "--privileged" not in cmd
    assert {arg.split(":", 1)[0] for flag, arg in zip(cmd, cmd[1:]) if flag == "--tmpfs"} == {
        v["mountPath"] for v in container["volumeMounts"]
    }
    values = {arg.split("=", 1)[0]: arg.split("=", 1)[1] for flag, arg in zip(cmd, cmd[1:]) if flag == "--env"}
    assert all(values[e["name"]] == e["value"] for e in container["env"] if "value" in e)
    assert all(values[e["name"]].startswith("synthetic-") for e in container["env"] if "valueFrom" in e)
