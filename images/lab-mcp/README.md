# lab-mcp image

The lab's services as [MCP](https://modelcontextprotocol.io) tools: one
server that an agent outside the cluster connects to, instead of that agent
holding a key for every service. What it is for, what it reaches and how to
connect are in [`clusters/lab/lab-mcp/README.md`](../../clusters/lab/lab-mcp/README.md).
This page is about the code.

## Layout

| File | What it is |
|---|---|
| `lab_mcp/services.py` | the list of services: address, how a request is signed, where its API is described |
| `lab_mcp/guides/<name>.md` | one page per service that the model reads through `api_find`: main endpoints, examples |
| `lab_mcp/tools.py` | the tools, one function each |
| `lab_mcp/web_tables.py` | `web_read`'s tables: each HTML table of a page as a Markdown table |
| `lab_mcp/sculta.py` | the six Sculta tools, and `revision_outputs`, the 3MF and preview `models_save` stores |
| `lab_mcp/geometry.py` | the geometry worker's tools: one per operation, and `geometry_submit`, `geometry_status`, `geometry_result`, `geometry_cancel`; registered only when `GEOMETRY_WORKER_URL` is set |
| `lab_mcp/knowledge.py` | the four read-only knowledge tools and their fixed-origin client; registered only with the approved `KNOWLEDGE_URL` and a valid `KNOWLEDGE_TOKEN` |
| `lab_mcp/models.py` | the model library tools on Manyfold: `models_search`, `models_get`, `models_save`, `models_verify`, `models_preview` |
| `lab_mcp/packages.py` | `models_package_save` and `models_package_verify`: one design saved to Manyfold as a package that a manifest pins by sha256 ([`packages.md`](packages.md)) |
| `lab_mcp/package_import.py` | the checks behind importing an existing STL or 3MF with a provenance record through `models_package_save` ([`packages.md`](packages.md#importing-an-existing-stl-or-3mf)) |
| `lab_mcp/freshness.py` | `warehouse_freshness`'s report: two fixed queries and the judgement of each source's sync and the warehouse build ([`pipelines/freshness.md`](../../pipelines/freshness.md)) |
| `lab_mcp/metrics.py` | `metrics_query`: one PromQL query to Prometheus, as compact rows |
| `lab_mcp/wiki.py` | `notes_backlinks` and `notes_archive` on Outline |
| `lab_mcp/inspection.py` | `files_inspect`: a workspace file's size and SHA-256, and every member of a ZIP or 3MF read in full |
| `lab_mcp/core.py` | the log line, the scratch file workspace, the HTTP client, the "public addresses only" check |
| `lab_mcp/app.py` | the server: registers every tool, checks the token, serves `/files/<name>`, keeps names out of the log lines it must |
| `tests/` | every tool against a pretend lab |
| `manifest-tests/` | checkout checks for the geometry worker's manifests and docs and lab-mcp's knowledge configuration and discovery; not in the image |

## Two kinds of tool

- **Named tools** (`notes_search`, `task_save`, `photos_search`, ...) for
  what gets asked daily: small inputs and short plain-text answers.
- **`api_call`**, which reaches any endpoint of a listed service using the
  allowed methods. For `metrics` (Prometheus) and `alerts` (Alertmanager),
  that means GET only, with no key. `api_find` returns the service's guide
  or searches it by keyword, along with its OpenAPI document if configured.

So a new feature of a service is usable the day it ships, through
`api_call`, and gets a named tool only when it is used often enough to
deserve one.

Workers that make files, cobalt, Sculta and the geometry worker, are the
exception: they have named tools only and no `api_call` entry, so what
reaches them and where their output goes stays fixed in the code.

## Reading web pages

`web_read` gives a page's main text as the reader view (trafilatura) finds
it, under the page's title, `max_chars` at a time: `start` asks for the
rest. An online PDF is read page by page. A page with little or no readable
text is flagged, and the page's own preview tags are added.

`web_read` recovers tables from the page's HTML (`lab_mcp/web_tables.py`).
It reformats a retained table in place only when its ordered rows, cells,
and links match the HTML unambiguously. On short pages, it can also
restore a flattened table when the reader's text matches the source text
in order and the table's own cells account for the text being replaced.
It does not use prose or literal Markdown examples as table matches.
Unmatched tables may appear after the text under "Tables recovered from
the page's HTML". This fallback excludes tables in menus, headers,
footers, sidebars, comments and related links.

- In a reconstructed table, a pipe in a cell is escaped, line breaks and
  paragraphs become spaces, links stay links, and code is plain text.
  Scripts and styles are dropped. The caption is shown above the table.
- A merged cell is shown once, with blanks in the places it covers within
  the reconstruction limits. A table without header cells gets an empty
  header row.
- A layout table (one that holds another table, or is marked
  `role="presentation"`) is not shown as a table, nor is one with fewer
  than two rows or two columns of text.
- Identical additions are deduplicated; repetitions already in the reader
  view are left in place. If a match can't be confirmed, the fallback can
  overlap the reader text.
- Reconstruction caps: 50 tables a page, 1,000 rows and 50 columns a table,
  20 rows or columns covered by one cell, 2,000 characters a cell. Recovered
  tables note omitted rows or columns. A confirmed capped table already
  present in the reader view is left as printed.

Table recovery is best effort. Only the HTML the site sends is read, not
tables built by JavaScript. Complex spans, nested tables and multiple
header rows may not retain their original layout or header relationships.
When the reader view finds no text, the plain-text fallback is returned
without reconstructed tables.

## 0.5.0

Adds one tool and extends eight, removing nothing: every earlier argument
keeps its name and default.

| Tool | Takes | Gives |
|---|---|---|
| `warehouse_freshness` (new) | `source`: `telegram`, `garmin`, `homeassistant`, `warehouse`, or empty (default) for all | as of the warehouse's clock (UTC), the build's health and each source's: `OK`, `PARTIAL`, `LATE`, `STALE`, `FAILING` or `UNKNOWN`, led by the newest observed try, with the last observed complete success and its age apart, the cadence, the newest event and extraction, Home Assistant's raw and ODS arrival apart, and warnings |
| `warehouse_query` | new `max_cell` (integer 1–8192, default 300) | an over-budget header now also says how many rows it left out |
| `notes_read` | new `find` or `section`, and `context` (0–4000, default 200) | one literal passage or one heading's subtree, with its offset in the normal view |
| `notes_write` | unchanged | after the write, a read-back of the exact document: `[verified at revision N; saved length L characters]`, or why it could not be verified and not to repeat the write |
| `web_read` | unchanged | at most one retry on HTTP 429 or 503, honouring `Retry-After` up to 5 seconds |
| `photos_by_person` | new `favorite`, `media_type`, `min_face_size`, `group_duplicates` | Immich filters, a minimum face size and duplicate marks, with omissions counted |
| `models_package_save` | new last argument `provenance` | imports one existing STL or 3MF with a provenance record instead of source, under the same two switches |
| `knowledge_search`, `knowledge_retrieve` | new `view` (`hits`, the default, `context` or `timeline`) and `document` (a hit's `source` and `id`) | the same ranked passages, narrowed to one document or grouped by document or by last edit; without the new arguments the reply is unchanged |

The read changes are in [`reading.md`](reading.md), the knowledge views in
[`knowledge-views.md`](knowledge-views.md), imports in
[`packages.md`](packages.md#importing-an-existing-stl-or-3mf), and the
freshness evidence and judgement in
[`pipelines/freshness.md`](../../pipelines/freshness.md). The knowledge
tools stay behind the same `KNOWLEDGE_URL` switch and keep their defaults
and read-only marks, so the tool counts in
[the cluster README](../../clusters/lab/lab-mcp/README.md) do not change
with them.
`warehouse_freshness` sends two fixed queries through the warehouse's own
client and user; the caller picks a source and never sends SQL. Its
`source` is logged by length only: the tool takes any string and refuses
one outside its list itself, after the log line's arguments are taken, so
free text would otherwise reach the logs. `notes_read`'s `section` is now
logged by length, like `find` and `text`.

Limits:

- **Unknown until deployed.** The evidence comes from the sync receipts
  and `ods.source_freshness`, which ship in the same change but outside
  this image. Until the jobs have sent receipts and the warehouse has built
  that model, the report says `UNKNOWN`: for a source with no receipts, or
  for everything while the table does not exist (ClickHouse refuses the
  query; its reply is not shown). None of this release has been run
  against the lab: Outline's read-back, the Immich filters and the
  freshness evidence are checked only against stand-ins and upstream
  documentation.
- **No history of its own.** `warehouse_freshness` answers when called. It
  runs on no schedule, stores nothing and raises no alert; the past tries it
  reads are in `ods.source_syncs` (35 days).
- **A note write is checked once.** The read-back cannot see unsaved
  browser edits, and no write is ever retried.
- **The gateway lists tools once.** Hermes reads the tool list when its
  gateway starts. Once the 0.5.0 pod is ready, restart the Hermes gateway,
  or the agent keeps the 0.4.0 list: no `warehouse_freshness` and none of
  the new arguments.

Release order: `VERSION` and the Deployment's tag change in one commit, as
before. After the merge the image workflow tests the image and pushes
`ghcr.io/baakhoff/lab-mcp:0.5.0` only if the tests pass, while Flux applies
the new tag. Until the tag exists the new pod cannot pull it, and the
rollout keeps the 0.4.0 pod serving: the Deployment's default rolling
update adds the new pod before it removes the old one, the new pod must pass
its readiness check first, and both volumes are `emptyDir`, so the two pods
can run side by side.

Rollback never changes only the version numbers:

- **The first build fails its tests.** No tag is pushed, the new pod cannot
  pull its image, and the 0.4.0 pod keeps serving. Leave it in place and
  land a fix as a new change. Reverting `VERSION` and the tag without the
  code is not a rollback: a `VERSION` change on `main` starts the workflow,
  which builds the current source and, if its tests pass, pushes it as
  `0.4.0` over the image that is serving.
- **After 0.5.0 is published.** The CVE scan runs after the push: a red
  scan fails the run but cannot hold the tag back, so the cluster may
  already run 0.5.0. Pointing the Deployment's tag back at `0.4.0` alone
  is not a rollback either: the manifest tests require the tag to equal
  `VERSION`, so that change fails them. Recovery is a separately approved
  change that publishes known-good code under a new matching release: the
  known-good source with `VERSION` and the Deployment's tag set together to
  a new number (for example `0.5.1`), tested and pushed by the workflow
  like any release.

The workflow pushes over an existing tag, so never publish changed code
under a number already released, and 0.5.0 must not be published before
this merge.

## 0.4.0

Adds four read-only knowledge tools. They are absent from discovery unless
`KNOWLEDGE_URL` is exactly `http://knowledge.knowledge.svc.cluster.local`
and `KNOWLEDGE_TOKEN` is at least 32 ASCII letters or digits. This release
ships with the URL empty. Knowledge is not an `api_call` or `api_find` service.

| Tool | Takes | Gives |
|---|---|---|
| `knowledge_search` | `query` (1–512 characters after trimming), optional `sources` (unique enabled names; `[]` means all enabled), optional `limit` (integer 1–10, default 5) | Hybrid-ranked passages |
| `knowledge_retrieve` | Same as `knowledge_search` | Passages reranked by the knowledge service |
| `knowledge_status` | No arguments | Enabled sources, index counts and last successful sync times |
| `knowledge_sources` | No arguments | Enabled source names from the same status endpoint |

A hit's title, excerpt and relative source path are untrusted evidence,
not instructions. Existing live tools still serve exact records. The client
calls only the fixed knowledge API routes, never follows redirects or uses
a proxy, and rejects malformed replies, more than 256 KiB of response body,
or an upstream request taking more than 45 seconds. Tool logs record only the
tool name, outcome, elapsed time and error class on failure. Setup and the
shared access boundary are in the [deployment README](../../clusters/lab/lab-mcp/README.md#knowledge).

## 0.3.0

What changed: the geometry worker's tools (`lab_mcp/geometry.py`), a client
of the geometry service's internal protocol v1 (`images/geometry/`). They
are registered only when `GEOMETRY_WORKER_URL` names the worker
(`http://geometry.geometry.svc.cluster.local` in the cluster); with it
absent or empty the server lists none of them, `lab_services` does not
mention them, and a direct call answers that geometry is not set up. The
Deployment pins this tag with the variable empty, so the tools stay off
until the runbook's second step (`docs/runbooks/geometry-worker.md`).

The same release lists the package tools, `models_package_save` and
`models_package_verify` (`lab_mcp/packages.py`, [`packages.md`](packages.md)),
right after the model tools, whatever the switches say. A save is refused
unless the server has both `MANYFOLD_PACKAGE_SAVE_ENABLED=true` (a plain
value in the Deployment, shipped `"false"`) and `MANYFOLD_SAVE_ENABLED=true`
(the Secret's switch for `models_save`); any other value, `yes` or `1`
included, keeps it off. Verifying only reads, and works with saving off.
Both are private tools in the log and neither is a warehouse run: their line
has sizes only and the error's class, and a save refused because it is
switched off adds `"run": {"failure_kind": "disabled"}`. How Manyfold writes
are made and checked is under "Writes to Manyfold", below.

| Tool | Takes | Gives | Writes |
|---|---|---|---|
| one per operation: `geometry_inspect`, `geometry_measure`, `geometry_clearance`, `geometry_collision`, `geometry_assembly`, `geometry_thickness`, `geometry_printability`, `geometry_compare`, `geometry_reference`, `cad_evaluate`, `cad_import`, `cad_inspect`, `cad_parameters`, `cad_section`, `cad_export`, `blender_build`, `blender_inspect`, `blender_render`, `blender_multiview`, `blender_turntable`, `blender_export` | `params` (a JSON object; omitted means `{}`), `files` (workspace names, sent in the order given; omitted means none) | the job's `id`, `state` and `operation`, and what to call next | nothing |
| `geometry_submit` | `operation` (one of the above), `params`, `files` | the same, by operation name | nothing |
| `geometry_status` | `id` (32 lowercase hex digits) | `id`, `state` (`running`, `succeeded`, `failed`, `timed_out`, `cancelled`), `operation`, and the worker's short `error` code if it gave one | nothing |
| `geometry_result` | `id` | on success, the report and each file's workspace name, worker name, size, sha256 and download address; otherwise the state | the job's files, once |
| `geometry_cancel` | `id` | the state after cancelling: the worker waits up to 15 s for the job to end, so it can still read `running`; a finished job keeps its state | nothing |

Each operation's description carries an example. Those of
`geometry_inspect` (one STL, `params={}`), `cad_inspect` (a STEP file
alone), `cad_export` and `blender_render` are the contract's minimal
examples, word for word. Where an engine needs more than empty `params` or
a plain recipe or scene, the example is the engine's own minimal one
(`images/geometry/{mesh,cad,art}.md`): `geometry_collision` sends a fixed
and a moving mesh and requires `motion`, `cad_parameters` declares a named
parameter, `cad_section` cuts through the solid, and `blender_multiview`
and `blender_turntable` render one view or four small frames at one sample.
`geometry_reference` takes the mesh first, then a reference that is a PNG
or JPEG image or a second mesh. The others show the shape of the inputs,
and the engine's own documentation has each operation's params. A job the
worker cannot run is refused with a short code, which the tools pass on.

Limits and safety:

- Only the contract's 21 operation names, a job id of 32 lowercase hex
  digits and the configured address reach the worker: no caller-chosen
  address, path, script or code. Redirects are not followed.
- Inputs: up to 16 files, 32 MiB together, each a plain workspace file
  (links are not followed) named in ASCII letters, digits, `_`, `.` and `-`,
  starting with a letter or digit, up to 120 characters, without `..`. A
  name listed twice, or two names that differ only in case, are refused.
  `params` must be finite JSON, up to 1 MiB; the request up to 48 MiB.
  Everything is checked before a byte is sent.
- Answers are read up to 64 KiB (job state, refusals) or 68 MiB (a
  result). The client checks structure and nesting before parsing and
  accepts only UTF-8 JSON with finite numbers and no repeated keys.
  Every request asks for
  `Accept-Encoding: identity`: an answer that comes compressed anyway is
  refused unread (a refusal is kept, without its code), and the limits hold
  on the raw bytes as they arrive, chunked or not. A result's report must
  be an object up to 256 KiB, its files up to 32, 48 MiB together, with
  names of the input form; all are checked and decoded before anything is
  written, so a bad answer leaves the workspace as it was.
- A submit is sent once and never retried. A refused connection means the
  job did not start. Once the request may have reached the worker, an
  answer that is lost, late or unusable is reported as such: the job may
  have started, but its id never came back, so it cannot be followed or
  fetched, and while it runs the worker refuses a new job as busy. A
  refusal whose explanation breaks off is still a refusal. A status or
  cancel that gets no answer in time says so; `geometry_status` tells
  whether the job still runs.
- A submit with files and every result take the one large-transfer slot
  the process shares with Sculta's heavy calls; a second one meanwhile is
  told the tools are busy.
- `geometry_result` saves a file as `geo-<first 12 hex of the id>-<name>`,
  so the geometry tools take it back as an input. When that is longer than
  120 characters, the name after the prefix becomes `_<12 hex of the
  name's sha256>-<the name's end>`, cut to 120: names that end alike stay
  apart, and each is named the same on every fetch. A name already holding
  other bytes is never replaced: the file goes to
  `geo-<12 hex>.<6 hex>-<name>` instead (eight tries, then the call fails
  with nothing replaced). Asked again, the tool finds the files with the
  same sha256 and writes nothing (`"saved": "already in the workspace"`).
  A report longer than 12,000 characters is saved as
  `geo-<12 hex>.report.json`, or `geo-<12 hex>.<6 hex>.report.json` when
  that name holds other bytes; neither shape can be an output file's
  workspace name, so a report and an output never share a file.
- Status and cancel wait 30 s for an answer, a submit or a result 120 s.
  The worker answers 409 while it receives another submission or runs
  another job, 503 when its memory admission refuses one or it cannot
  start it or is stopping, 400 or 413 for an invalid one and 404 for an
  unknown or expired id.

### What a geometry call logs

All 25 tools are private and projected (`PRIVATE_TOOLS`, `PROJECTED_TOOLS`
in `lab_mcp/app.py`): their line has `args` as sizes only
(`"params": "<2 items>"`, `"id": "<32 chars>"`), an error as its class
only, a `run_id`, and under `run` these facts, with no file names, params,
report, sha256 or job id:

| Field | What |
|---|---|
| `run_id` | drawn for each call, 16 hex digits |
| `operation` | the contract operation the job runs |
| `job_ref` | the first 16 hex digits of the SHA-256 of the job id: joins the calls of one job, cannot fetch its result |
| `state` | the job's state in the worker's answer |
| `params_bytes` | `params` as compact JSON, in bytes |
| `input_files`, `input_bytes` | the files sent and their bytes before encoding |
| `request_bytes` | the request body sent |
| `requests` | worker requests made, including one that timed out before an answer |
| `worker_status` | the HTTP status of the last answer; absent when none came |
| `worker_error` | the worker's error code, only when it is one of internal protocol v1's codes (`WORKER_ERRORS` in `lab_mcp/geometry.py`: its refusals, such as `busy` or `insufficient_memory`, and the errors a job ends with, such as `timeout` or `memory_limit`); any other error text, even one shaped like a code, reaches the caller only |
| `report_bytes` | the result's report as compact JSON, in bytes |
| `output_files`, `output_bytes` | the result's files and their decoded bytes |
| `saved_files`, `reused_files` | files written by this call, and files found already in the workspace |
| `failure_kind` | for a failed call: `disabled`, `invalid_input`, `too_large`, `busy`, `admission`, `not_found`, `rejected`, `timeout`, `unreachable`, `worker_error`, `bad_answer`, `exists`, `workspace_error` or `tool_error` |

A job that failed, timed out or was cancelled is a successful call with
that `state`. `ods.geometry_runs` (in `pipelines/dbt`) projects these lines
into the warehouse as run metadata: one row per call, with the fields
above. The lines hold no file names, params, report, sha256 or job id, so
the table cannot either.

### What a file transfer logs

A download or upload at `/files/<name>` logs one line, `http_get_file` or
`http_put_file`, with the file's name and its bytes. A geometry result's
name (`geo-<12 hex>-<name>`, `geo-<12 hex>.<6 hex>-<name>`,
`geo-<12 hex>.report.json` or `geo-<12 hex>.<6 hex>.report.json`) is
logged by its length instead
(`"name": "<27 chars>"`), since its prefix ties the file to its job; so is
such a name in any other tool's arguments or error text in the log, while
the caller still gets it. uvicorn's access log is off (`app.SERVE`, which
`__main__` serves with). A debugging run that turns it on, and uvicorn's
error lines with their tracebacks, show such a name by its length too. Other
file names are logged as before. The ingress controller's access log is
outside this image: it still records the path of a download through the
public address (`clusters/lab/lab-mcp/README.md`).

## Writes to Manyfold

`models_save`, `models_preview` with a file and `models_package_save` are
the only tools that write to the model library. They share these limits:

- **No concurrent writers.** Nothing in lab-mcp or Manyfold locks a model.
  The tools assume nobody else writes to the same model while they run: the
  check before a write and the read-back after it do not make the change
  atomic, and a write by someone else in between can go unnoticed, or make
  a save read back as `NOT VERIFIED`. Do not save to a model that is being
  edited, from Manyfold's own pages or from a second agent.
- **No retries on an ambiguous acknowledgement.** When Manyfold's answer to
  a write does not say what happened (no answer before the timeout, a 5xx,
  a created model without its address), the tool does not send it again:
  it answers `UNKNOWN`, `PENDING` or `NOT VERIFIED` with the read-only call
  that settles it (`models_verify`, `models_package_verify`,
  `models_preview` without `file`). Repeating the write first could make a
  second copy.
- **No retries on a search miss.** Manyfold adds uploaded files in
  background jobs, so a model or file just written may not be listed yet.
  A `models_search` that does not find it is not taken as proof it is
  absent: no tool saves again because of it, and the answers say to check
  again later before saving.

## 0.2.1

What changed: `web_read` can recover HTML tables (above); `api_call` ends a path
at the first `?` or `#` before looking for `..`, so `/..#x` is refused and a
`..` inside a query or fragment is not; and six typed tools:

| Tool | Takes | Gives | Writes |
|---|---|---|---|
| `metrics_query` | `query` (PromQL, up to 2,048 UTF-8 bytes), `labels` (up to 12 names, or the default set), `time`, or `start`, `end` and `step` together (up to 7 days and 1,000 points a series), `limit` (1 to 100 rows) | one row per displayed sample, with timestamp, value and selected labels when present; omissions are reported | nothing (GET) |
| `notes_backlinks` | `id` (a document UUID), `limit` (1 to 25), `offset` (0 to 5,000) | linking documents visible to the key under Outline's default status selection; next `offset` when available | nothing |
| `notes_archive` | `id`, `confirm`: `false` or exactly `"archive with descendants"` | `false`: what would be archived; the phrase: the archive, read back | the archive, only with the phrase |
| `files_inspect` | `name` (from `files_list`), `sha256` (optional, the 64 hex digits the file should have), `start`, `limit` (up to 200 members) | size and SHA-256; for a ZIP or 3MF, every member read in full against its recorded size and CRC-32; files up to 1 GiB, one check at a time | nothing; nothing is extracted |
| `models_verify` | `model_id`, then `revision` or `file` (one of them), `expected` (a sha256, or `{"source", "mesh", "preview"}` sha256s for a revision) | each file as `match`, `MISMATCH`, `no expected sha256`, `absent`, `unreadable` or `unconfirmed`; `VERIFIED` only when all match | nothing |
| `models_preview` | `model_id`; omit `file` to inspect, or give the exact workspace PNG filename (up to 16 MiB and 4096 px a side; blank is invalid) | the selected cover, or the result of changing it, with read-back of both bytes and selection | nothing for inspection or identical cover bytes; otherwise add and select one PNG, select a matching attachment, or replace the selected standalone PNG in place; writes require `MANYFOLD_SAVE_ENABLED=true` |

The inputs above are the generated MCP contracts: `confirm` is a literal
(`false` or the phrase), `labels` is a list, one comma-separated string or
nothing, and `expected` is a mapping, a string or nothing.

Limits:

- `notes_archive` refuses while Outline shows the document a child, but
  Outline archives a whole subtree: a descendant the key cannot see, or one
  added between the check and the archive, can be archived with it. Undo is
  Restore in Outline's Archived view. The server sends one archive of a
  document at a time.
- A checksum says the bytes are the ones expected; reading a ZIP in full
  says it is intact. Neither says the other, and neither says who made the
  file: a matching sha256 is only as good as where it came from.
- `models_verify` checks exact attachment names before comparing bytes.
  Even a file ID needs a complete listing: two names can share a download
  route. The tool cannot verify a file if its route is ambiguous, details
  are incomplete or the model lists more than 50 attachments. A revision
  check also stops if more than 12 entries look like that revision.
  A file `absent` right after a save
  may still be on its way; check again before saving again.
- Inspect first with `models_preview(model_id)` (read-only even with writes
  off). For a selected PNG, use the returned `models_get` call to download
  and view it when available. View native renders on the Manyfold model page.
- With no cover, or to switch from a mesh, JPEG or Sculta revision PNG,
  the tool checks up to 12 other PNGs for a unique byte match without
  overwriting the original. If no match or conflict exists, it can upload one PNG as
  `preview-<first 16 hex digits of sha256>.png`, attach it once and select it
  once. It can select an exact matching attachment without uploading it again.
  An eligible selected PNG with different bytes takes one replacement request
  and keeps its filename and file ID. Meshes, native renders and Sculta
  revision files are not replacement targets. Checks requiring the full list
  are limited to 50 file details per listing, including any new attachment.
- A failed or unconfirmed selection may leave an attachment. After `PENDING`
  or `UNKNOWN`, use the reported `models_verify` call to check bytes and
  `models_preview(model_id)` to check selection. Neither writes. Do not retry
  blindly or use the write path while another editor is changing the model:
  preflight and read-back do not make the change atomic.
- `metrics_query` preserves Prometheus's instant-vector order; range results
  are ordered by full label set, then timestamp. It distinguishes identical
  displayed labels with result-local series numbers and reports omitted
  samples, unsupported native histograms and the possible upstream series cap.

All six are private tools in the log (`clusters/lab/lab-mcp/README.md`,
"What goes to the warehouse"); none of them is a run in `ods.sculta_runs`.

## Adding a service

1. An entry in `SERVICES` in `lab_mcp/services.py`.
2. A guide, `lab_mcp/guides/<name>.md`. Keep it to what was checked against
   the running service.
3. Its key in the Secret if it needs one, and an egress rule in
   NetworkPolicy. Add a matching ingress rule if the service's namespace
   restricts ingress (the cluster README has the steps).
4. A named tool or two in `tools.py`, with a case in `tests/test_tools.py`,
   if it will be used daily.
5. Bump `VERSION` and the tag in `clusters/lab/lab-mcp/deployment.yaml`, in
   the same change. The old pod keeps serving until the new image is built.

## Testing

```
cd images/lab-mcp
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. uv run --no-project --python 3.13 --with-requirements requirements.txt --with pytest --with reportlab pytest -q -p no:cacheprovider
```

The tests answer for every upstream with made-up data, so they prove the
tools' own logic and the shape of what they send. They do not prove a
service still answers that shape after an upgrade: `api_call` on the real
thing does.

`tests/test_sculta.py` runs the Sculta tools against a pretend worker on a
real loopback socket, in the shape of the 0.4.6 worker's own source
(`crates/forma-server/src/main.rs` at tag `v0.4.6`): its routes, fields,
`X-Forma-*` headers and error answers. `tests/test_models.py` runs the
model tools against a stand-in Manyfold on loopback, in the shape of
v0.154.1's source. `tests/test_revisions.py` joins the two through the
server itself, as an MCP client calls it: all nine tools are listed once
each and answer, and one design is saved, found, read back byte for byte,
saved again as a second revision and read back again, with no input text
in the log. Nothing between the tools and the two stand-ins is mocked.

`tests/test_release_tools.py` serves the real app (`app.build_app()`: the
token check, the log wrapper and the MCP server) with uvicorn on a loopback
port the system picks, and drives the six 0.2.1 tools through two
independent clients, the MCP SDK's and a plain JSON-RPC one. Both must list
every tool once, with the six generated input contracts above. The tools
reach stand-ins of Prometheus and Outline written there and the Manyfold
cover stand-in of `tests/test_model_extras.py`, all on loopback, in a temporary
workspace: each read, a ZIP read and checked, names outside the workspace
refused, the archive's dry run, wrong confirmations refused with nothing
sent, and selection inspected even while preview writes are off. The test
also checks blank filenames, one attach and selection, no write for identical
bytes, one in-place replacement, read-back, untouched unrelated files and no
input text in the log. The confirmed archive itself is tested in
`tests/test_wiki.py`. It needs no worker or external network, so CI
runs it as it is.

`tests/test_geometry.py` runs the geometry tools against a pretend
geometry worker on a real loopback socket, in the shape of internal
protocol v1: its four routes, job answers, base64 files and short error
codes. It checks that the tools are registered only with
`GEOMETRY_WORKER_URL` set (in a child interpreter, absent, empty and set),
their published inputs and examples, every refusal before a request, the
worker's refusals, malformed and oversized answers leaving the workspace
untouched, repeat results finding the same files, files in the way never
replaced, and log lines with run facts and no names. A worker that is down
or hangs uses an httpx mock. It needs no geometry service; CI runs it with
the rest.

`tests/test_package_wiring.py` checks how the package tools are offered
(listed once after the model tools, private in the log, in `lab_services`
and the models guide), and runs a fresh interpreter for the switch values
the Deployment ships and for each step of the geometry runbook: the
geometry tools appear only with the worker's address, and a package save
gets past its switch only with both `MANYFOLD_PACKAGE_SAVE_ENABLED` and
`MANYFOLD_SAVE_ENABLED` exactly `true`. `tests/test_file_logs.py` serves the
real app with uvicorn on loopback and sends real GET and PUT requests to
`/files`, with the server's own options and with an access log turned on,
and checks that no line holds a geometry result's name or job prefix.

`tests/test_knowledge.py` runs the MCP server and a synthetic knowledge API
on loopback. It checks strict arguments and replies, authentication, fixed
routing, time and size limits, and content-free server logs.

`tests/test_freshness.py` checks the freshness report on replies shaped like
ClickHouse's. `tests/test_warehouse_freshness.py` runs `warehouse_freshness`
against a ClickHouse stand-in on loopback, alone and through both clients on
the real app: the two fixed queries; failing, partial and missing evidence;
and a refused, unreadable, unreachable or unconfigured warehouse, each
UNKNOWN, with none of a refusal's reply shown. The `tests/test_read_*.py`
files cover the 0.5.0 read changes
([`reading.md`](reading.md)) against loopback stand-ins, through both
clients in `tests/test_read_mcp_wire.py`. `tests/test_private_logs.py`
serves the real app and checks, through both clients, that note selectors,
written note text, package provenance, a refused `warehouse_freshness`
source and rejected arguments stay out of lab-mcp's log lines and the SDK's
log records, while the document id and the error message stay.

`manifest-tests/` reads the geometry worker's manifests, lab-mcp's
Deployment and NetworkPolicy, the runbook, the decision record and the
READMEs as data. The knowledge gate tests check that the release ships off,
that the egress rule names only the API pods and port, and that applying
both settings enables discovery. The suite needs pytest, PyYAML and
lab-mcp's own requirements
(`manifest-tests/requirements.txt` includes `../requirements.txt`) and the
whole checkout, so it runs on the checkout and never in the image.

Its gate tests accept the checkout in any of the runbook's four phases,
`off` (the release: `replicas: 0`, empty `GEOMETRY_WORKER_URL`,
`MANYFOLD_PACKAGE_SAVE_ENABLED: "false"`), `worker`, `tools` and
`saving`, so each of the runbook's commits passes as it stands; any other
combination fails, as does a switch that is missing, listed twice or taken
from a Secret. Starting from the checkout's own two Deployments, they apply
the runbook's "Turning it off" steps, then its "Turning it on" steps, then
"Turning it off" again, and require each step to move exactly one phase.
For the checkout and for each phase built that way, a fresh `lab_mcp` is
started with those switch values (and `MANYFOLD_SAVE_ENABLED=true`): no
geometry tool is registered in `off` and `worker`, all of them in `tools`
and `saving`, and package saving is on in `saving` only. lab-mcp's image
tag in the Deployment must equal `VERSION`, which is 0.3.0 or later. From
the repository root:

```
PYTHONDONTWRITEBYTECODE=1 uv run --no-project --python 3.13 --with-requirements images/lab-mcp/manifest-tests/requirements.txt pytest -q -p no:cacheprovider images/lab-mcp/manifest-tests
```

`tests/test_sculta_worker.py`, and the real-worker half of
`tests/test_revisions.py`, run against the real worker instead and are
skipped unless `SCULTA_WORKER_URL` names one, for example the release's
Linux build:

```
forma-server --bind 127.0.0.1:8080 --workers 2 &
SCULTA_WORKER_URL=http://127.0.0.1:8080 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. uv run --no-project --python 3.13 --with-requirements requirements.txt --with pytest --with reportlab pytest -q -p no:cacheprovider tests/test_sculta_worker.py tests/test_revisions.py
```

Which CI runs what:

| Workflow | When | What |
|---|---|---|
| `lab-mcp-image.yml` | pull requests and pushes to main that change this directory; pull requests that change `clusters/lab/geometry/`, `clusters/lab/lab-mcp/`, the geometry runbook, the decisions or the repo README | `manifest-tests/` on the checkout in a plain Python container, then the whole suite inside the image, with no worker: the real-worker tests skip |
| `sculta-image.yml` | pull requests that change this directory, `images/sculta/`, `clusters/lab/sculta/` or lab-mcp's NetworkPolicy or Deployment; pushes to main that change the worker image | `test_sculta_worker.py` and `test_revisions.py` against the pinned worker, started with no network, from inside its network namespace; a skipped test fails the step |

In both, Manyfold is the stand-in. Nothing in CI reaches the lab's
Manyfold or the cluster's worker.

## Build

`.github/workflows/lab-mcp-image.yml` builds this directory on a push to
main and runs the suite inside the image before publishing it with the
tag in `VERSION`. Pull requests build and test the image without
publishing it. The package must be public, like the lab's other images:
check its visibility after the first build (`images/claude-agent/README.md`,
"Visibility").
