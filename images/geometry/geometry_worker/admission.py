"""Memory admission: refuse a job unless the node and the container both have room.

Read before every job, from two places, and both must leave the job's
profile budget plus the admission overhead:

- MemAvailable in /proc/meminfo (the node's memory: in a container that file
  is usually the host's), and
- the container's cgroup: its limit minus its working set (usage less the
  inactive file cache, which the kernel reclaims first). cgroup v2 first,
  then the v1 layout. A cgroup without a limit leaves meminfo in charge.

Anything that cannot be read or parsed refuses the job (fails closed): on a
machine without these files, such as macOS, the operator points
GEOMETRY_MEMINFO_PATH and GEOMETRY_CGROUP_DIR at fixture files.
"""

from __future__ import annotations

import math
import pathlib

from .config import Settings
from .protocol import ApiError

READ_LIMIT = 64 * 1024
# cgroup v1 reports "no limit" as a page-rounded 2**63 - 1.
V1_UNLIMITED = 1 << 60


def _read(path: pathlib.Path) -> str | None:
    try:
        with open(path, "rb") as handle:
            return handle.read(READ_LIMIT).decode("ascii")
    except (OSError, UnicodeDecodeError):
        return None


def _int(text: str | None) -> int | None:
    if text is None:
        return None
    text = text.strip()
    if not text.isdigit():
        return None
    return int(text)


def _stat_field(text: str | None, field: str) -> int:
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == field and parts[1].isdigit():
            return int(parts[1])
    return 0


def meminfo_available(path: pathlib.Path) -> int | None:
    """MemAvailable in bytes, or None when it cannot be read."""
    text = _read(path)
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0] == "MemAvailable:" and parts[1].isdigit() and parts[2] == "kB":
            return int(parts[1]) * 1024
    return None


def cgroup_headroom(cgroup_dir: pathlib.Path) -> float | None:
    """Bytes the container can still use (math.inf without a limit), or None when unknown."""
    if (cgroup_dir / "memory.max").exists():
        limit_text = _read(cgroup_dir / "memory.max")
        if limit_text is None:
            return None
        current = _int(_read(cgroup_dir / "memory.current"))
        if current is None:
            return None
        if limit_text.strip() == "max":
            return math.inf
        limit = _int(limit_text)
        if limit is None:
            return None
        inactive = _stat_field(_read(cgroup_dir / "memory.stat"), "inactive_file")
        return limit - max(0, current - inactive)
    v1 = cgroup_dir / "memory"
    if (v1 / "memory.limit_in_bytes").exists():
        limit = _int(_read(v1 / "memory.limit_in_bytes"))
        usage = _int(_read(v1 / "memory.usage_in_bytes"))
        if limit is None or usage is None:
            return None
        if limit >= V1_UNLIMITED:
            return math.inf
        inactive = _stat_field(_read(v1 / "memory.stat"), "total_inactive_file")
        return limit - max(0, usage - inactive)
    return None


def check(settings: Settings, budget_bytes: int) -> None:
    """Raise ApiError(503) unless a job with this memory budget may start now."""
    needed = budget_bytes + settings.admission_overhead_bytes
    available = meminfo_available(settings.meminfo_path)
    headroom = cgroup_headroom(settings.cgroup_dir)
    if available is None or headroom is None:
        raise ApiError(503, "memory_unknown")
    if available < needed or headroom < needed:
        raise ApiError(503, "insufficient_memory")
