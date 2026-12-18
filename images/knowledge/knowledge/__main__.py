"""python -m knowledge: serve the HTTP API on port 8080.

The image runs this by default; the sync job overrides the command with
python -m knowledge.sync. Invalid settings exit 2 with one event that names
no value. The real provider, storage and source modules are imported here,
at startup, and nowhere at import time.
"""
from __future__ import annotations

import os
import sys
from collections.abc import Callable, Mapping

import uvicorn

from knowledge import api, telemetry
from knowledge.config import Settings
from knowledge.deps import Deps, production


def _serve(app) -> None:
    uvicorn.Server(api.server_config(app)).run()


def main(env: Mapping[str, str] | None = None, deps: Deps | None = None,
         serve: Callable[[object], None] = _serve) -> int:
    telemetry.configure()
    try:
        settings = Settings.from_env(os.environ if env is None else env)
        app = api.create_app(settings, deps or production())
    except Exception:
        telemetry.emit("start", outcome="failed", stage="setup")
        return 2
    telemetry.emit("start", outcome="ok")
    serve(app)
    return 0


if __name__ == "__main__":
    sys.exit(main())
