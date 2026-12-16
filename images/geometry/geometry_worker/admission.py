"""Memory admission: refuse a job unless the node and the container both have room.

Read before every job, from two places, and both must leave the job's
profile budget plus the admission overhead:

- MemAvailable in /proc/meminfo (the node's memory: in a container that file
  is usually the host's), and
- the worker's cgroup: its limit minus its working set (usage less the
  inactive file cache, which the kernel reclaims first), and the same for
  every ancestor visible under the cgroup mount, the tightest one binding.
  cgroup v2 first, then the v1 layout. Levels without a limit leave the
  others (and meminfo) in charge.

The worker's place under the mount comes from /proc/self/cgroup; inside a
cgroup namespace it is "/", the mount itself. The walk up stops at the
mount point, so nothing above the cgroup filesystem is read, and ancestors
outside the namespace are not visible (the container's own limit is then
the tightest one seen).

Anything that cannot be read or parsed refuses the job (fails closed): on a
machine without these files, such as macOS, the operator points
GEOMETRY_MEMINFO_PATH and GEOMETRY_CGROUP_DIR at fixture files.
"""

from __future__ import annotations

import math
import os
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


def _position(self_cgroup: pathlib.Path | None, v2: bool) -> list[str] | None:
    """The worker's cgroup below the mount, as path parts, from /proc/self/cgroup.

    [] means the mount itself: no such file (macOS, a fixture), no line for
    this hierarchy, or the namespace root "/". None means the position cannot
    be trusted (unreadable, relative, or above the namespace root), which
    fails closed.
    """
    if self_cgroup is None:
        return []
    try:
        with open(self_cgroup, "rb") as handle:
            text = handle.read(READ_LIMIT).decode("utf-8")
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError):
        return None
    for line in text.splitlines():
        parts = line.split(":", 2)
        if len(parts) != 3:
            continue
        hierarchy, controllers, path = parts
        if v2 and not (hierarchy == "0" and controllers == ""):
            continue
        if not v2 and "memory" not in controllers.split(","):
            continue
        if not path.startswith("/"):
            return None
        names = path[1:].split("/") if path != "/" else []
        if any(name in ("", ".", "..") for name in names):
            return None
        return names
    return []


def _is_level(directory: pathlib.Path, v2: bool) -> bool:
    if v2:
        return (directory / "cgroup.controllers").exists() or (directory / "memory.max").exists()
    return (directory / "memory.limit_in_bytes").exists()


def _levels(start: pathlib.Path, v2: bool) -> list[pathlib.Path]:
    """start and its ancestors, up to the cgroup mount point and never past it.

    The walk also ends at the first directory that is not a cgroup level, so
    with fixture files it stays inside the fixture.
    """
    levels = []
    current = start
    while _is_level(current, v2):
        levels.append(current)
        if os.path.ismount(current) or current.parent == current:
            break
        current = current.parent
    return levels


def _room(level: pathlib.Path, v2: bool) -> tuple[bool, float] | None:
    """(accounted, bytes left) for one level; None when its files cannot be read.

    A v2 level without memory.max (the root, or memory not enabled there)
    has no limit of its own and is not accounted.
    """
    if v2:
        if not (level / "memory.max").exists():
            return False, math.inf
        limit_text = _read(level / "memory.max")
        current = _int(_read(level / "memory.current"))
        if limit_text is None or current is None:
            return None
        if limit_text.strip() == "max":
            return True, math.inf
        limit = _int(limit_text)
        if limit is None:
            return None
        inactive = _stat_field(_read(level / "memory.stat"), "inactive_file")
        return True, limit - max(0, current - inactive)
    limit = _int(_read(level / "memory.limit_in_bytes"))
    usage = _int(_read(level / "memory.usage_in_bytes"))
    if limit is None or usage is None:
        return None
    if limit >= V1_UNLIMITED:
        return True, math.inf
    inactive = _stat_field(_read(level / "memory.stat"), "total_inactive_file")
    return True, limit - max(0, usage - inactive)


def cgroup_headroom(cgroup_dir: pathlib.Path, self_cgroup: pathlib.Path | None = None) -> float | None:
    """Bytes the worker's cgroup can still use (math.inf without a limit), or None when unknown.

    The tightest of the worker's cgroup and every ancestor visible under the
    mount: a parent's limit binds an unlimited child. cgroup_dir is the v2
    mount or a v1 mount holding memory/, or else the worker's own cgroup
    directory (v2, or v1 in the memory hierarchy: one holding
    memory.limit_in_bytes); self_cgroup, read like /proc/self/cgroup, places
    the worker below it.
    """
    if (cgroup_dir / "memory.max").exists() or (cgroup_dir / "cgroup.controllers").exists():
        mount, v2 = cgroup_dir, True
    elif (cgroup_dir / "memory.limit_in_bytes").exists():
        mount, v2 = cgroup_dir, False  # a v1 memory cgroup itself, not a mount holding memory/
    elif (cgroup_dir / "memory" / "memory.limit_in_bytes").exists():
        mount, v2 = cgroup_dir / "memory", False
    else:
        return None
    names = _position(self_cgroup, v2)
    if names is None:
        return None
    start = mount.joinpath(*names)
    if not start.is_dir():
        # Not under this mount: a fixture, or a mount of the worker's own
        # cgroup without a cgroup namespace. The mount is the worker's level.
        start = mount
    headroom = math.inf
    accounted = False
    for level in _levels(start, v2):
        room = _room(level, v2)
        if room is None:
            return None
        accounted = accounted or room[0]
        headroom = min(headroom, room[1])
    return headroom if accounted else None


def check(settings: Settings, budget_bytes: int) -> None:
    """Raise ApiError(503) unless a job with this memory budget may start now."""
    needed = budget_bytes + settings.admission_overhead_bytes
    available = meminfo_available(settings.meminfo_path)
    headroom = cgroup_headroom(settings.cgroup_dir, settings.self_cgroup_path)
    if available is None or headroom is None:
        raise ApiError(503, "memory_unknown")
    if available < needed or headroom < needed:
        raise ApiError(503, "insufficient_memory")
