"""Process groups: measuring a job's memory, killing it whole, reaping orphans.

Each job's child starts a new session, so its process group id is its pid
and every process it starts belongs to that group unless it leaves the
session on purpose.
"""

from __future__ import annotations

import os
import pathlib
import signal
import subprocess
import sys

PS = "/bin/ps"


def parse_stat(data: bytes) -> tuple[str, int, int, int]:
    """(state, ppid, pgrp, rss pages) from the text of /proc/<pid>/stat.

    The command name is in parentheses and may itself hold spaces and
    parentheses, so the fields are counted from the last ')'.
    """
    rest = data[data.rindex(b")") + 2 :].split()
    return rest[0].decode("ascii"), int(rest[1]), int(rest[2]), int(rest[21])


def linux_group_rss(pgid: int, proc_root: pathlib.Path = pathlib.Path("/proc"), page_size: int | None = None) -> int | None:
    """Summed resident memory of a process group from /proc, or None if /proc is unreadable."""
    page = page_size or os.sysconf("SC_PAGE_SIZE")
    try:
        entries = list(os.scandir(proc_root))
    except OSError:
        return None
    total = 0
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            with open(os.path.join(entry.path, "stat"), "rb") as handle:
                _, _, pgrp, rss = parse_stat(handle.read(4096))
        except (OSError, ValueError, IndexError):
            continue  # gone between the listing and the read, or not a process
        if pgrp == pgid:
            total += rss * page
    return total


def parse_ps(output: str, pgid: int) -> int:
    """Summed RSS in bytes for one group from `ps -A -o pgid=,rss=` (KiB per line)."""
    total = 0
    for line in output.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit() and int(parts[0]) == pgid:
            total += int(parts[1]) * 1024
    return total


def group_rss_bytes(pgid: int) -> int | None:
    """Resident memory of a process group in bytes; None when it cannot be measured.

    Linux reads /proc. Elsewhere (a developer's Mac) it asks ps, at a fixed
    path with fixed arguments.
    """
    if sys.platform.startswith("linux"):
        return linux_group_rss(pgid)
    try:
        completed = subprocess.run(
            [PS, "-A", "-o", "pgid=,rss="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return parse_ps(completed.stdout, pgid)


def kill_group(pgid: int) -> None:
    """SIGKILL every process in the group; a group that is already gone is fine."""
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def leader_exited(pid: int) -> bool | None:
    """Whether the group leader has exited, without reaping it.

    While the leader is an unreaped zombie its pid, and so the group id,
    cannot be reused, which makes a following kill_group safe. None where
    the platform has no waitid (macOS): the caller then polls, which reaps.
    """
    if not hasattr(os, "waitid"):
        return None
    try:
        info = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        return True
    return info is not None


def reap_orphans() -> int:
    """Reap exited orphans when this process is the container's init (pid 1).

    Killed grandchildren are re-parented to pid 1; without an init in the
    image they would stay zombies. Call only while no job child is running,
    so that no job's exit status is taken here.
    """
    if os.getpid() != 1:
        return 0
    reaped = 0
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return reaped
        if pid == 0:
            return reaped
        reaped += 1
