"""The job lifecycle, in process: a real Supervisor running real child processes.

The engines are runtime_fake_engine.py in a throwaway package copy, so every
path (success, each failure, timeout, cancel, memory, retention) is driven by
a real subprocess without any engine lane's code.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import os
import pathlib
import stat
import sys
import threading
from unittest import mock

import pytest

import runtime_support as rs
from geometry_worker import config, process, protocol, supervisor
from geometry_worker.protocol import ApiError

MIB = rs.MIB


@pytest.fixture(scope="module")
def package_root(tmp_path_factory):
    return rs.build_package(tmp_path_factory.mktemp("package"))


class Events:
    def __init__(self):
        self.items: list[tuple[str, dict]] = []
        self.lock = threading.Lock()

    def __call__(self, event: str, **fields):
        with self.lock:
            self.items.append((event, fields))

    def named(self, event: str) -> list[dict]:
        with self.lock:
            return [fields for name, fields in self.items if name == event]


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def make(tmp_path, package_root):
    made: list[supervisor.Supervisor] = []

    def factory(clock=None, package=None, **env):
        settings = rs.make_settings(tmp_path, package or package_root, **env)
        events = Events()
        kwargs = {"log": events}
        if clock is not None:
            kwargs["clock"] = clock
        instance = supervisor.Supervisor(settings, **kwargs)
        instance.events = events
        made.append(instance)
        return instance

    yield factory
    for instance in made:
        instance.close()


def request(operation="geometry_inspect", params=None, files=None) -> protocol.JobRequest:
    return protocol.parse_job_request(rs.job_body(operation, params, files))


def run_to_end(sup, operation="geometry_inspect", params=None, files=None, timeout=20) -> dict:
    info = sup.submit(request(operation, params, files))
    assert info["state"] == "running"
    return sup.wait(info["id"], timeout=timeout)


def result_document(sup, job_id) -> dict:
    with sup.result(job_id) as view:
        body = b"".join(view.chunks())
        assert len(body) == view.length
    return json.loads(body)


def job_dir(sup, job_id) -> pathlib.Path:
    return sup.run_dir / "jobs" / job_id


# --- success ------------------------------------------------------------------


def test_success_runs_the_engine_in_its_own_process_and_directory(make):
    sup = make()
    files = {"b-second.stl": b"solid b\n", "a-first.stl": b"\x00" * 1000, "empty.obj": b""}
    outputs = {"result.stl": {"text": "solid out\n"}, "big.bin": {"size": 300001, "byte": 255}}
    info = sup.submit(request("geometry_compare", {"mode": "echo", "outputs": outputs, "k": [1.5]}, files))
    assert set(info) == {"id", "state", "operation"}
    assert len(info["id"]) == 32 and all(c in "0123456789abcdef" for c in info["id"])
    assert info["operation"] == "geometry_compare"
    final = sup.wait(info["id"], timeout=20)
    assert final == {"id": info["id"], "state": "succeeded", "operation": "geometry_compare"}

    document = result_document(sup, info["id"])
    report = document["report"]
    assert report["operation"] == "geometry_compare"
    assert report["engine"] == "mesh"
    assert report["params"] == {"mode": "echo", "outputs": outputs, "k": [1.5]}
    assert [i["name"] for i in report["inputs"]] == ["b-second.stl", "a-first.stl", "empty.obj"]
    assert [i["path_name"] for i in report["inputs"]] == ["b-second.stl", "a-first.stl", "empty.obj"]
    for item in report["inputs"]:
        assert item["sha256"] == hashlib.sha256(files[item["name"]]).hexdigest()
        assert item["writable"] is False
    assert report["out_dir_entries_at_start"] == []
    assert report["isolated_flag"] == 1
    assert report["process_group_leader"] is True
    assert report["session_leader"] is True
    work = pathlib.Path(report["cwd"])
    assert work.name == "work" and work.parent.name == info["id"]
    assert report["env"]["HOME"] == str(work)
    assert pathlib.Path(report["env"]["TMPDIR"]).parent == work
    assert report["env"]["TZ"] == "UTC"

    assert set(document) == {"id", "state", "operation", "report", "files"}
    assert list(document["files"]) == ["big.bin", "result.stl"]
    assert base64.b64decode(document["files"]["result.stl"]) == b"solid out\n"
    assert base64.b64decode(document["files"]["big.bin"]) == b"\xff" * 300001


def test_profile_budgets_reach_the_child(make):
    sup = make(GEOMETRY_RENDER_TIMEOUT_SECONDS="17")
    final = run_to_end(sup, "blender_render", {"mode": "echo"})
    assert final["state"] == "succeeded"
    env = result_document(sup, final["id"])["report"]["env"]
    assert env["GEOMETRY_JOB_CPUS"] == env["OMP_NUM_THREADS"] == env["OPENBLAS_NUM_THREADS"] == "4"
    assert env["MKL_NUM_THREADS"] == "4"
    assert env["GEOMETRY_JOB_MEMORY_BYTES"] == str(5 * 1024 * MIB)
    assert env["GEOMETRY_JOB_TIMEOUT_SECONDS"] == "17"
    final = run_to_end(sup, "cad_export", {"mode": "echo"})
    report = result_document(sup, final["id"])["report"]
    assert report["engine"] == "cad"
    assert report["env"]["GEOMETRY_JOB_CPUS"] == "2"
    assert report["env"]["GEOMETRY_JOB_MEMORY_BYTES"] == str(3 * 1024 * MIB)


def test_child_environment_is_scrubbed(make, monkeypatch):
    monkeypatch.setenv("GEOMETRY_TEST_PRIVATE", "private-env-marker")
    monkeypatch.setenv("UNRELATED_SERVICE_VAR", "unrelated-value")
    monkeypatch.setenv("PYTHONPATH", "/somewhere/else")
    sup = make()
    final = run_to_end(sup, "blender_build", {"mode": "echo"})
    report = result_document(sup, final["id"])["report"]
    assert report["engine"] == "art"
    keys = set(report["env_keys"])
    assert "GEOMETRY_TEST_PRIVATE" not in keys
    assert "UNRELATED_SERVICE_VAR" not in keys
    assert "PYTHONPATH" not in keys
    extra = keys - set(supervisor.CHILD_ENV_KEYS)
    # macOS adds its text-encoding variable to every process; nothing else may appear.
    assert extra <= {"__CF_USER_TEXT_ENCODING"}


def test_only_outputs_survive_on_disk(make):
    sup = make()
    final = run_to_end(sup, params={"mode": "echo", "outputs": {"a.stl": {"text": "x"}}}, files={"in.stl": b"y"})
    directory = job_dir(sup, final["id"])
    assert sorted(p.name for p in directory.iterdir()) == ["out"]
    output = directory / "out" / "a.stl"
    assert stat.S_IMODE(output.stat().st_mode) == 0o400
    failed = run_to_end(sup, params={"mode": "raise_runtime"}, files={"in.stl": b"y"})
    assert failed["state"] == "failed"
    assert not job_dir(sup, failed["id"]).exists()


def test_jobs_directory_cannot_be_listed(make):
    sup = make()
    jobs = sup.run_dir / "jobs"
    assert stat.S_IMODE(jobs.stat().st_mode) == 0o300
    assert stat.S_IMODE(sup.run_dir.stat().st_mode) == 0o700


# --- failures -------------------------------------------------------------------


@pytest.mark.parametrize(
    "params, error",
    [
        ({"mode": "raise_value"}, "invalid_input"),
        ({"mode": "raise_runtime"}, "engine_error"),
        ({"mode": "exit", "code": 3}, "engine_crashed"),
        ({"mode": "exit", "code": 0}, "engine_crashed"),
        ({"mode": "self_kill"}, "killed"),
        ({"mode": "nan_report"}, "invalid_report"),
        ({"mode": "list_report"}, "invalid_report"),
        ({"mode": "big_report", "size": 256 * 1024}, "invalid_report"),
        ({"mode": "symlink_output"}, "invalid_output"),
        ({"mode": "subdir_output"}, "invalid_output"),
        ({"mode": "hardlink_output"}, "invalid_output"),
        ({"mode": "named_output", "name": ".hidden"}, "invalid_output"),
        ({"mode": "named_output", "name": "a..b"}, "invalid_output"),
        ({"mode": "many_outputs", "count": 33}, "invalid_output"),
        ({"mode": "unknown_mode"}, "engine_error"),
    ],
)
def test_failures_end_in_a_safe_code(make, params, error):
    sup = make()
    final = run_to_end(sup, params=params)
    assert final == {"id": final["id"], "state": "failed", "operation": "geometry_inspect", "error": error}
    document = result_document(sup, final["id"])
    assert document == final
    finished = sup.events.named("job_finished")[-1]
    assert finished["error"] == error
    assert "synthetic" not in json.dumps(sup.events.items)
    assert "/secret/path" not in json.dumps(sup.events.items)


def test_exception_type_is_logged_but_never_its_message(make):
    sup = make()
    run_to_end(sup, params={"mode": "raise_runtime"})
    finished = sup.events.named("job_finished")[-1]
    assert finished["exception"] == "RuntimeError"


def test_report_just_under_the_limit_succeeds_and_tuples_are_lists(make):
    sup = make()
    overhead = len(json.dumps({"blob": ""}, separators=(",", ":")))
    final = run_to_end(sup, params={"mode": "big_report", "size": protocol.MAX_REPORT_BYTES - overhead})
    assert final["state"] == "succeeded"
    final = run_to_end(sup, params={"mode": "tuple_report"})
    assert final["state"] == "succeeded"
    assert result_document(sup, final["id"])["report"] == {"pair": [1, 2]}


def test_exactly_the_output_file_limit_succeeds(make):
    sup = make()
    final = run_to_end(sup, params={"mode": "many_outputs", "count": 32})
    assert final["state"] == "succeeded"
    assert len(result_document(sup, final["id"])["files"]) == 32


def test_output_total_is_bounded(make):
    sup = make()
    half = protocol.MAX_OUTPUT_BYTES // 2
    ok = {"a.bin": {"size": half}, "b.bin": {"size": half}}
    final = run_to_end(sup, params={"mode": "echo", "outputs": ok})
    assert final["state"] == "succeeded"
    with sup.result(final["id"]) as view:
        assert view.length <= protocol.MAX_RESPONSE_BYTES
    over = {"a.bin": {"size": half}, "b.bin": {"size": half + 1}}
    final = run_to_end(sup, params={"mode": "echo", "outputs": over})
    assert final["error"] == "output_too_large"


def test_missing_engine_module_is_engine_unavailable(make, tmp_path_factory):
    partial = rs.build_package(tmp_path_factory.mktemp("partial"), engines=("mesh",))
    sup = make(package=partial)
    final = run_to_end(sup, "cad_inspect", {"mode": "echo"})
    assert final["error"] == "engine_unavailable"
    final = run_to_end(sup, "geometry_inspect", {"mode": "echo"})
    assert final["state"] == "succeeded"


# --- timeouts, cancel, memory ------------------------------------------------------


def sleeping_job(sup, tmp_path, operation="geometry_inspect", seconds=60):
    pid_dir = tmp_path / f"pids-{len(sup.events.items)}"
    pid_dir.mkdir()
    info = sup.submit(
        request(operation, {"mode": "sleep", "seconds": seconds, "grandchild": True, "pid_dir": str(pid_dir)})
    )
    child = rs.wait_until(lambda: rs.read_pid(pid_dir / "child.pid"), what="child pid")
    grandchild = rs.wait_until(lambda: rs.read_pid(pid_dir / "grandchild.pid"), what="grandchild pid")
    assert rs.pid_alive(child) and rs.pid_alive(grandchild)
    return info, child, grandchild


def assert_gone(*pids):
    for pid in pids:
        rs.wait_until(lambda pid=pid: not rs.pid_alive(pid), timeout=10, what=f"pid {pid} to exit")


def test_timeout_kills_the_whole_process_group(make, tmp_path):
    sup = make(GEOMETRY_MESH_TIMEOUT_SECONDS="1")
    info, child, grandchild = sleeping_job(sup, tmp_path)
    final = sup.wait(info["id"], timeout=15)
    assert final == {"id": info["id"], "state": "timed_out", "operation": "geometry_inspect", "error": "timeout"}
    assert_gone(child, grandchild)
    assert not job_dir(sup, info["id"]).exists()


SYNTHETIC_PID = 987654321  # never a real process: every group signal to it is mocked


@pytest.fixture
def watch(make, tmp_path, monkeypatch):
    """Drive _supervise once with a controlled clock and a synthetic child.

    The job started at 0.0 with a 1 s budget, so its deadline is 1.00 s.
    Group signalling, memory sampling, collection and cleanup are mocks.
    """

    clock = FakeClock()
    sup = make(clock=clock)

    def run(now: float, exited: bool, cancel: bool = False):
        clock.now = now
        child = mock.Mock(pid=SYNTHETIC_PID)
        child.wait.return_value = 0
        child.poll.return_value = 0 if exited else None
        profile = config.Profile("mesh", 1, 32 * MIB, 1)
        job = supervisor.Job("0" * 32, "geometry_inspect", "mesh", profile, tmp_path / "job", 0.0, 0, 0, child=child)
        job.cancel_requested = cancel
        calls = mock.Mock()
        calls.collect.return_value = (b"{}", [])
        monkeypatch.setattr(process, "leader_exited", lambda pid: exited)
        monkeypatch.setattr(process, "kill_group", calls.kill_group)
        monkeypatch.setattr(process, "group_rss_bytes", lambda pid: 0)
        monkeypatch.setattr(sup, "_collect", calls.collect)
        monkeypatch.setattr(sup, "_clean", calls.clean)
        state, error, *_ = sup._supervise(job)
        calls.kill_group.assert_called_once_with(SYNTHETIC_PID)
        child.wait.assert_called_once_with()
        calls.clean.assert_called_once_with(job, keep_outputs=state == "succeeded")
        assert calls.collect.called == (state == "succeeded")
        return state, error

    return run


def test_an_end_first_seen_after_the_deadline_is_a_timeout(watch):
    # The child has exited, but the watcher only sees it at 1.01 s against a
    # 1.00 s budget: the late success is not accepted.
    assert watch(1.01, exited=True) == ("timed_out", "timeout")


def test_a_child_still_running_at_the_deadline_times_out(watch):
    assert watch(1.01, exited=False) == ("timed_out", "timeout")


def test_an_end_seen_in_time_succeeds(watch):
    assert watch(0.99, exited=True) == ("succeeded", None)
    assert watch(0.0, exited=True) == ("succeeded", None)


def test_a_cancel_before_the_deadline_still_cancels_and_cleans(watch):
    assert watch(0.5, exited=False, cancel=True) == ("cancelled", "cancelled")


def test_cancel_kills_the_whole_process_group(make, tmp_path):
    sup = make()
    info, child, grandchild = sleeping_job(sup, tmp_path)
    cancelled = sup.cancel(info["id"])
    assert cancelled == {
        "id": info["id"],
        "state": "cancelled",
        "operation": "geometry_inspect",
        "error": "cancelled",
    }
    assert_gone(child, grandchild)
    assert sup.info(info["id"]) == cancelled
    assert not sup.busy()


def test_cancel_after_the_end_changes_nothing(make):
    sup = make()
    final = run_to_end(sup, params={"mode": "echo"})
    assert sup.cancel(final["id"]) == final
    assert result_document(sup, final["id"])["state"] == "succeeded"


def test_memory_budget_kills_the_job(make, tmp_path):
    sup = make(GEOMETRY_MESH_MEMORY_MIB="128", GEOMETRY_MESH_TIMEOUT_SECONDS="60")
    pid_dir = tmp_path / "alloc"
    pid_dir.mkdir()
    final = run_to_end(sup, params={"mode": "alloc", "max_mib": 768, "pid_dir": str(pid_dir)}, timeout=60)
    assert final["state"] == "failed"
    assert final["error"] == "memory_limit"
    assert_gone(rs.read_pid(pid_dir / "child.pid"))


def test_single_flight(make, tmp_path):
    sup = make()
    info, _, _ = sleeping_job(sup, tmp_path)
    assert sup.busy()
    with pytest.raises(ApiError) as caught:
        sup.submit(request(params={"mode": "echo"}))
    assert (caught.value.status, caught.value.code) == (409, "busy")
    sup.cancel(info["id"])
    assert run_to_end(sup, params={"mode": "echo"})["state"] == "succeeded"


def test_admission_refusal_creates_nothing(make, tmp_path):
    sup = make()
    rs.write_memory_fixture(tmp_path / "memory", available_mib=512)
    with pytest.raises(ApiError) as caught:
        sup.submit(request(params={"mode": "echo"}))
    assert (caught.value.status, caught.value.code) == (503, "insufficient_memory")
    assert not sup.busy()
    assert sup.job_count() == 0
    (tmp_path / "memory" / "meminfo").unlink()
    with pytest.raises(ApiError) as caught:
        sup.submit(request(params={"mode": "echo"}))
    assert caught.value.code == "memory_unknown"
    rs.write_memory_fixture(tmp_path / "memory")
    assert run_to_end(sup, params={"mode": "echo"})["state"] == "succeeded"


def test_profile_budget_decides_admission(make, tmp_path):
    sup = make()
    # 3 GiB available: mesh (2 GiB + 256 MiB) fits, render (5 GiB + 256 MiB) does not.
    rs.write_memory_fixture(tmp_path / "memory", available_mib=3072, cgroup_max_mib=None)
    assert run_to_end(sup, "geometry_inspect", {"mode": "echo"})["state"] == "succeeded"
    with pytest.raises(ApiError) as caught:
        sup.submit(request("blender_render", {"mode": "echo"}))
    assert caught.value.code == "insufficient_memory"


# --- retention ---------------------------------------------------------------------


def test_results_expire_after_the_ttl(make):
    clock = FakeClock()
    sup = make(clock=clock, GEOMETRY_RESULT_TTL_SECONDS="60")
    final = run_to_end(sup, params={"mode": "echo", "outputs": {"a.stl": {"text": "x"}}})
    directory = job_dir(sup, final["id"])
    assert directory.exists()
    clock.now += 59
    assert sup.info(final["id"])["state"] == "succeeded"
    clock.now += 1
    with pytest.raises(ApiError) as caught:
        sup.info(final["id"])
    assert (caught.value.status, caught.value.code) == (404, "not_found")
    assert not directory.exists()
    with pytest.raises(ApiError):
        sup.result(final["id"])
    with pytest.raises(ApiError):
        sup.cancel(final["id"])


def test_retained_results_are_bounded_oldest_first(make):
    sup = make(GEOMETRY_RETAINED_JOBS="2")
    ids = [run_to_end(sup, params={"mode": "echo", "outputs": {"a.stl": {"text": str(i)}}})["id"] for i in range(3)]
    with pytest.raises(ApiError):
        sup.info(ids[0])
    assert not job_dir(sup, ids[0]).exists()
    assert [sup.info(i)["state"] for i in ids[1:]] == ["succeeded", "succeeded"]
    assert sup.job_count() == 2


def test_open_result_survives_eviction(make):
    sup = make(GEOMETRY_RETAINED_JOBS="1")
    first = run_to_end(sup, params={"mode": "echo", "outputs": {"a.stl": {"size": 1000}}})
    view = sup.result(first["id"])
    run_to_end(sup, params={"mode": "echo"})
    with pytest.raises(ApiError):
        sup.info(first["id"])
    with view:
        document = json.loads(b"".join(view.chunks()))
    assert base64.b64decode(document["files"]["a.stl"]) == b"\x07" * 1000


def test_unknown_ids_are_not_found(make):
    sup = make()
    for job_id in ("0" * 32, "not-an-id", "../../etc"):
        with pytest.raises(ApiError) as caught:
            sup.info(job_id)
        assert caught.value.status == 404


# --- logs and shutdown ---------------------------------------------------------------


def test_events_carry_metadata_only(make):
    sup = make()
    marker = "PRIVATE-MARKER-7f3a"
    files = {f"{marker}.stl": marker.encode() * 10}
    run_to_end(sup, params={"mode": "echo", "note": marker, "outputs": {f"{marker}.out": {"text": marker}}}, files=files)
    run_to_end(sup, params={"mode": "raise_value", "note": marker}, files=files)
    text = json.dumps(sup.events.items)
    assert marker not in text
    assert base64.b64encode(marker.encode()).decode()[:12] not in text
    started = sup.events.named("job_started")[0]
    assert started["input_files"] == 1 and started["input_bytes"] == len(marker) * 10
    finished = sup.events.named("job_finished")[0]
    assert finished["state"] == "succeeded" and finished["output_files"] == 1
    assert isinstance(finished["duration_ms"], int)


def test_close_kills_the_running_job_and_removes_storage(make, tmp_path):
    sup = make()
    info, child, grandchild = sleeping_job(sup, tmp_path)
    run_dir = sup.run_dir
    sup.close()
    assert_gone(child, grandchild)
    assert not run_dir.exists()
    with pytest.raises(ApiError) as caught:
        sup.submit(request(params={"mode": "echo"}))
    assert (caught.value.status, caught.value.code) == (503, "shutting_down")


def test_storage_is_locked_and_stale_runs_are_removed(tmp_path, package_root):
    settings = rs.make_settings(tmp_path, package_root)
    stale = settings.storage_dir / "run-stale123"
    (stale / "jobs" / ("a" * 32)).mkdir(parents=True)
    (stale / "jobs").chmod(0o300)
    unrelated = settings.storage_dir / "keep-me"
    unrelated.mkdir()
    first = supervisor.Supervisor(settings, log=Events())
    try:
        assert not stale.exists()
        assert unrelated.exists()
        with pytest.raises(supervisor.StorageInUse):
            supervisor.Supervisor(settings, log=Events())
        assert first.run_dir.exists()
    finally:
        first.close()
    second = supervisor.Supervisor(dataclasses.replace(settings), log=Events())
    second.close()


def test_python_flags_of_the_child_command():
    command = supervisor.child_command(pathlib.Path("/pkg"), pathlib.Path("/job"))
    assert command[0] == sys.executable
    assert "-I" in command and "-B" in command
    assert command[-2:] == ["/pkg", "/job"]
    assert os.path.isabs(command[0])
