"""Settings, read once from the environment at start, and the operation table.

Nothing here is ever taken from a request: budgets, timeouts and the memory
files that admission reads are the operator's, set in the environment.
"""

from __future__ import annotations

import dataclasses
import pathlib
import re
import tempfile
import types
from typing import Mapping

MIB = 1024 * 1024
GIB = 1024 * MIB

# The container the worker is sized for: every profile's budget plus the
# admission overhead fits inside it.
CONTAINER_CPUS = 4
CONTAINER_MEMORY_BYTES = 6 * GIB

# The directory that holds the geometry_worker package. A job's child process
# imports its engine from here. Tests point it at a package copy with
# synthetic engines; it is never read from the environment.
PACKAGE_ROOT = pathlib.Path(__file__).resolve().parent.parent


@dataclasses.dataclass(frozen=True)
class Route:
    engine: str
    profile: str


def _routes(engine: str, profile: str, *names: str) -> dict[str, Route]:
    return {name: Route(engine, profile) for name in names}


# Every operation the worker accepts, the engine module that runs it and the
# resource profile it runs under. Engines are geometry_worker.mesh, .cad and
# .art; the child imports them by these fixed names only.
OPERATIONS: Mapping[str, Route] = types.MappingProxyType(
    {
        **_routes(
            "mesh",
            "mesh",
            "geometry_inspect",
            "geometry_measure",
            "geometry_clearance",
            "geometry_collision",
            "geometry_assembly",
            "geometry_thickness",
            "geometry_printability",
            "geometry_compare",
            "geometry_reference",
        ),
        **_routes(
            "cad",
            "cad",
            "cad_evaluate",
            "cad_import",
            "cad_inspect",
            "cad_parameters",
            "cad_section",
            "cad_export",
        ),
        **_routes("art", "blender", "blender_build", "blender_inspect", "blender_export"),
        **_routes("art", "render", "blender_render", "blender_multiview", "blender_turntable"),
    }
)

ENGINES = ("mesh", "cad", "art")


@dataclasses.dataclass(frozen=True)
class Profile:
    name: str
    cpus: int
    memory_bytes: int
    timeout_seconds: int


DEFAULT_PROFILES: Mapping[str, Profile] = types.MappingProxyType(
    {
        "mesh": Profile("mesh", cpus=2, memory_bytes=2 * GIB, timeout_seconds=120),
        "cad": Profile("cad", cpus=2, memory_bytes=3 * GIB, timeout_seconds=300),
        "blender": Profile("blender", cpus=3, memory_bytes=4 * GIB, timeout_seconds=300),
        "render": Profile("render", cpus=4, memory_bytes=5 * GIB, timeout_seconds=900),
    }
)

MEMORY_MIB_RANGE = (16, 5 * 1024)
TIMEOUT_RANGE = (1, 3600)


class ConfigError(Exception):
    """A setting that cannot be used. Names the variable, never its value."""

    def __init__(self, variable: str, reason: str):
        super().__init__(f"{variable}: {reason}")
        self.variable = variable
        self.reason = reason


def _default_storage() -> pathlib.Path:
    return pathlib.Path(tempfile.gettempdir()) / "geometry-worker"


@dataclasses.dataclass(frozen=True)
class Settings:
    host: str = "0.0.0.0"
    port: int = 8080
    storage_dir: pathlib.Path = dataclasses.field(default_factory=_default_storage)
    result_ttl_seconds: int = 900
    retained_jobs: int = 8
    meminfo_path: pathlib.Path = pathlib.Path("/proc/meminfo")
    cgroup_dir: pathlib.Path = pathlib.Path("/sys/fs/cgroup")
    self_cgroup_path: pathlib.Path = pathlib.Path("/proc/self/cgroup")
    admission_overhead_bytes: int = 256 * MIB
    profiles: Mapping[str, Profile] = dataclasses.field(default_factory=lambda: DEFAULT_PROFILES)
    watch_interval_seconds: float = 0.1
    max_connections: int = 32
    package_root: pathlib.Path = PACKAGE_ROOT

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> "Settings":
        reader = _Reader(environ)
        defaults = cls()
        profiles = {}
        for name, profile in DEFAULT_PROFILES.items():
            prefix = f"GEOMETRY_{name.upper()}"
            memory_mib = reader.integer(f"{prefix}_MEMORY_MIB", profile.memory_bytes // MIB, *MEMORY_MIB_RANGE)
            timeout = reader.integer(f"{prefix}_TIMEOUT_SECONDS", profile.timeout_seconds, *TIMEOUT_RANGE)
            profiles[name] = dataclasses.replace(profile, memory_bytes=memory_mib * MIB, timeout_seconds=timeout)
        return cls(
            host=reader.host("GEOMETRY_HOST", defaults.host),
            port=reader.integer("GEOMETRY_PORT", defaults.port, 0, 65535),
            storage_dir=reader.path("GEOMETRY_STORAGE_DIR", defaults.storage_dir),
            result_ttl_seconds=reader.integer("GEOMETRY_RESULT_TTL_SECONDS", defaults.result_ttl_seconds, 1, 86400),
            retained_jobs=reader.integer("GEOMETRY_RETAINED_JOBS", defaults.retained_jobs, 1, 64),
            meminfo_path=reader.path("GEOMETRY_MEMINFO_PATH", defaults.meminfo_path),
            cgroup_dir=reader.path("GEOMETRY_CGROUP_DIR", defaults.cgroup_dir),
            self_cgroup_path=reader.path("GEOMETRY_SELF_CGROUP_PATH", defaults.self_cgroup_path),
            admission_overhead_bytes=reader.integer(
                "GEOMETRY_ADMISSION_OVERHEAD_MIB", defaults.admission_overhead_bytes // MIB, 0, 2048
            )
            * MIB,
            profiles=types.MappingProxyType(profiles),
        )


class _Reader:
    def __init__(self, environ: Mapping[str, str]):
        self.environ = environ

    def _raw(self, name: str) -> str | None:
        value = self.environ.get(name)
        if value is None:
            return None
        if value == "":
            raise ConfigError(name, "is set but empty")
        return value

    def integer(self, name: str, default: int, low: int, high: int) -> int:
        value = self._raw(name)
        if value is None:
            return default
        if not re.fullmatch(r"[0-9]{1,9}", value):
            raise ConfigError(name, "must be a whole number")
        number = int(value)
        if not low <= number <= high:
            raise ConfigError(name, "is out of range")
        return number

    def path(self, name: str, default: pathlib.Path) -> pathlib.Path:
        value = self._raw(name)
        if value is None:
            return default
        path = pathlib.Path(value)
        if not path.is_absolute():
            raise ConfigError(name, "must be an absolute path")
        return path

    def host(self, name: str, default: str) -> str:
        value = self._raw(name)
        if value is None:
            return default
        if not re.fullmatch(r"[A-Za-z0-9.:\-]{1,253}", value):
            raise ConfigError(name, "must be a host name or an IP address")
        return value
