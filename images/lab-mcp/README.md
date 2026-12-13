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
| `lab_mcp/models.py` | the three model library tools (`models_search`, `models_get`, `models_save`) on Manyfold |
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

Tables are taken from the page's HTML (`lab_mcp/web_tables.py`). Each
table the reader view printed is put back in its place as a Markdown table,
with its caption on a line above it. A table the reader view left out is
added after the text, under "Tables from the page's HTML that the reader
view left out", unless it sits in the site's menus, header, footer,
sidebars, comments or related links.

- A cell stays one cell: a pipe in it is escaped, line breaks and
  paragraphs become spaces, links stay links, an empty cell stays empty,
  and code is plain text. Scripts and styles are dropped.
- A cell that covers several rows or columns is shown once, with empty
  cells in the other places it covers, so the other cells keep their
  columns. A table with no header cells gets an empty header row.
- A layout table (one that holds another table, or is marked
  `role="presentation"`) is not shown as a table, nor is one with fewer
  than two rows or two columns of text.
- The same table is never shown twice, even when the page repeats it.
- Caps: 50 tables a page, 1,000 rows and 50 columns a table, 20 rows or
  columns covered by one cell, 2,000 characters a cell. A table cut short
  says so; one the reader view printed whole is left as it printed it.

Limits: only the HTML the site sends is read, so a table that JavaScript
builds in the browser is not there. Complex headers (several header rows,
`headers` attributes, a table inside a cell) come out as plain rows, not as
a structured header. When the reader view finds no text at all, the
flagged fallback text is returned as it is, without tables.

## Adding a service

1. An entry in `SERVICES` in `lab_mcp/services.py`.
2. A guide, `lab_mcp/guides/<name>.md`. Check it against the running
   service, or its versioned API description if it is not reachable yet.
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
