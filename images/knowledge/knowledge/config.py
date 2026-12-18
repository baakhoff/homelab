"""The service's own settings, read from the environment.

Every gate defaults off: no token means the API refuses to start, no
sources means nothing is read or indexed, and anything but the exact word
``true`` in KNOWLEDGE_ZDR_VERIFIED means no text goes to the provider.
Errors name the variable, never its value. The provider, the stores and the
source adapters read their own variables.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

SOURCES = ("outline", "paperless", "karakeep", "vikunja")
_TOKEN = re.compile(r"[A-Za-z0-9]{32,}")
_LIST = re.compile(r"[a-z]+(?:,[a-z]+)*")


class ConfigError(ValueError):
    """A setting is invalid; the message names the variable only."""


@dataclass(frozen=True)
class Settings:
    sources: tuple[str, ...] = ()
    zdr_verified: bool = False
    token: str | None = field(default=None, repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Settings:
        raw = env.get("KNOWLEDGE_SOURCES", "")
        sources: tuple[str, ...] = ()
        if raw:
            names = raw.split(",") if _LIST.fullmatch(raw) else []
            if not names or len(set(names)) != len(names) or not set(names) <= set(SOURCES):
                raise ConfigError(f"KNOWLEDGE_SOURCES must be a comma-separated subset of {','.join(SOURCES)}")
            sources = tuple(names)
        token = env.get("KNOWLEDGE_TOKEN", "") or None
        if token is not None and not (token.isascii() and _TOKEN.fullmatch(token)):
            raise ConfigError("KNOWLEDGE_TOKEN must be at least 32 ASCII letters and digits")
        return cls(sources=sources, zdr_verified=env.get("KNOWLEDGE_ZDR_VERIFIED") == "true", token=token)
