"""Entry points: what runs without the provider, storage and source modules, and the full loop."""
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx

import fakes
from knowledge import __main__ as entry
from knowledge import api, sync
from knowledge.deps import Deps
from loopback import running

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "E" * 36
ENV = {"KNOWLEDGE_TOKEN": TOKEN, "KNOWLEDGE_SOURCES": "outline,vikunja", "KNOWLEDGE_ZDR_VERIFIED": "true"}
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def test_importing_the_entry_points_loads_no_collaborator_module():
    code = ("import sys, knowledge.__main__, knowledge.sync, knowledge.api; "
            "print([m for m in ('knowledge.provider', 'knowledge.storage', 'knowledge.sources') if m in sys.modules])")
    out = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, capture_output=True, text=True, check=True,
                         env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(ROOT)})
    assert out.stdout.strip() == "[]"


def test_the_server_entry_point_serves_the_app(caplog):
    served = []
    assert entry.main(env=ENV, deps=Deps(None, None, None, None), serve=served.append) == 0
    (app,) = served
    assert app.openapi_url is None and app.docs_url is None


def test_the_server_entry_point_refuses_bad_settings_without_echo(caplog):
    served = []
    assert entry.main(env={**ENV, "KNOWLEDGE_TOKEN": "short-canary"}, deps=Deps(None, None, None, None),
                      serve=served.append) == 2
    assert served == [] and "canary" not in caplog.text


def test_the_server_entry_point_needs_a_token():
    assert entry.main(env={"KNOWLEDGE_SOURCES": "outline"}, deps=Deps(None, None, None, None),
                      serve=lambda app: None) == 2


def test_end_to_end_sync_then_search_and_retrieve_over_http():
    outline = fakes.Source("outline", [
        fakes.document(id="wol", title="Wake on LAN",
                       text="# Wake on LAN\n\nSend the magic packet from the gateway.\n\n## Notes\n\nOnly on the wired port."),
        fakes.document(id="ups", title="Power", text="The ups keeps the switch alive for ten minutes."),
        fakes.document(id="pw", title="Passwords", text="Router admin login."),
    ])
    vikunja = fakes.Source("vikunja", [
        fakes.document(source="vikunja", id="7", title="Replace ups battery", text="Order a new battery for the ups.",
                       url="/tasks/7"),
    ])
    store, provider = fakes.Store(), fakes.Provider()
    deps = Deps(provider=provider, store=store, sources=fakes.Sources(outline, vikunja), fingerprint=fakes.fingerprint)
    assert sync.main([], env=ENV, deps=deps) == sync.EXIT_OK

    with running(api.create_app(api.Settings.from_env(ENV), deps)) as url, httpx.Client(base_url=url) as client:
        status = client.get("/v1/status", headers=AUTH).json()
        assert [(s["source"], s["documents"]) for s in status["sources"]] == [("outline", 2), ("vikunja", 1)]

        hits = client.post("/v1/search", json={"query": "ups battery"}, headers=AUTH).json()["hits"]
        assert {(h["source"], h["id"]) for h in hits} == {("outline", "ups"), ("vikunja", "7")}
        assert all(h["url"] in ("/doc/ups", "/tasks/7") for h in hits)

        retrieved = client.post("/v1/retrieve", json={"query": "magic packet wired", "limit": 1}, headers=AUTH).json()
        assert [(h["id"], h["text"]) for h in retrieved["hits"]] == [
            ("wol", "Wake on LAN\n\nSend the magic packet from the gateway.")]

        # The source changes after the sync: the edited record and the revoked one disappear at once.
        outline.docs["ups"]["text"] = "Rewritten."
        del vikunja.docs["7"]
        assert client.post("/v1/search", json={"query": "ups battery"}, headers=AUTH).json() == {"hits": []}
        assert all("Router" not in t for _, texts, _ in provider.reranked for t in texts)

    assert sync.main([], env=ENV, deps=deps) == sync.EXIT_OK
    assert {r["id"] for r in store.index["vikunja"]} == set()
    assert [r["chunk"] for r in store.index["outline"] if r["id"] == "ups"] == ["Power\n\nRewritten."]


def test_the_dry_run_is_runnable_as_a_module_and_reads_nothing_when_off():
    out = subprocess.run([sys.executable, "-B", "-m", "knowledge.sync", "--dry-run"], cwd=ROOT, capture_output=True,
                         text=True, env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(ROOT)})
    assert out.returncode == sync.EXIT_DISABLED
    assert [json.loads(line) for line in out.stderr.splitlines()] == [{"event": "sync", "outcome": "disabled"}]
