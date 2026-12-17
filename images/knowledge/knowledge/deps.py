"""The service's four collaborators, passed in rather than imported.

The API and the sync job take a Deps; tests build one from in-memory
stand-ins. production() is the only place that imports the real provider,
storage and source modules, and it does so when called, never on import.
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Deps:
    provider: Callable[[], Any]                           # Provider(): .embed(), .rerank()
    store: Callable[[], AbstractContextManager[Any]]      # Store(): .setup() .replace() .search() .status()
    sources: Callable[[list[str]], dict[str, Any]]        # sources(names): name -> adapter with .scan(), .get()
    fingerprint: Callable[[dict], str]                    # fingerprint(document): the six adapter fields


def production() -> Deps:
    from knowledge import provider, sources, storage

    return Deps(provider=provider.Provider, store=storage.Store, sources=sources.sources,
                fingerprint=storage.fingerprint)
