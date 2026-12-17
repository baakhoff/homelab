"""python -m knowledge.sync: coherent per-source snapshots, and a dry run that only counts."""
import json
import logging

import pytest

import fakes
from knowledge import storage, sync
from knowledge.deps import Deps
from knowledge.passages import prepare

ENV = {"KNOWLEDGE_SOURCES": "outline,paperless", "KNOWLEDGE_ZDR_VERIFIED": "true"}
CANARY = "canarycontent"


class World:
    def __init__(self):
        self.outline = fakes.Source("outline", [
            fakes.document(id="net", title="Network", text=f"# Bridge\n\nThe bridge {CANARY}."),
            fakes.document(id="long", title="Long", text=" ".join(f"Sentence {i} here." for i in range(2000))),
            fakes.document(id="keys", title="Keys", text="token " + "gh" + "p_" + "a1" * 18),
            fakes.document(id="blank", title="Blank", text="  "),
        ])
        self.paperless = fakes.Source("paperless", [
            fakes.document(source="paperless", id="42", title="Invoice", text="Invoice for the switch."),
        ])
        self.store, self.provider = fakes.Store(), fakes.Provider()
        self.deps = Deps(provider=self.provider, store=self.store,
                         sources=fakes.Sources(self.outline, self.paperless), fingerprint=fakes.fingerprint)

    def events(self, caplog, kind="sync_source"):
        return [json.loads(r.getMessage()) for r in caplog.records
                if r.name == "knowledge" and json.loads(r.getMessage())["event"] == kind]


@pytest.fixture
def world(caplog):
    caplog.set_level(logging.DEBUG)
    return World()


def run(world, env=ENV, argv=()):
    return sync.main(list(argv), env=env, deps=world.deps)


# -- gates ---------------------------------------------------------------------

@pytest.mark.parametrize("env", [{}, {"KNOWLEDGE_SOURCES": "outline"}, {**ENV, "KNOWLEDGE_ZDR_VERIFIED": "yes"},
                                 {"KNOWLEDGE_ZDR_VERIFIED": "true"}])
def test_sync_does_nothing_unless_both_gates_are_open(world, env, caplog):
    assert run(world, env) == sync.EXIT_DISABLED
    assert world.deps.sources.calls == [] and world.store.setups == 0 and world.provider.embedded == []
    assert world.events(caplog, "sync") == [{"event": "sync", "outcome": "disabled"}]


def test_a_bad_setting_is_a_usage_error(world):
    assert run(world, {**ENV, "KNOWLEDGE_SOURCES": "outline,outline"}) == sync.EXIT_USAGE
    assert world.deps.sources.calls == []


def test_unknown_arguments_are_a_usage_error(world):
    with pytest.raises(SystemExit) as caught:
        run(world, argv=["--everything"])
    assert caught.value.code == 2


# -- indexing ------------------------------------------------------------------

def test_sync_indexes_each_enabled_source_from_live_records(world, caplog):
    assert run(world) == sync.EXIT_OK
    assert world.store.setups == 1
    indexed = {(r["source"], r["id"]) for rows in world.store.index.values() for r in rows}
    assert indexed == {("outline", "net"), ("outline", "long"), ("paperless", "42")}
    long_rows = [r["chunk"] for r in world.store.index["outline"] if r["id"] == "long"]
    assert long_rows == prepare(world.outline.docs["long"]).passages and len(long_rows) > 16
    assert all(1 <= len(batch) <= 16 for batch in world.provider.embedded)
    assert sorted(world.outline.gets) == ["blank", "keys", "long", "net"]


def test_sync_reports_counts_per_source_without_content(world, caplog):
    run(world)
    outline, paperless = world.events(caplog)
    passages = 1 + len(prepare(world.outline.docs["long"]).passages)
    assert {k: outline[k] for k in ("source", "outcome", "documents", "passages", "revoked", "excluded_secret",
                                    "excluded_empty")} == {
        "source": "outline", "outcome": "ok", "documents": 2, "passages": passages, "revoked": 0,
        "excluded_secret": 1, "excluded_empty": 1}
    assert outline["batches"] == len(world.provider.embedded) - 1 and paperless["documents"] == 1
    assert world.events(caplog, "sync")[-1]["outcome"] == "ok"
    assert CANARY not in caplog.text and "Invoice" not in caplog.text and '"net"' not in caplog.text


def test_a_record_revoked_after_the_scan_is_not_indexed(world, caplog):
    world.outline.replace_on_get["net"] = None
    assert run(world) == sync.EXIT_OK
    assert "net" not in {r["id"] for r in world.store.index["outline"]}
    assert world.events(caplog)[0]["revoked"] == 1


def test_a_record_changed_after_the_scan_is_indexed_as_it_is_now(world):
    world.outline.replace_on_get["net"] = {**world.outline.docs["net"], "text": "Rewritten body."}
    run(world)
    assert [r["chunk"] for r in world.store.index["outline"] if r["id"] == "net"] == ["Network\n\nRewritten body."]


# -- failures keep the last good snapshot ----------------------------------------

def outline_embed(world, broken):
    """Break embedding for outline's passages only (paperless's all mention the invoice)."""
    real = world.provider.embed
    world.provider.embed = lambda texts: real(texts) if all("Invoice" in t for t in texts) else broken(texts)


def previous(world):
    world.store.index["outline"] = [{"id": "old", "chunk": "kept"}]
    world.store.synced["outline"] = "2026-12-16T03:00:00+00:00"


@pytest.mark.parametrize(("break_it", "stage"), [
    (lambda w: setattr(w.outline, "fail_scan", 1), "source"),
    (lambda w: setattr(w.outline, "fail_get", True), "source"),
    (lambda w: w.outline.replace_on_get.update(net={**w.outline.docs["net"], "url": "https://x.example/"}), "source"),
    (lambda w: w.outline.replace_on_get.update(net={**w.outline.docs["net"], "id": "other"}), "source"),
    (lambda w: w.outline.docs.update(dup=w.outline.docs["net"]), "source"),
    (lambda w: outline_embed(w, lambda texts: 1 / 0), "embed"),
    (lambda w: outline_embed(w, lambda texts: [[0.0] * 3] * len(texts)), "embed"),
    (lambda w: outline_embed(w, lambda texts: [[0.5] * 3072]), "embed"),
    (lambda w: outline_embed(w, lambda texts: [[float("nan")] * 3072] * len(texts)), "embed"),
])
def test_a_failing_source_keeps_its_last_snapshot_and_others_still_sync(world, caplog, break_it, stage):
    previous(world)
    break_it(world)
    assert run(world) == sync.EXIT_FAILED
    assert world.store.index["outline"] == [{"id": "old", "chunk": "kept"}]
    assert {r["id"] for r in world.store.index["paperless"]} == {"42"}
    outline = world.events(caplog)[0]
    assert (outline["outcome"], outline["stage"]) == ("failed", stage)
    assert world.events(caplog, "sync")[-1]["outcome"] == "failed"
    assert "canary" not in caplog.text and "Traceback" not in caplog.text


def test_a_store_failure_fails_the_source(world, caplog):
    def broken(source, documents, embed):
        raise RuntimeError("canary store detail")
    world.store.replace = broken
    assert run(world) == sync.EXIT_FAILED
    assert [(e["outcome"], e["stage"]) for e in world.events(caplog)] == [("failed", "store")] * 2


def store_raises_after_reading(world, error, *, published):
    """outline's replace() reads every document, publishes or not, then raises `error`, as Store.replace can."""
    replace = world.store.replace

    def failing(source, documents, embed):
        if source != "outline":
            return replace(source, documents, embed)
        if published:
            replace(source, documents, embed)
        else:
            list(documents)
        raise error
    world.store.replace = failing


def test_a_cleanup_failure_after_publish_has_its_own_stage_and_still_fails_the_run(world, caplog):
    previous(world)
    store_raises_after_reading(world, storage.StoreCleanupError("snapshot published; vector cleanup failed"),
                               published=True)
    assert run(world) == sync.EXIT_FAILED
    assert {r["id"] for r in world.store.index["outline"]} == {"net", "long"}  # the new snapshot is active
    assert {r["id"] for r in world.store.index["paperless"]} == {"42"}
    outline, paperless = world.events(caplog)
    assert set(outline) == {"event", "source", "outcome", "stage", "ms", *sync._counts()}
    assert (outline["outcome"], outline["stage"], outline["documents"]) == ("failed", "cleanup", 2)
    assert paperless["outcome"] == "ok" and "stage" not in paperless
    assert world.events(caplog, "sync") == [{"event": "sync", "outcome": "failed"}]
    assert "snapshot published" not in caplog.text and "Traceback" not in caplog.text


@pytest.mark.parametrize(("error", "published"), [
    pytest.param(storage.StoreError("database error"), False, id="publish-not-committed"),
    pytest.param(storage.StoreError("database error"), True, id="publish-committed-unacknowledged"),
    pytest.param(storage.StoreBusy("source is busy"), False, id="busy"),
    pytest.param(RuntimeError("canary store detail"), True, id="unknown"),
])
def test_any_other_store_failure_stays_generic_whatever_was_committed(world, caplog, error, published):
    previous(world)
    store_raises_after_reading(world, error, published=published)
    assert run(world) == sync.EXIT_FAILED
    outline, paperless = world.events(caplog)
    assert (outline["outcome"], outline["stage"]) == ("failed", "store")
    assert paperless["outcome"] == "ok"
    assert world.events(caplog, "sync") == [{"event": "sync", "outcome": "failed"}]
    assert "canary" not in caplog.text and "database error" not in caplog.text


def test_a_cleanup_error_raised_by_a_source_is_a_source_failure(world, caplog):
    def get(id):
        raise storage.StoreCleanupError("not from the store")
    previous(world)
    world.outline.get = get
    assert run(world) == sync.EXIT_FAILED
    assert world.store.index["outline"] == [{"id": "old", "chunk": "kept"}]
    outline = world.events(caplog)[0]
    assert (outline["outcome"], outline["stage"]) == ("failed", "source")


@pytest.mark.parametrize("where", ["sources", "store"])
def test_a_setup_failure_stops_the_run(world, caplog, where):
    if where == "sources":
        world.deps.sources.adapters.clear()
    else:
        world.store.fail = "open"
    assert run(world) == sync.EXIT_FAILED
    assert world.events(caplog, "sync") == [{"event": "sync", "outcome": "failed", "stage": "setup"}]
    assert world.store.index == {}


@pytest.mark.parametrize(("cap", "value"), [("MAX_DOCUMENTS", 2), ("MAX_PASSAGES", 5)])
def test_a_source_over_a_cap_is_blocked(world, caplog, monkeypatch, cap, value):
    previous(world)
    monkeypatch.setattr(sync, cap, value)
    assert run(world) == sync.EXIT_FAILED
    assert world.store.index["outline"] == [{"id": "old", "chunk": "kept"}]
    assert world.events(caplog)[0]["outcome"] == "blocked"


# -- dry run -----------------------------------------------------------------------

def test_the_dry_run_counts_without_provider_store_or_rechecks(world, capsys):
    def forbidden(*args):
        raise AssertionError("the dry run must not reach this")
    deps = Deps(provider=forbidden, store=forbidden, sources=world.deps.sources, fingerprint=forbidden)
    env = {"KNOWLEDGE_SOURCES": "outline,paperless"}  # no attestation needed: nothing leaves
    assert sync.main(["--dry-run"], env=env, deps=deps) == sync.EXIT_OK
    report = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    passages = 1 + len(prepare(world.outline.docs["long"]).passages)
    assert report[0] == {"source": "outline", "outcome": "ok", "documents": 2, "passages": passages,
                         "chars": sum(len(p) for d in world.outline.docs.values() for p in prepare(d).passages),
                         "batches": 1 + -(-(passages - 1) // 16), "excluded_secret": 1, "excluded_empty": 1,
                         "excluded_too_many_passages": 0}
    assert report[1]["source"] == "paperless" and report[1]["documents"] == 1
    assert world.outline.gets == [] and CANARY not in json.dumps(report)


def test_the_dry_run_needs_sources(world):
    assert sync.main(["--dry-run"], env={}, deps=world.deps) == sync.EXIT_DISABLED


def test_the_dry_run_reports_a_failed_source(world, capsys):
    world.outline.fail_scan = 0
    assert sync.main(["--dry-run"], env=ENV, deps=world.deps) == sync.EXIT_FAILED
    first = json.loads(capsys.readouterr().out.splitlines()[0])
    assert (first["source"], first["outcome"]) == ("outline", "failed")
