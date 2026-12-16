"""Shared helpers for the runtime tests (test_runtime_*.py).

Nothing here depends on an engine lane: the engines are replaced by
runtime_fake_engine.py inside a throwaway copy of the package, and memory
admission reads fixture files instead of /proc and the cgroup.
"""

from __future__ import annotations

import base64
import dataclasses
import json
import os
import pathlib
import shutil
import sys
import time

IMAGE_DIR = pathlib.Path(__file__).resolve().parent.parent
PACKAGE_DIR = IMAGE_DIR / "geometry_worker"
FAKE_ENGINE = pathlib.Path(__file__).with_name("runtime_fake_engine.py")
ENGINE_NAMES = ("mesh", "cad", "art")

if str(IMAGE_DIR) not in sys.path:
    sys.path.insert(0, str(IMAGE_DIR))

MIB = 1024 * 1024


def build_package(root: pathlib.Path, engines: tuple[str, ...] = ENGINE_NAMES) -> pathlib.Path:
    """Copy the runtime's own modules to root/geometry_worker and add fake engines.

    The real engine modules (mesh.py, cad.py, art.py and their lane-prefixed
    helpers) are left out on purpose, so these tests never run sibling code.
    Returns root, the directory to put on sys.path.
    """
    package = root / "geometry_worker"
    package.mkdir(parents=True)
    for source in sorted(PACKAGE_DIR.glob("*.py")):
        stem = source.stem
        if stem in ENGINE_NAMES or stem.split("_", 1)[0] in ENGINE_NAMES:
            continue
        shutil.copy2(source, package / source.name)
    for engine in engines:
        shutil.copy2(FAKE_ENGINE, package / f"{engine}.py")
    return root


def write_memory_fixture(
    directory: pathlib.Path,
    *,
    available_mib: int = 8192,
    cgroup_max_mib: int | None = 6144,
    cgroup_current_mib: int = 256,
    inactive_file_mib: int = 0,
) -> tuple[pathlib.Path, pathlib.Path]:
    """Write a fake /proc/meminfo and a fake cgroup v2 directory.

    cgroup_max_mib=None writes "max" (no limit). Returns (meminfo, cgroup dir).
    Calling it again on the same directory rewrites both, which a running
    worker reads on its next admission.
    """
    directory.mkdir(parents=True, exist_ok=True)
    meminfo = directory / "meminfo"
    meminfo.write_text(
        "MemTotal:       16384000 kB\n"
        "MemFree:          512000 kB\n"
        f"MemAvailable:   {available_mib * 1024} kB\n"
        "Buffers:           10000 kB\n"
    )
    cgroup = directory / "cgroup"
    cgroup.mkdir(exist_ok=True)
    limit = "max" if cgroup_max_mib is None else str(cgroup_max_mib * MIB)
    (cgroup / "memory.max").write_text(limit + "\n")
    (cgroup / "memory.current").write_text(f"{cgroup_current_mib * MIB}\n")
    (cgroup / "memory.stat").write_text(
        f"anon 1000\nfile 2000\nactive_file 10\ninactive_file {inactive_file_mib * MIB}\n"
    )
    return meminfo, cgroup


def settings_env(tmp: pathlib.Path, **overrides: str) -> dict[str, str]:
    """The environment a test worker runs with: fixture memory files, its own storage."""
    meminfo, cgroup = write_memory_fixture(tmp / "memory")
    env = {
        "GEOMETRY_HOST": "127.0.0.1",
        "GEOMETRY_PORT": "0",
        "GEOMETRY_STORAGE_DIR": str(tmp / "storage"),
        "GEOMETRY_MEMINFO_PATH": str(meminfo),
        "GEOMETRY_CGROUP_DIR": str(cgroup),
        # Absent on purpose: the worker's own position in the host's cgroups
        # is never mixed into the fixture, on Linux as on macOS.
        "GEOMETRY_SELF_CGROUP_PATH": str(tmp / "memory" / "self-cgroup"),
        "GEOMETRY_MESH_TIMEOUT_SECONDS": "20",
        "GEOMETRY_CAD_TIMEOUT_SECONDS": "20",
        "GEOMETRY_BLENDER_TIMEOUT_SECONDS": "20",
        "GEOMETRY_RENDER_TIMEOUT_SECONDS": "20",
    }
    env.update(overrides)
    return env


def make_settings(tmp: pathlib.Path, package_root: pathlib.Path, **overrides: str):
    from geometry_worker import config

    settings = config.Settings.from_env(settings_env(tmp, **overrides))
    return dataclasses.replace(settings, package_root=package_root)


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def job_body(operation: str, params: dict | None = None, files: dict[str, bytes] | None = None) -> bytes:
    document: dict = {"operation": operation, "params": params or {}}
    document["files"] = {name: b64(data) for name, data in (files or {}).items()}
    return json.dumps(document).encode("utf-8")


def wait_until(predicate, timeout: float = 15.0, interval: float = 0.02, what: str = "condition"):
    """Poll predicate until it returns a truthy value; fail the test at the deadline."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        time.sleep(interval)


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_pid(path: pathlib.Path) -> int | None:
    try:
        return int(path.read_text())
    except (FileNotFoundError, ValueError):
        return None
