"""A synthetic engine for the runtime tests, standing in for mesh, cad and art.

runtime_support.build_package() copies this file into a throwaway copy of the
geometry_worker package as mesh.py, cad.py and art.py, so the runtime can be
tested on its own: no real engine, no engine dependency. What it does is
chosen by params["mode"]; every mode exists to make one lifecycle path
happen (success, a bad report, a crash, a hang, a memory spike, a child of
its own).
"""

from __future__ import annotations

import hashlib
import os
import pathlib
import signal
import subprocess
import sys
import time

WATCHED_ENV = (
    "GEOMETRY_JOB_CPUS",
    "GEOMETRY_JOB_MEMORY_BYTES",
    "GEOMETRY_JOB_TIMEOUT_SECONDS",
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "HOME",
    "TMPDIR",
    "TZ",
)


def _write_pid(params: dict, name: str, pid: int) -> None:
    pid_dir = params.get("pid_dir")
    if pid_dir:
        path = pathlib.Path(pid_dir) / name
        tmp = path.with_suffix(".tmp")
        tmp.write_text(str(pid))
        os.replace(tmp, path)


def _spawn_grandchild(params: dict) -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", "import time\nwhile True: time.sleep(1)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _write_pid(params, "grandchild.pid", child.pid)


def run(operation: str, params: dict, inputs: dict, out_dir: pathlib.Path) -> object:
    # Returns object rather than dict: some modes return a wrong type on purpose.
    mode = params.get("mode", "echo")
    if mode == "echo":
        start_entries = sorted(os.listdir(out_dir))
        report = {
            "operation": operation,
            "engine": __name__.rsplit(".", 1)[-1],
            "params": params,
            "inputs": [
                {
                    "name": name,
                    "path_name": path.name,
                    "size": path.stat().st_size,
                    "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "writable": os.access(path, os.W_OK),
                }
                for name, path in inputs.items()
            ],
            "out_dir_entries_at_start": start_entries,
            "out_dir_is_dir": out_dir.is_dir(),
            "cwd": os.getcwd(),
            "env_keys": sorted(os.environ),
            "env": {key: os.environ.get(key) for key in WATCHED_ENV},
            "isolated_flag": sys.flags.isolated,
            "process_group_leader": os.getpgrp() == os.getpid(),
            "session_leader": os.getsid(0) == os.getpid(),
        }
        for name, spec in params.get("outputs", {}).items():
            if "text" in spec:
                (out_dir / name).write_text(spec["text"])
            else:
                with open(out_dir / name, "wb") as handle:
                    handle.write(bytes([spec.get("byte", 7)]) * spec["size"])
        return report
    if mode == "sleep":
        _write_pid(params, "child.pid", os.getpid())
        if params.get("grandchild"):
            _spawn_grandchild(params)
        time.sleep(params.get("seconds", 60))
        return {"slept": True}
    if mode == "raise_value":
        raise ValueError("synthetic bad input /secret/path")
    if mode == "raise_runtime":
        raise RuntimeError("synthetic failure")
    if mode == "exit":
        os._exit(params.get("code", 3))
    if mode == "self_kill":
        os.kill(os.getpid(), signal.SIGKILL)
    if mode == "nan_report":
        return {"value": float("nan")}
    if mode == "list_report":
        return [1, 2, 3]
    if mode == "big_report":
        return {"blob": "a" * (params["size"])}
    if mode == "tuple_report":
        return {"pair": (1, 2)}
    if mode == "symlink_output":
        os.symlink("/etc/hosts", out_dir / "link.stl")
        return {}
    if mode == "subdir_output":
        (out_dir / "nested").mkdir()
        return {}
    if mode == "named_output":
        (out_dir / params["name"]).write_text("x")
        return {}
    if mode == "hardlink_output":
        (out_dir / "a.stl").write_text("x")
        os.link(out_dir / "a.stl", out_dir / "b.stl")
        return {}
    if mode == "many_outputs":
        for index in range(params["count"]):
            (out_dir / f"part-{index:03d}.stl").write_text("x")
        return {}
    if mode == "alloc":
        _write_pid(params, "child.pid", os.getpid())
        held = []
        chunk = 16 * 1024 * 1024
        for _ in range(params.get("max_mib", 768) // 16):
            held.append(b"\x01" * chunk)
            time.sleep(0.02)
        time.sleep(params.get("hold_seconds", 30))
        return {"held_mib": len(held) * 16}
    raise LookupError(mode)
