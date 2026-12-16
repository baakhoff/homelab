"""Settings, memory admission and process-group accounting, without a worker running."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

import runtime_support as rs
from geometry_worker import admission, config, process
from geometry_worker.protocol import ApiError

MIB = rs.MIB
GIB = 1024 * MIB


# --- settings ---------------------------------------------------------------


def test_default_settings_are_the_documented_ones():
    settings = config.Settings.from_env({})
    assert settings.host == "0.0.0.0"
    assert settings.port == 8080
    assert settings.result_ttl_seconds == 900
    assert settings.retained_jobs == 8
    assert str(settings.meminfo_path) == "/proc/meminfo"
    assert str(settings.cgroup_dir) == "/sys/fs/cgroup"
    assert settings.admission_overhead_bytes == 256 * MIB
    profiles = settings.profiles
    assert (profiles["mesh"].cpus, profiles["mesh"].memory_bytes) == (2, 2 * GIB)
    assert (profiles["cad"].cpus, profiles["cad"].memory_bytes) == (2, 3 * GIB)
    assert (profiles["blender"].cpus, profiles["blender"].memory_bytes) == (3, 4 * GIB)
    assert (profiles["render"].cpus, profiles["render"].memory_bytes) == (4, 5 * GIB)
    assert [profiles[name].timeout_seconds for name in ("mesh", "cad", "blender", "render")] == [120, 300, 300, 900]
    assert settings.package_root == rs.IMAGE_DIR


def test_every_profile_fits_the_container():
    settings = config.Settings.from_env({})
    for profile in settings.profiles.values():
        assert profile.cpus <= config.CONTAINER_CPUS == 4
        assert profile.memory_bytes + settings.admission_overhead_bytes <= config.CONTAINER_MEMORY_BYTES == 6 * GIB


def test_overrides_are_read_and_bounded(tmp_path):
    settings = config.Settings.from_env(
        {
            "GEOMETRY_HOST": "127.0.0.1",
            "GEOMETRY_PORT": "0",
            "GEOMETRY_STORAGE_DIR": str(tmp_path),
            "GEOMETRY_RESULT_TTL_SECONDS": "5",
            "GEOMETRY_RETAINED_JOBS": "2",
            "GEOMETRY_MESH_MEMORY_MIB": "64",
            "GEOMETRY_RENDER_TIMEOUT_SECONDS": "1",
            "GEOMETRY_ADMISSION_OVERHEAD_MIB": "0",
        }
    )
    assert settings.storage_dir == tmp_path
    assert settings.result_ttl_seconds == 5
    assert settings.retained_jobs == 2
    assert settings.profiles["mesh"].memory_bytes == 64 * MIB
    assert settings.profiles["render"].timeout_seconds == 1
    assert settings.admission_overhead_bytes == 0


@pytest.mark.parametrize(
    "variable, value",
    [
        ("GEOMETRY_PORT", "http"),
        ("GEOMETRY_PORT", "70000"),
        ("GEOMETRY_RESULT_TTL_SECONDS", "0"),
        ("GEOMETRY_RETAINED_JOBS", "1000"),
        ("GEOMETRY_MESH_MEMORY_MIB", "6144"),
        ("GEOMETRY_CAD_TIMEOUT_SECONDS", "-1"),
        ("GEOMETRY_BLENDER_TIMEOUT_SECONDS", "1.5"),
        ("GEOMETRY_STORAGE_DIR", "relative/path"),
        ("GEOMETRY_ADMISSION_OVERHEAD_MIB", "99999"),
        ("GEOMETRY_HOST", ""),
    ],
)
def test_bad_settings_name_the_variable_not_the_value(variable, value):
    with pytest.raises(config.ConfigError) as caught:
        config.Settings.from_env({variable: value})
    assert caught.value.variable == variable
    if value:
        assert value not in str(caught.value)


# --- admission ----------------------------------------------------------------


def settings_with(tmp_path, **memory):
    meminfo, cgroup = rs.write_memory_fixture(tmp_path / "memory", **memory)
    return config.Settings.from_env(
        {
            "GEOMETRY_MEMINFO_PATH": str(meminfo),
            "GEOMETRY_CGROUP_DIR": str(cgroup),
            "GEOMETRY_ADMISSION_OVERHEAD_MIB": "256",
        }
    )


def refused(settings, budget) -> str:
    with pytest.raises(ApiError) as caught:
        admission.check(settings, budget)
    assert caught.value.status == 503
    return caught.value.code


def test_admits_with_headroom(tmp_path):
    settings = settings_with(tmp_path, available_mib=8192, cgroup_max_mib=6144, cgroup_current_mib=300)
    admission.check(settings, 5 * GIB)


def test_low_meminfo_is_refused(tmp_path):
    settings = settings_with(tmp_path, available_mib=2048, cgroup_max_mib=None)
    assert refused(settings, 2 * GIB) == "insufficient_memory"


def test_low_cgroup_headroom_is_refused(tmp_path):
    settings = settings_with(tmp_path, available_mib=65536, cgroup_max_mib=6144, cgroup_current_mib=1024)
    # 6144 - 1024 = 5120 MiB of headroom; 5 GiB plus the 256 MiB overhead does not fit.
    assert refused(settings, 5 * GIB) == "insufficient_memory"
    admission.check(settings, 4 * GIB)


def test_inactive_file_cache_counts_as_headroom(tmp_path):
    settings = settings_with(
        tmp_path, available_mib=65536, cgroup_max_mib=6144, cgroup_current_mib=3072, inactive_file_mib=2048
    )
    # Working set 1024 MiB: 5120 MiB of headroom, enough for 4 GiB + 256 MiB.
    admission.check(settings, 4 * GIB)


def test_boundary_is_exact(tmp_path):
    settings = settings_with(tmp_path, available_mib=2048 + 256, cgroup_max_mib=None)
    admission.check(settings, 2 * GIB)
    assert refused(settings, 2 * GIB + 1) == "insufficient_memory"


def test_unlimited_cgroup_leaves_meminfo_in_charge(tmp_path):
    settings = settings_with(tmp_path, available_mib=65536, cgroup_max_mib=None, cgroup_current_mib=60000)
    admission.check(settings, 5 * GIB)


def test_missing_meminfo_fails_closed(tmp_path):
    settings = settings_with(tmp_path)
    settings.meminfo_path.unlink()
    assert refused(settings, MIB) == "memory_unknown"


def test_garbage_meminfo_fails_closed(tmp_path):
    settings = settings_with(tmp_path)
    settings.meminfo_path.write_text("MemTotal: lots\nMemAvailable: plenty kB\n")
    assert refused(settings, MIB) == "memory_unknown"


def test_meminfo_without_available_fails_closed(tmp_path):
    settings = settings_with(tmp_path)
    settings.meminfo_path.write_text("MemTotal:       16384000 kB\nMemFree:  100 kB\n")
    assert refused(settings, MIB) == "memory_unknown"


def test_missing_cgroup_fails_closed(tmp_path):
    settings = settings_with(tmp_path)
    for name in ("memory.max", "memory.current", "memory.stat"):
        (settings.cgroup_dir / name).unlink()
    assert refused(settings, MIB) == "memory_unknown"


def test_garbage_cgroup_fails_closed(tmp_path):
    settings = settings_with(tmp_path)
    (settings.cgroup_dir / "memory.current").write_text("unknown\n")
    assert refused(settings, MIB) == "memory_unknown"


def test_cgroup_v1_layout(tmp_path):
    meminfo, _ = rs.write_memory_fixture(tmp_path / "memory", available_mib=65536)
    v1 = tmp_path / "v1"
    (v1 / "memory").mkdir(parents=True)
    (v1 / "memory" / "memory.limit_in_bytes").write_text(f"{6 * GIB}\n")
    (v1 / "memory" / "memory.usage_in_bytes").write_text(f"{2 * GIB}\n")
    (v1 / "memory" / "memory.stat").write_text(f"cache 1\ntotal_inactive_file {1 * GIB}\n")
    settings = config.Settings.from_env({"GEOMETRY_MEMINFO_PATH": str(meminfo), "GEOMETRY_CGROUP_DIR": str(v1)})
    admission.check(settings, 4 * GIB)  # headroom 6 - (2 - 1) = 5 GiB
    assert refused(settings, 5 * GIB) == "insufficient_memory"
    (v1 / "memory" / "memory.limit_in_bytes").write_text("9223372036854771712\n")
    admission.check(settings, 5 * GIB)


# --- process-group memory -------------------------------------------------------


def write_stat(proc_root, pid, comm, ppid, pgrp, rss_pages, state="S"):
    directory = proc_root / str(pid)
    directory.mkdir()
    # Fields after comm: state ppid pgrp session tty tpgid flags minflt cminflt
    # majflt cmajflt utime stime cutime cstime priority nice threads itreal
    # starttime vsize rss ...
    rest = [state, ppid, pgrp, pgrp, 0, -1, 0, 0, 0, 0, 0, 1, 1, 0, 0, 20, 0, 1, 0, 100, 4096, rss_pages, 0]
    (directory / "stat").write_text(f"{pid} ({comm}) " + " ".join(str(v) for v in rest) + "\n")


def test_linux_group_rss_sums_only_the_group(tmp_path):
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    write_stat(proc_root, 1, "python", 0, 1, 1000)
    write_stat(proc_root, 200, "python", 1, 200, 10)
    write_stat(proc_root, 201, "a b) (c", 200, 200, 20)  # a comm with spaces and parentheses
    write_stat(proc_root, 202, "blender", 201, 200, 30, state="Z")
    write_stat(proc_root, 300, "other", 1, 300, 999)
    (proc_root / "self").mkdir()
    (proc_root / "meminfo").write_text("x")
    (proc_root / "400").mkdir()  # a process that exited while being read: no stat file
    assert process.linux_group_rss(200, proc_root, page_size=4096) == (10 + 20 + 30) * 4096
    assert process.linux_group_rss(999, proc_root, page_size=4096) == 0
    assert process.linux_group_rss(200, tmp_path / "missing", page_size=4096) is None


def test_ps_output_parsing():
    output = "  PGID   RSS\n  200  1024\n  200   512\n  300  9999\n  bad line\n"
    assert process.parse_ps(output, 200) == (1024 + 512) * 1024
    assert process.parse_ps(output, 404) == 0
    assert process.parse_ps("", 200) == 0


def test_live_group_rss_sees_a_real_allocation():
    code = "import sys, time\nblock = b'\\x01' * (96 * 1024 * 1024)\nprint('ready', flush=True)\nsys.stdin.read()\n"
    child = subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        assert child.stdout.readline().strip() == b"ready"
        rss = process.group_rss_bytes(child.pid)
        assert rss is not None
        assert rss >= 96 * MIB
        assert process.group_rss_bytes(os.getpgrp()) is not None
    finally:
        child.stdin.close()
        child.wait(timeout=10)
