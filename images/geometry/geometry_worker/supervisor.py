"""Single-flight job supervision: admit, start, watch, end, keep and expire jobs.

One job runs at a time, in its own child process and session (process
group), with its own directory:

    <storage>/run-XXXXXXXX/            this process's run, mode 0700
        jobs/                          mode 0300: no listing
            <id>/                      mode 0700
                in/<name>              the inputs, read-only, in request order
                out/                   empty at start; the engine's output files
                work/                  the child's cwd, HOME and TMPDIR parent
                request.json           what the child runs, written here
                result.json            what the child reports, written there

When the job ends only out/ is kept, and only for a job that succeeded; its
files are made read-only. A finished job is kept until its TTL passes or
until more than the retained number have finished, oldest first.
"""

from __future__ import annotations

import base64
import dataclasses
import fcntl
import os
import pathlib
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from typing import Callable, Iterator

from . import admission, config, logs, process, protocol
from .protocol import ApiError

RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
TIMED_OUT = "timed_out"
CANCELLED = "cancelled"

RUN_DIR_RE = re.compile(r"run-[A-Za-z0-9_]{1,64}")
CHILD_PATH = "/usr/local/bin:/usr/bin:/bin"
CHILD_ENV_KEYS = (
    "PATH",
    "HOME",
    "TMPDIR",
    "TMP",
    "TEMP",
    "LANG",
    "LC_ALL",
    "TZ",
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
    "GEOMETRY_JOB_CPUS",
    "GEOMETRY_JOB_MEMORY_BYTES",
    "GEOMETRY_JOB_TIMEOUT_SECONDS",
)
BOOTSTRAP = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from geometry_worker.child import main; sys.exit(main(sys.argv[2]))"
)
CHILD_ERRORS = frozenset({"invalid_input", "engine_error", "engine_unavailable", "invalid_report", "memory_limit"})
TYPE_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
RESULT_READ_LIMIT = protocol.MAX_REPORT_BYTES + 64 * 1024
CANCEL_WAIT_SECONDS = 15.0
STREAM_BLOCK = 3 * 256 * 1024  # a multiple of 3, so base64 blocks join without padding


class StorageInUse(Exception):
    """Another worker process holds this storage directory."""


def child_command(package_root: pathlib.Path, job_dir: pathlib.Path) -> list[str]:
    """The child's command line: isolated mode (-I ignores PYTHON* variables, the
    user site and the cwd), no bytecode files (-B), fixed bootstrap code."""
    return [sys.executable, "-I", "-B", "-c", BOOTSTRAP, str(package_root), str(job_dir)]


def child_env(work: pathlib.Path, profile: config.Profile) -> dict[str, str]:
    """The child's whole environment. Nothing is inherited from the supervisor."""
    threads = str(profile.cpus)
    tmp = str(work / "tmp")
    env = {
        "PATH": CHILD_PATH,
        "HOME": str(work),
        "TMPDIR": tmp,
        "TMP": tmp,
        "TEMP": tmp,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "TZ": "UTC",
        "OMP_NUM_THREADS": threads,
        "OPENBLAS_NUM_THREADS": threads,
        "MKL_NUM_THREADS": threads,
        "NUMEXPR_NUM_THREADS": threads,
        "VECLIB_MAXIMUM_THREADS": threads,
        "GEOMETRY_JOB_CPUS": threads,
        "GEOMETRY_JOB_MEMORY_BYTES": str(profile.memory_bytes),
        "GEOMETRY_JOB_TIMEOUT_SECONDS": str(profile.timeout_seconds),
    }
    assert tuple(env) == CHILD_ENV_KEYS
    return env


def remove_tree(path: pathlib.Path) -> bool:
    """Delete a directory tree even where a job removed permissions; never follows links."""
    try:
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            os.unlink(path)
            return True
    except FileNotFoundError:
        return True
    except OSError:
        return False
    stack = [str(path)]
    while stack:
        directory = stack.pop()
        try:
            if stat.S_ISDIR(os.lstat(directory).st_mode):
                os.chmod(directory, 0o700)
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
        except OSError:
            continue
    shutil.rmtree(path, ignore_errors=True)
    return not os.path.lexists(path)


def _head(info: dict, report: bytes) -> bytes:
    return protocol.dumps(info)[:-1] + b',"report":' + report + b',"files":{'


def response_length(info: dict, report: bytes, outputs: list[tuple[str, int]]) -> int:
    """Exact byte length of a succeeded job's result document."""
    length = len(_head(info, report)) + 2
    for index, (name, size) in enumerate(outputs):
        length += (1 if index else 0) + len(name) + 5 + 4 * ((size + 2) // 3)
    return length


@dataclasses.dataclass(eq=False)
class Job:
    id: str
    operation: str
    engine: str
    profile: config.Profile
    directory: pathlib.Path
    started: float
    input_files: int
    input_bytes: int
    state: str = RUNNING
    error: str | None = None
    exception: str | None = None
    finished: float | None = None
    child: subprocess.Popen | None = None
    cancel_requested: bool = False
    ending: bool = False
    report: bytes | None = None
    outputs: list[tuple[str, int]] = dataclasses.field(default_factory=list)
    done: threading.Event = dataclasses.field(default_factory=threading.Event)
    wake: threading.Event = dataclasses.field(default_factory=threading.Event)

    def info(self) -> dict:
        document = {"id": self.id, "state": self.state, "operation": self.operation}
        if self.error is not None:
            document["error"] = self.error
        return document


class ResultView:
    """A job's result document, streamed: the outputs are opened up front, so
    an eviction while the document is being sent does not cut it short."""

    def __init__(self, info: dict, report: bytes | None, files: list[tuple[str, int, int]]):
        self.info = info
        self.report = report
        self.files = files
        if report is None:
            self.length = len(protocol.dumps(info))
        else:
            self.length = response_length(info, report, [(name, size) for name, size, _ in files])

    def chunks(self) -> Iterator[bytes]:
        if self.report is None:
            yield protocol.dumps(self.info)
            return
        yield _head(self.info, self.report)
        for index, (name, size, fd) in enumerate(self.files):
            yield (b"," if index else b"") + b'"' + name.encode("ascii") + b'":"'
            os.lseek(fd, 0, os.SEEK_SET)
            remaining = size
            carry = b""
            while remaining:
                block = os.read(fd, min(STREAM_BLOCK, remaining))
                if not block:
                    raise OSError("output file shrank")
                remaining -= len(block)
                data = carry + block
                cut = len(data) - len(data) % 3 if remaining else len(data)
                if cut:
                    yield base64.b64encode(data[:cut])
                carry = data[cut:]
            yield b'"'
        yield b"}}"

    def close(self) -> None:
        for _, _, fd in self.files:
            try:
                os.close(fd)
            except OSError:
                pass
        self.files = []

    def __enter__(self) -> "ResultView":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()


class _Outcome(Exception):
    def __init__(self, error: str, exception: str | None = None):
        super().__init__(error)
        self.error = error
        self.exception = exception


class Supervisor:
    def __init__(
        self,
        settings: config.Settings,
        *,
        log: logs.Logger | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.settings = settings
        self._log = log or logs.discard
        self._clock = clock
        self._lock = threading.RLock()
        self._jobs: dict[str, Job] = {}
        self._running: Job | None = None
        self._closed = False

        root = settings.storage_dir
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        root = root.resolve()
        self._lock_fd = os.open(root / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self._lock_fd)
            raise StorageInUse(str(root)) from None
        try:
            with os.scandir(root) as entries:
                stale = [e.path for e in entries if RUN_DIR_RE.fullmatch(e.name) and e.is_dir(follow_symlinks=False)]
            for path in stale:
                remove_tree(pathlib.Path(path))
            self.run_dir = pathlib.Path(tempfile.mkdtemp(prefix="run-", dir=root))
            self._jobs_dir = self.run_dir / "jobs"
            self._jobs_dir.mkdir(mode=0o700)
            self._jobs_dir.chmod(0o300)
        except BaseException:
            os.close(self._lock_fd)  # closing the descriptor releases the lock
            raise

        self._stop = threading.Event()
        self._sweeper = threading.Thread(target=self._sweep_loop, name="geometry-sweeper", daemon=True)
        self._sweeper.start()

    # --- the API the server calls -------------------------------------------

    def busy(self) -> bool:
        with self._lock:
            return self._running is not None

    def job_count(self) -> int:
        with self._lock:
            return len(self._jobs)

    def submit(self, request: protocol.JobRequest) -> dict:
        route = config.OPERATIONS[request.operation]
        profile = self.settings.profiles[route.profile]
        with self._lock:
            self._sweep_locked()
            if self._closed:
                raise ApiError(503, "shutting_down")
            if self._running is not None:
                raise ApiError(409, "busy")
            process.reap_orphans()
            admission.check(self.settings, profile.memory_bytes)
            job_id = secrets.token_hex(16)
            while job_id in self._jobs:
                job_id = secrets.token_hex(16)
            job = Job(
                id=job_id,
                operation=request.operation,
                engine=route.engine,
                profile=profile,
                directory=self._jobs_dir / job_id,
                started=self._clock(),
                input_files=len(request.files),
                input_bytes=sum(len(data) for _, data in request.files),
            )
            try:
                self._prepare(job, request)
                job.child = subprocess.Popen(
                    child_command(self.settings.package_root, job.directory),
                    cwd=job.directory / "work",
                    env=child_env(job.directory / "work", profile),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    close_fds=True,
                )
            except OSError as exc:
                remove_tree(job.directory)
                self._log("job_start_failed", operation=job.operation, exception=_type_name(exc))
                raise ApiError(503, "start_failed") from None
            self._jobs[job.id] = job
            self._running = job
            self._log(
                "job_started",
                id=job.id,
                operation=job.operation,
                profile=profile.name,
                input_files=job.input_files,
                input_bytes=job.input_bytes,
            )
            threading.Thread(target=self._watch, args=(job,), name="geometry-job", daemon=True).start()
            return job.info()

    def info(self, job_id: str) -> dict:
        with self._lock:
            return self._find(job_id).info()

    def wait(self, job_id: str, timeout: float | None = None) -> dict:
        with self._lock:
            job = self._find(job_id)
        job.done.wait(timeout)
        with self._lock:
            return job.info()

    def result(self, job_id: str) -> ResultView:
        with self._lock:
            job = self._find(job_id)
            info = job.info()
            if job.state != SUCCEEDED or job.report is None:
                return ResultView(info, None, [])
            files: list[tuple[str, int, int]] = []
            try:
                for name, size in job.outputs:
                    fd = os.open(job.directory / "out" / name, os.O_RDONLY | os.O_NOFOLLOW)
                    files.append((name, size, fd))
                    status = os.fstat(fd)
                    if not stat.S_ISREG(status.st_mode) or status.st_size != size:
                        raise OSError("output changed")
            except OSError:
                ResultView(info, None, files).close()
                raise ApiError(500, "result_unavailable") from None
            return ResultView(info, job.report, files)

    def cancel(self, job_id: str) -> dict:
        with self._lock:
            job = self._find(job_id)
            if job.state == RUNNING and not job.ending:
                job.cancel_requested = True
                job.wake.set()
        job.done.wait(CANCEL_WAIT_SECONDS)
        with self._lock:
            return job.info()

    def close(self) -> None:
        """Stop: kill a running job, wait for it to end, delete this run's files."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            job = self._running
            if job is not None and not job.ending:
                job.cancel_requested = True
                job.wake.set()
        if job is not None:
            job.done.wait(CANCEL_WAIT_SECONDS)
        self._stop.set()
        self._sweeper.join(timeout=5)
        with self._lock:
            self._jobs.clear()
        remove_tree(self.run_dir)
        try:
            fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(self._lock_fd)

    # --- inside ----------------------------------------------------------------

    def _find(self, job_id: str) -> Job:
        self._sweep_locked()
        job = self._jobs.get(job_id) if isinstance(job_id, str) and protocol.JOB_ID_RE.fullmatch(job_id) else None
        if job is None:
            raise ApiError(404, "not_found")
        return job

    def _prepare(self, job: Job, request: protocol.JobRequest) -> None:
        directory = job.directory
        directory.mkdir(mode=0o700)
        for name in ("in", "out", "work"):
            (directory / name).mkdir(mode=0o700)
        (directory / "work" / "tmp").mkdir(mode=0o700)
        for name, data in request.files:
            fd = os.open(directory / "in" / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
        (directory / "in").chmod(0o500)
        spec = {
            "operation": job.operation,
            "engine": job.engine,
            "inputs": [name for name, _ in request.files],
            "limits": {
                "cpus": job.profile.cpus,
                "memory_bytes": job.profile.memory_bytes,
                "timeout_seconds": job.profile.timeout_seconds,
            },
        }
        document = protocol.dumps(spec)[:-1] + b',"params":' + request.params_json + b"}"
        fd = os.open(directory / "request.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400)
        with os.fdopen(fd, "wb") as handle:
            handle.write(document)

    def _watch(self, job: Job) -> None:
        """Run in the job's own thread; whatever happens, the job ends and the slot frees."""
        try:
            state, error, exception, report, outputs = self._supervise(job)
        except BaseException as exc:  # noqa: BLE001 - the worker must never stay busy
            if job.child is not None and job.child.returncode is None:  # not reaped: the group id is still ours
                process.kill_group(job.child.pid)
                job.child.wait()
            state, error, exception, report, outputs = FAILED, "internal_error", _type_name(exc), None, []
            self._clean(job, keep_outputs=False)
        with self._lock:
            job.state = state
            job.error = error
            job.exception = exception
            job.report = report
            job.outputs = outputs
            job.finished = self._clock()
            job.child = None
            if self._running is job:
                self._running = None
            self._sweep_locked()
            job.done.set()
        self._log(
            "job_finished",
            id=job.id,
            operation=job.operation,
            state=state,
            error=error,
            exception=exception,
            duration_ms=int(round((job.finished - job.started) * 1000)),
            output_files=len(outputs),
            output_bytes=sum(size for _, size in outputs),
        )

    def _supervise(self, job: Job) -> tuple[str, str | None, str | None, bytes | None, list[tuple[str, int]]]:
        child = job.child
        assert child is not None
        pid = child.pid
        profile = job.profile
        deadline = job.started + profile.timeout_seconds
        reason: str | None = None
        while True:
            exited = process.leader_exited(pid)
            if exited is None:
                exited = child.poll() is not None
            if exited:
                # An end first seen at or after the deadline is not a success:
                # the job ran out of its budget before the watcher saw it end.
                if self._clock() >= deadline:
                    reason = "timeout"
                break
            if job.cancel_requested:
                reason = "cancelled"
            elif self._clock() >= deadline:
                reason = "timeout"
            else:
                rss = process.group_rss_bytes(pid)
                if rss is None:
                    reason = "memory_unknown"
                elif rss > profile.memory_bytes:
                    reason = "memory_limit"
            if reason is not None:
                break
            job.wake.wait(self.settings.watch_interval_seconds)
            job.wake.clear()
        # Kill the group whether or not the leader is still alive: anything the
        # job started is ended with it. Where waitid exists the leader is still
        # unreaped here, so the group id cannot have been reused.
        process.kill_group(pid)
        returncode = child.wait()
        with self._lock:
            job.ending = True  # a cancel from now on finds the job ending and only waits

        state, error, exception = SUCCEEDED, None, None
        report: bytes | None = None
        outputs: list[tuple[str, int]] = []
        if reason == "cancelled":
            state, error = CANCELLED, "cancelled"
        elif reason == "timeout":
            state, error = TIMED_OUT, "timeout"
        elif reason is not None:
            state, error = FAILED, reason
        else:
            try:
                report, outputs = self._collect(job, returncode)
            except _Outcome as outcome:
                state, error, exception = FAILED, outcome.error, outcome.exception
        self._clean(job, keep_outputs=state == SUCCEEDED)
        return state, error, exception, report, outputs

    def _collect(self, job: Job, returncode: int) -> tuple[bytes, list[tuple[str, int]]]:
        if returncode < 0:
            raise _Outcome("killed")  # a signal this supervisor did not send
        document = self._read_result(job)
        if returncode != 0 or not isinstance(document, dict) or not isinstance(document.get("ok"), bool):
            raise _Outcome("engine_crashed")
        if document["ok"] is not True:
            code = document.get("error")
            name = document.get("exception")
            raise _Outcome(
                code if code in CHILD_ERRORS else "engine_error",
                name if isinstance(name, str) and TYPE_NAME_RE.fullmatch(name) else None,
            )
        report = document.get("report")
        if not isinstance(report, dict):
            raise _Outcome("invalid_report")
        try:
            protocol.check_json_value(report)
            report_bytes = protocol.dumps(report)
        except (ValueError, UnicodeEncodeError):
            raise _Outcome("invalid_report") from None
        if len(report_bytes) > protocol.MAX_REPORT_BYTES:
            raise _Outcome("invalid_report")
        outputs = self._scan_outputs(job.directory / "out")
        if response_length(job.info() | {"state": SUCCEEDED}, report_bytes, outputs) > protocol.MAX_RESPONSE_BYTES:
            raise _Outcome("output_too_large")
        for name, _ in outputs:
            os.chmod(job.directory / "out" / name, 0o400)
        (job.directory / "out").chmod(0o500)
        return report_bytes, outputs

    def _read_result(self, job: Job) -> object:
        try:
            fd = os.open(job.directory / "result.json", os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return None
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            data = handle.read(RESULT_READ_LIMIT + 1)
        if len(data) > RESULT_READ_LIMIT:
            raise _Outcome("invalid_report")
        try:
            return protocol.loads_strict(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return None

    @staticmethod
    def _scan_outputs(out: pathlib.Path) -> list[tuple[str, int]]:
        try:
            if not stat.S_ISDIR(os.lstat(out).st_mode):
                raise _Outcome("invalid_output")
            outputs: list[tuple[str, int]] = []
            with os.scandir(out) as entries:
                for entry in entries:
                    if len(outputs) >= protocol.MAX_OUTPUT_FILES or not protocol.check_name(entry.name):
                        raise _Outcome("invalid_output")
                    status = os.lstat(entry.path)
                    if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
                        raise _Outcome("invalid_output")
                    outputs.append((entry.name, status.st_size))
        except OSError:
            raise _Outcome("invalid_output") from None
        if protocol.names_alias([name for name, _ in outputs]):
            raise _Outcome("invalid_output")
        if sum(size for _, size in outputs) > protocol.MAX_OUTPUT_BYTES:
            raise _Outcome("output_too_large")
        return sorted(outputs)

    def _clean(self, job: Job, keep_outputs: bool) -> None:
        if not keep_outputs:
            ok = remove_tree(job.directory)
        else:
            ok = all(
                remove_tree(job.directory / name)
                for name in ("in", "work", "request.json", "result.json", "result.json.tmp")
            )
            with os.scandir(job.directory) as entries:
                extra = [e.name for e in entries if e.name != "out"]
            ok = all(remove_tree(job.directory / name) for name in extra) and ok
        if not ok:
            self._log("cleanup_failed", id=job.id)

    def _sweep_locked(self) -> None:
        now = self._clock()
        ttl = self.settings.result_ttl_seconds
        for job in [j for j in self._jobs.values() if j.finished is not None and now - j.finished >= ttl]:
            self._evict(job, "expired")
        finished = sorted((j for j in self._jobs.values() if j.finished is not None), key=lambda j: j.finished or 0.0)
        for job in finished[: max(0, len(finished) - self.settings.retained_jobs)]:
            self._evict(job, "evicted")

    def _evict(self, job: Job, why: str) -> None:
        del self._jobs[job.id]
        if not remove_tree(job.directory):
            self._log("cleanup_failed", id=job.id)
        self._log("job_removed", id=job.id, reason=why)

    def _sweep_loop(self) -> None:
        period = min(30.0, max(1.0, self.settings.result_ttl_seconds / 4))
        while not self._stop.wait(period):
            with self._lock:
                self._sweep_locked()
                if self._running is None:
                    process.reap_orphans()


def _type_name(exc: BaseException) -> str:
    name = type(exc).__name__
    return name if TYPE_NAME_RE.fullmatch(name) else "Exception"
