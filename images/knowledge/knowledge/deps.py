"""The service's four collaborators, passed in rather than imported.

The API and the sync job take a Deps; tests build one from in-memory
stand-ins. production() is the only place that imports the real provider,
storage and source modules, and it does so when called, never on import.
"""
from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import httpx


@dataclass(frozen=True)
class Deps:
    provider: Callable[[], Any]                           # Provider(): .embed(), .rerank()
    store: Callable[[], AbstractContextManager[Any]]      # Store(): .setup() .replace() .search() .status()
    sources: Callable[[list[str]], dict[str, Any]]        # sources(names): name -> adapter with .scan(), .get()
    fingerprint: Callable[[dict], str]                    # fingerprint(document): the six adapter fields


def production(*, transport: httpx.BaseTransport | None = None) -> Deps:
    """The real modules. transport, when given, carries every provider and source request.

    The default (None) is httpx's own transport, as in the pods; tests pass
    one that reaches synthetic services on loopback and nothing else.
    """
    from knowledge import provider, sources, storage

    return Deps(provider=partial(provider.Provider, transport=transport), store=storage.Store,
                sources=partial(sources.sources, transport=transport), fingerprint=storage.fingerprint)
