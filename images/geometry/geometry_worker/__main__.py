"""python -m geometry_worker: serve until SIGTERM. `--version` prints the version."""

from .server import main

raise SystemExit(main())
