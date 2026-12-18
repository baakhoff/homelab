"""Offline checks for the runner command; do not start Docker here."""
from subprocess import CompletedProcess

import pytest

from test_knowledge_manifests import RUNBOOK, checkout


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
    values = {arg for flag, arg in zip(cmd, cmd[1:]) if flag == "--env"}
    assert values == {f"{e['name']}={e['value']}" if "value" in e else e["name"] for e in container["env"]}


def test_qdrant_passes_synthetic_key_on_stdin(monkeypatch):
    import store_smoke as smoke

    calls = []

    def fake(*args, **kwargs):
        if args[:2] == ("docker", "inspect"):
            return CompletedProcess(args, 0, "123\n", "")
        calls.append((args, kwargs.get("input")))
        return CompletedProcess(args, 0, next(statuses), "")

    statuses = iter(("200", "401", "200", "401", "404", "401", "404"))
    monkeypatch.setattr(smoke, "command", fake)
    (container,) = checkout()["qdrant"]["spec"]["template"]["spec"]["containers"]
    smoke.check_qdrant("synthetic-knowledge-smoke", container)
    assert all(smoke.SYNTHETIC not in " ".join(args) for args, _ in calls)
    auth = [(args, header) for args, header in calls if "--header" in args]
    assert len(auth) == 3
    assert all(args[args.index("--header") + 1] == "@-" and header == f"api-key: {smoke.SYNTHETIC}\n"
               for args, header in auth)


@pytest.mark.parametrize("positive,negative,allowed", [
    ((0, "1\n", ""), (2, "", "password authentication failed for user"), True),
    ((0, "1\n", ""), (0, "1\n", ""), False),
    ((0, "1\n", ""), (2, "", "connection refused"), False),
    ((0, "1\n", ""), (2, "1\n", "password authentication failed for user"), False),
    ((0, "2\n", ""), (2, "", "password authentication failed for user"), False),
    ((2, "1\n", "synthetic-stderr-marker"), (2, "", "password authentication failed for user"), False),
])
def test_postgres_smoke_requires_scram_and_wrong_password_rejection(monkeypatch, positive, negative, allowed):
    import store_smoke as smoke

    calls = []

    def fake(*args, **kwargs):
        calls.append(args)
        reply = {1: (0, "", ""), 2: positive, 3: negative}[len(calls)]
        return CompletedProcess(args, *reply)

    monkeypatch.setattr(smoke, "command", fake)
    (container,) = checkout()["postgres"]["spec"]["template"]["spec"]["containers"]
    if allowed:
        smoke.check_postgres("synthetic-knowledge-smoke", container)
    else:
        with pytest.raises(RuntimeError, match=r"^postgres .*failed$") as failure:
            smoke.check_postgres("synthetic-knowledge-smoke", container)
        assert "synthetic-stderr-marker" not in str(failure.value)
    assert calls[0][3:] == tuple(container["readinessProbe"]["exec"]["command"])
    if positive[:2] != (0, "1\n"):
        assert len(calls) == 2
        return
    assert len(calls) == 3
    right, wrong = (args[-1] for args in calls[1:])
    assert all(args[3:5] == ("sh", "-ec") for args in calls[1:])
    assert 'PGPASSWORD="${POSTGRES_PASSWORD:?}" ' in right
    assert 'PGPASSWORD="${POSTGRES_PASSWORD:?}-invalid" ' in wrong
    assert right.replace('${POSTGRES_PASSWORD:?}" ', '${POSTGRES_PASSWORD:?}-invalid" ') == wrong
    for proof in (right, wrong):
        assert "psql -X -w -h 127.0.0.1 -p 5432" in proof
        assert "require_auth=scram-sha-256" in proof and '"SELECT 1"' in proof
        assert smoke.SYNTHETIC not in proof


def test_runbook_requires_scram_over_loopback_after_store_readiness():
    guide = RUNBOOK.read_text()
    assert 'psql -X -w -h 127.0.0.1 -p 5432' in guide
    assert 'require_auth=scram-sha-256' in guide
    assert 'pg_isready' in guide
