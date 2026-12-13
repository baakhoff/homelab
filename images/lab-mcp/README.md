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
| `lab_mcp/models.py` | the model library tools on Manyfold: `models_search`, `models_get`, `models_save`, `models_verify`, `models_preview` |
| `lab_mcp/metrics.py` | `metrics_query`: one PromQL query to Prometheus, as compact rows |
| `lab_mcp/wiki.py` | `notes_backlinks` and `notes_archive` on Outline |
| `lab_mcp/inspection.py` | `files_inspect`: a workspace file's size and SHA-256, and every member of a ZIP or 3MF read in full |
| `lab_mcp/core.py` | the log line, the scratch file workspace, the HTTP client, the "public addresses only" check |
| `lab_mcp/app.py` | the server: registers every tool, checks the token, serves `/files/<name>` |
| `tests/` | every tool against a pretend lab |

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

Workers that make files, cobalt and Sculta, are the exception: they have
named tools only and no `api_call` entry, so what reaches them and where
their output goes stays fixed in the code.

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
| `lab-mcp-image.yml` | pull requests and pushes to main that change this directory | the whole suite inside the image, with no worker: the real-worker tests skip |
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
