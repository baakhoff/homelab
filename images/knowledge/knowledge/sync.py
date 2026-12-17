"""python -m knowledge.sync: rebuild each enabled source's index snapshot.

For every enabled source: scan the full inventory, re-read each record live
(a record revoked since the scan is skipped, a changed one is taken as it
is now), apply the exclusion rules, cut passages, and hand the documents to
the store, which embeds them and publishes the snapshot only when complete.
A source that fails or exceeds a cap keeps its last good snapshot; the
others still sync. Both gates (KNOWLEDGE_SOURCES and the exact
KNOWLEDGE_ZDR_VERIFIED=true) must be open or nothing is read.

--dry-run scans the sources and prints per-source volumes as JSON lines:
no rechecks, no provider calls, no store access, no attestation needed.

Exit status: 0 every source synced, 1 a source or the setup failed,
2 invalid settings or arguments, 3 disabled by a gate.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from collections.abc import Iterator, Mapping

from knowledge import telemetry
from knowledge.config import ConfigError, Settings
from knowledge.deps import Deps, production
from knowledge.passages import ContractError, check_document, prepare

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_DISABLED = 0, 1, 2, 3
MAX_DOCUMENTS = 20_000     # records scanned per source and run
MAX_PASSAGES = 100_000     # passages embedded per source and run
DIMENSION, BATCH = 3072, 16


class Blocked(Exception):
    """A source exceeded a cap."""


def _counts() -> dict[str, int]:
    return dict.fromkeys(("documents", "passages", "chars", "batches", "revoked", "excluded_secret",
                          "excluded_empty", "excluded_too_many_passages"), 0)


def records(adapter, name: str, counts: dict[str, int], *, recheck: bool) -> Iterator[tuple[dict, list[str]]]:
    """(document, passages) for every indexable record, within the caps."""
    seen: set[str] = set()
    for scanned in adapter.scan():
        if len(seen) >= MAX_DOCUMENTS:
            raise Blocked
        check_document(scanned, name)
        if scanned["id"] in seen:
            raise ContractError("duplicate document")
        seen.add(scanned["id"])
        doc = scanned
        if recheck:
            doc = adapter.get(scanned["id"])
            if doc is None:
                counts["revoked"] += 1
                continue
            check_document(doc, name)
            if doc["id"] != scanned["id"]:
                raise ContractError("document identity")
        prepared = prepare(doc)
        if prepared.reason:
            counts["excluded_" + prepared.reason] += 1
            continue
        counts["documents"] += 1
        counts["passages"] += len(prepared.passages)
        counts["chars"] += sum(len(p) for p in prepared.passages)
        if counts["passages"] > MAX_PASSAGES:
            raise Blocked
        yield doc, prepared.passages


def _real(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _cleanup_only(error: Exception) -> bool:
    """True only when the store acknowledged the new snapshot and then failed to delete older vectors.

    Every other store failure, including a publish whose commit is unknown, stays stage "store".
    """
    from knowledge.storage import StoreCleanupError  # loaded already when the real store raised it

    return isinstance(error, StoreCleanupError)


def sync_source(name: str, adapter, store, provider) -> bool:
    counts, state, started = _counts(), {"outcome": "failed", "stage": "store"}, time.monotonic()

    def documents():
        try:
            for doc, passages in records(adapter, name, counts, recheck=True):
                yield {**doc, "chunks": passages}
        except Blocked:
            state.update(outcome="blocked", stage="scan")
            raise
        except Exception:
            state["stage"] = "source"
            raise

    def embed(texts):
        try:
            vectors = provider.embed(texts)
        except Exception:
            state["stage"] = "embed"
            raise RuntimeError("embedding failed") from None
        if not (isinstance(vectors, list) and len(vectors) == len(texts) and all(
                isinstance(v, list) and len(v) == DIMENSION and all(_real(x) for x in v) for v in vectors)):
            state["stage"] = "embed"
            raise RuntimeError("embedding outside its contract")
        counts["batches"] += 1
        return vectors

    try:
        store.replace(name, documents(), embed)
    except Exception as error:
        if state["stage"] == "store" and _cleanup_only(error):
            state["stage"] = "cleanup"
        stage = {"stage": state["stage"]} if state["outcome"] == "failed" else {}
        telemetry.emit("sync_source", source=name, outcome=state["outcome"], **stage, **counts,
                       ms=int((time.monotonic() - started) * 1000))
        return False
    telemetry.emit("sync_source", source=name, outcome="ok", **counts, ms=int((time.monotonic() - started) * 1000))
    return True


def sync(settings: Settings, deps: Deps) -> int:
    try:
        adapters = deps.sources(list(settings.sources))
        provider = deps.provider()
        with deps.store() as store:
            store.setup()
            results = [sync_source(name, adapters[name], store, provider) for name in settings.sources]
    except Exception:
        telemetry.emit("sync", outcome="failed", stage="setup")
        return EXIT_FAILED
    telemetry.emit("sync", outcome="ok" if all(results) else "failed")
    return EXIT_OK if all(results) else EXIT_FAILED


def dry_run(settings: Settings, deps: Deps, out=None) -> int:
    out = out or sys.stdout
    try:
        adapters = deps.sources(list(settings.sources))
    except Exception:
        telemetry.emit("sync", outcome="failed", stage="setup")
        return EXIT_FAILED
    failed = False
    for name in settings.sources:
        counts, outcome = _counts(), "ok"
        try:
            for _, passages in records(adapters[name], name, counts, recheck=False):
                counts["batches"] += -(-len(passages) // BATCH)
        except Blocked:
            outcome = "blocked"
        except Exception:
            outcome = "failed"
        failed |= outcome != "ok"
        del counts["revoked"]
        print(json.dumps({"source": name, "outcome": outcome, **counts}), file=out, flush=True)
    return EXIT_FAILED if failed else EXIT_OK


def main(argv: list[str] | None = None, env: Mapping[str, str] | None = None, deps: Deps | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m knowledge.sync",
                                     description="Rebuild the knowledge index of every enabled source.")
    parser.add_argument("--dry-run", action="store_true",
                        help="only scan and print per-source volumes; no provider, no store")
    args = parser.parse_args(argv)
    telemetry.configure()
    try:
        settings = Settings.from_env(os.environ if env is None else env)
    except ConfigError:
        telemetry.emit("sync", outcome="failed", stage="setup")
        return EXIT_USAGE
    if not settings.sources or not (args.dry_run or settings.zdr_verified):
        telemetry.emit("sync", outcome="disabled")
        return EXIT_DISABLED
    try:
        deps = deps or production()
    except Exception:
        telemetry.emit("sync", outcome="failed", stage="setup")
        return EXIT_FAILED
    return dry_run(settings, deps) if args.dry_run else sync(settings, deps)


if __name__ == "__main__":
    raise SystemExit(main())
