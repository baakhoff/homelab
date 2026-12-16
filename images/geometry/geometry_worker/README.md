# geometry_worker: the runtime

The HTTP supervisor of the geometry image: it takes one job at a time, runs
it in its own process group, ends it on time, on cancel or over its memory
budget, and keeps a bounded number of results for a short time. It is the
internal protocol v1 that the lab-mcp geometry tools call; nothing else
should reach it.

The runtime is standard library only (Python 3.11). It never imports an
engine: each job's child process imports the one engine module its
operation names (`mesh.py`, `cad.py` or `art.py` in this package), by a fixed
name. Start it with:

```sh
python -m geometry_worker            # serve until SIGTERM or SIGINT
python -m geometry_worker --version  # print the version and exit
```

## Protocol v1

Every answer is JSON (`Content-Type: application/json`, `Cache-Control:
no-store`) and closes the connection. Errors are `{"error": "<code>"}`, a
short code and nothing from the request.

| Request | Answer |
|---|---|
| `GET /health` | 200 `{"status": "ok", "version": "0.1.0"}` |
| `POST /v1/jobs` | 202 `{id, state: "running", operation}` |
| `GET /v1/jobs/{id}` | 200 `{id, state, operation}`, plus `error` once failed, timed out or cancelled |
| `GET /v1/jobs/{id}/result` | 200: the same document; a succeeded job adds `report` and `files` |
| `POST /v1/jobs/{id}/cancel` | 200: the state after the cancel; the body is `{}` or empty |

A job request:

```json
{"operation": "geometry_inspect", "params": {}, "files": {"part.stl": "<standard base64>"}}
```

- `id` is 32 lowercase hex characters. `state` is one of `running`,
  `succeeded`, `failed`, `timed_out`, `cancelled`.
- `operation` is one of the 21 contract operations (table below); `params`
  is an object, `files` maps file names to standard, padded base64 with no
  line breaks. Both default to empty.
- A file name is ASCII `[A-Za-z0-9][A-Za-z0-9_.-]{0,119}`, never contains
  `..`, and no two names of one request (or of one job's outputs) may differ
  only by letter case.
- JSON must be finite (no `NaN`, `Infinity`, or numbers that overflow), with
  no duplicate keys; `params` nest at most 64 levels.
- The engine gets the input files in the order the request listed them. A
  result's `files` are sorted by name.
- Cancelling a job that has ended changes nothing and answers its state.
  Cancel waits up to 15 s for the job to end.
- One submission at a time: a `POST /v1/jobs` takes the worker's single slot
  before its body is read and keeps it until its job has started or it is
  refused (an error, a dropped connection). Any other submission meanwhile,
  or while a job runs, is answered 409 `busy` at once, without waiting for
  its body. So at most one request body is in memory. Status, result,
  cancel and health never wait for the slot.
- A body that was answered before it was read (busy, or any other early
  error) is read and dropped before the connection closes, never kept, so
  the answer is not lost to a connection reset: exactly its declared
  `Content-Length` (nothing when it is 0). Without a valid length (no
  `Content-Length`, two of them, one that is not a whole number, one over
  48 MiB, or a `Transfer-Encoding`) at most 1 MiB is dropped. Either way the
  reading stops at the end of the stream, after 1 s without data, or after
  30 s in all.

### Limits

| What | Limit | Answer when over |
|---|---|---|
| Request body on the wire | 48 MiB, `Content-Length` required, no chunked bodies | 413 `request_too_large` (refused before the body is read) |
| `params`, as compact UTF-8 JSON | 1 MiB | 413 `params_too_large` |
| `,` `[` `{` in the body | 1 MiB + 19 (what a valid request can hold) | 413 `params_too_large` (refused before parsing) |
| Input files | 16 | 413 `too_many_files` |
| Input files, decoded total | 32 MiB | 413 `files_too_large` (counted before decoding) |
| Output files | 32 | job fails `invalid_output` |
| Output files, total | 48 MiB | job fails `output_too_large` |
| Report, as compact JSON | 256 KiB | job fails `invalid_report` |
| Result document on the wire | 68 MiB | job fails `output_too_large` |

### Error codes

Answered to a request:

| Status | Code | Meaning |
|---|---|---|
| 400 | `invalid_json` | not UTF-8 JSON, or not finite, or a duplicate key |
| 400 | `invalid_request` | wrong shape, an unknown key, a query string, a chunked body |
| 400 | `length_required` | a POST without `Content-Length` |
| 400 | `unknown_operation` | not one of the contract operations |
| 400 | `invalid_params` | `params` is not an object, too deep, or holds an unpaired surrogate |
| 400 | `invalid_file_name` | a name outside the pattern, with `..`, or two names that alias |
| 400 | `invalid_base64` | not standard padded base64 |
| 404 | `not_found` | no such job, or its result has expired or been evicted |
| 405 | `method_not_allowed` | the path exists, the method does not |
| 409 | `busy` | a job is running, or another submission is being read or checked; try again when it has ended |
| 413 | see Limits | |
| 500 | `result_unavailable` | a kept output file could not be read |
| 503 | `insufficient_memory` | memory admission refused the job (below) |
| 503 | `memory_unknown` | the memory files could not be read: admission fails closed |
| 503 | `start_failed` | the job's files or its process could not be created |
| 503 | `shutting_down` | the worker is stopping |

A job's `error` once it has ended:

| State | Error | Meaning |
|---|---|---|
| `failed` | `invalid_input` | the engine raised ValueError: the request was wrong |
| `failed` | `engine_error` | the engine raised anything else |
| `failed` | `engine_unavailable` | the engine module or one of its dependencies could not be imported |
| `failed` | `engine_crashed` | the child exited without a valid result |
| `failed` | `killed` | the child died of a signal the worker did not send (CPU-time limit, kernel OOM killer) |
| `failed` | `memory_limit` | the job's process group went over its profile's memory, or the engine raised MemoryError |
| `failed` | `memory_unknown` | the job's memory could not be measured, so it was stopped |
| `failed` | `invalid_report` | the report was not a finite JSON object, or over 256 KiB |
| `failed` | `invalid_output` | an output that is not a plain file (link, directory, hard link), a bad name, or more than 32 |
| `failed` | `output_too_large` | outputs over 48 MiB, or a result document over 68 MiB |
| `failed` | `internal_error` | the supervisor itself failed while running the job |
| `timed_out` | `timeout` | the profile's timeout passed |
| `cancelled` | `cancelled` | cancelled by a request, or by the worker stopping |

## Operations and profiles

| Profile | Operations | Engine | CPUs | Memory | Timeout |
|---|---|---|---|---|---|
| `mesh` | `geometry_inspect`, `geometry_measure`, `geometry_clearance`, `geometry_collision`, `geometry_assembly`, `geometry_thickness`, `geometry_printability`, `geometry_compare`, `geometry_reference` | `mesh` | 2 | 2 GiB | 120 s |
| `cad` | `cad_evaluate`, `cad_import`, `cad_inspect`, `cad_parameters`, `cad_section`, `cad_export` | `cad` | 2 | 3 GiB | 300 s |
| `blender` | `blender_build`, `blender_inspect`, `blender_export` | `art` | 3 | 4 GiB | 300 s |
| `render` | `blender_render`, `blender_multiview`, `blender_turntable` | `art` | 4 | 5 GiB | 900 s |

The image is sized for a container of 4 CPUs and 6 GiB: every profile's
memory plus the 256 MiB admission overhead fits in it, and only one job runs.

- **Memory** is the summed resident memory of the job's process group,
  sampled every 0.1 s (`/proc` on Linux, `ps` elsewhere). Over the budget,
  the whole group is killed. Shared pages count once per process, so the
  measure errs high. A spike faster than the sampling is left to the
  container's own memory limit, whose kernel OOM kill shows as `killed`.
- **CPUs** are passed to the engine as thread counts (`OMP_NUM_THREADS` and
  friends, `GEOMETRY_JOB_CPUS`); the container's CPU limit is the hard cap.
  The child's CPU time is limited to `timeout x cpus + 5` seconds.
- **Timeout** is wall time from the start of the job. An end the watcher
  first sees at or after the deadline is a timeout, not a success, even when
  the engine finished just before.

## Memory admission

Before every job, both of these must leave the job's profile memory plus the
admission overhead (256 MiB by default):

- `MemAvailable` in `/proc/meminfo`, and
- the cgroup headroom: limit minus working set (usage less
  `inactive_file`) of the worker's cgroup and of every ancestor visible
  under the cgroup mount; the tightest binds, so a capped parent refuses a
  job even under an unlimited leaf. cgroup v2 (`memory.max`,
  `memory.current`, `memory.stat`) is read first, then v1
  (`memory.limit_in_bytes`, `memory.usage_in_bytes`, `memory.stat`, under
  `memory/` of the mount, or in `GEOMETRY_CGROUP_DIR` itself when it is a
  v1 memory cgroup). Levels without a limit (`max`, the v2 root, the v1
  "no limit" value) leave the others and meminfo in charge.

Where the worker sits under the mount is read from `/proc/self/cgroup`: the
`0::` line for v2, the line naming `memory` for v1. Inside a cgroup
namespace that is `/`, the mount itself. A position that is not a directory
under the mount (a fixture, or a mount of the worker's own cgroup) also
means the mount itself; a missing file (macOS) too. `GEOMETRY_CGROUP_DIR`
may also name the worker's own cgroup directory, from which the walk goes
up: for v2 one holding `memory.max` or `cgroup.controllers`, for v1 one
holding `memory.limit_in_bytes` (such as
`/sys/fs/cgroup/memory/<the worker's cgroup>`). A directory holding both its
own `memory.limit_in_bytes` and a child named `memory` is read as that v1
cgroup.

The walk never goes past the cgroup mount point, and it stops at the first
directory that is not a cgroup, so with fixtures it stays in the fixture.
Limitations: ancestors outside the cgroup namespace (a pod-level limit
above the container, say) are not visible, so the container's own limit is
then the tightest one seen; v1 assumes the default hierarchical accounting.

Anything missing or unreadable refuses the job with 503 `memory_unknown`:
admission fails closed. That includes a `/proc/self/cgroup` that exists but
cannot be read, a relative position or one above the namespace root (`..`),
and a hierarchy where no level on the way accounts memory. The files are
read again on every submit. Where they do not exist (macOS), point
`GEOMETRY_MEMINFO_PATH` and `GEOMETRY_CGROUP_DIR` (and, if needed,
`GEOMETRY_SELF_CGROUP_PATH`) at fixture files of the same format; the tests
do. These are the operator's settings and are never taken from a request.

## Job isolation

Each job runs in a fresh child process:

- a new session, so the job and everything it starts are one process group;
  timeout, cancel, memory and the end of the job all kill the whole group
  with SIGKILL (a process that leaves the session on purpose is beyond this;
  the container is the outer boundary);
- `python -I -B`: no `PYTHON*` variables, no user site directory, no current
  directory on the import path, no bytecode written;
- a whole new environment, nothing inherited: `PATH`, `HOME` and `TMPDIR`
  (inside the job's `work/`), `LANG`/`LC_ALL` `C.UTF-8`, `TZ=UTC`, the thread
  counts, and `GEOMETRY_JOB_CPUS`, `GEOMETRY_JOB_MEMORY_BYTES`,
  `GEOMETRY_JOB_TIMEOUT_SECONDS`;
- its own directory, with the inputs read-only and an empty `out/`;
  stdin, stdout and stderr are `/dev/null`, so nothing an engine prints
  reaches the logs;
- no core files, at most 1024 open files, at most 512 MiB per written file.

The engine is called as `run(operation, params, inputs, out_dir) -> dict`
with `inputs` mapping each file name to its path. ValueError means bad input;
the exception's message is never kept or logged, only its type name.

## Settings

All optional; read once at start. A bad value stops the worker with exit
code 2 and a `config_error` log line naming the variable, never the value.

| Variable | Default | Range |
|---|---|---|
| `GEOMETRY_HOST` | `0.0.0.0` | host name or IP address (IPv6 allowed) |
| `GEOMETRY_PORT` | `8080` | 0-65535 (0: any free port, for tests) |
| `GEOMETRY_STORAGE_DIR` | `$TMPDIR/geometry-worker` | absolute path |
| `GEOMETRY_RESULT_TTL_SECONDS` | `900` | 1-86400 |
| `GEOMETRY_RETAINED_JOBS` | `8` | 1-64 |
| `GEOMETRY_MEMINFO_PATH` | `/proc/meminfo` | absolute path |
| `GEOMETRY_CGROUP_DIR` | `/sys/fs/cgroup` | absolute path |
| `GEOMETRY_SELF_CGROUP_PATH` | `/proc/self/cgroup` | absolute path |
| `GEOMETRY_ADMISSION_OVERHEAD_MIB` | `256` | 0-2048 |
| `GEOMETRY_{MESH,CAD,BLENDER,RENDER}_MEMORY_MIB` | the profile table | 16-5120 |
| `GEOMETRY_{MESH,CAD,BLENDER,RENDER}_TIMEOUT_SECONDS` | the profile table | 1-3600 |

The worker holds no credentials and needs none; it fetches nothing.

## Storage

```
<GEOMETRY_STORAGE_DIR>/
  .lock                     held while a worker runs: a second one refuses to start
  run-XXXXXXXX/             this run, 0700; stale run-* directories are removed at start
    jobs/                   0300: job directories cannot be listed
      <id>/                 0700
        in/                 the inputs, read-only
        out/                the engine's outputs; the only thing kept
        work/               the child's cwd, HOME and TMPDIR
        request.json        what the child runs
        result.json         what the child reports
```

When a job ends, only the `out/` of a succeeded job stays, read-only; a job
that did not succeed leaves nothing. A finished job is kept until its TTL
passes or until more than `GEOMETRY_RETAINED_JOBS` have finished (oldest
first); then its id answers 404 and its files are deleted. A result being
sent while its job is evicted is still sent whole. On SIGTERM the run's
directory is deleted.

Plan the volume for: `GEOMETRY_RETAINED_JOBS x 48 MiB` of kept outputs (384
MiB at the defaults), plus the running job's inputs (32 MiB), outputs and
temporary files. It must be writable by the worker's user and should be
local and size-limited; nothing in it needs to survive a restart.

## Logs

One JSON object per line on stdout, `ts` in UTC (`...Z`), metadata only: ids,
operation names, states, error codes, exception type names, counts, sizes,
durations. Never a file name, a parameter, file content or an exception
message.

| Event | Fields |
|---|---|
| `listening` | `host`, `port`, `version` (always the first line) |
| `request` | `method`, `route` (`health`, `submit`, `job`, `result`, `cancel`, `unknown`, `unparsed`), `status`, `duration_ms` |
| `job_started` | `id`, `operation`, `profile`, `input_files`, `input_bytes` |
| `job_finished` | `id`, `operation`, `state`, `error`, `exception`, `duration_ms`, `output_files`, `output_bytes` |
| `job_removed` | `id`, `reason` (`expired` or `evicted`) |
| `job_start_failed`, `cleanup_failed`, `request_error` | `operation` or `id`, `exception` |
| `connection_refused` | `reason`: more than 32 connections at once |
| `config_error` | `variable`, `reason` (exit code 2) |
| `storage_in_use`, `storage_error`, `bind_failed` | (exit code 2) |
| `stopping`, `stopped` | `stopped` is always the last line |

## Operations

- **Health:** `GET /health` answers while a job runs; it does not touch the
  job state.
- **Stop:** SIGTERM or SIGINT stops accepting connections, kills a running
  job's process group, deletes the run's storage and exits 0.
- **Exit codes:** 0 after a clean stop, 2 when it cannot start (setting,
  storage, port).
- **Init:** a job's killed grandchildren are re-parented to pid 1. When the
  worker is itself pid 1 it reaps them between jobs; under another init this
  is the init's job.
- **One worker per storage directory**, one replica: jobs and results live in
  this process only and are lost on restart, which callers see as 404.
- **Reading a failure:** `job_finished` carries the error code and the
  exception type; nothing more is kept. `memory_unknown` at admission means
  the meminfo or cgroup files are not where the settings say;
  `insufficient_memory` means the node or the container is short of memory
  now.

## Tests

Loopback and in-process tests with a synthetic engine
(`tests/runtime_fake_engine.py`, copied in as `mesh.py`, `cad.py` and
`art.py` in a throwaway package copy) and fixture memory files: no engine
dependency and no network beyond 127.0.0.1. From the repository root:

```sh
PYTHONDONTWRITEBYTECODE=1 uv run --no-project --python 3.11 --with pytest==9.2.0 \
  pytest -q -p no:cacheprovider images/geometry/tests/test_runtime_*.py
```
