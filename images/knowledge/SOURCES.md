# Knowledge sources

`knowledge/sources.py` turns four opt-in household services into plain text documents for
the index. It is read-only, takes no URLs from configuration or from answers, and fails
closed: a scan either returns the whole inventory or raises `SourceError`, and nothing is
ever cut short to fit a limit.

## Interface

```python
from knowledge.sources import SourceError, sources

adapters = sources(["outline", "vikunja"])  # only the names asked for
docs = adapters["outline"].scan()           # full inventory, or SourceError
doc = adapters["outline"].get(doc_id)       # same dict, None when gone or hidden, or SourceError
```

Each document is exactly
`{"source", "id", "title", "text", "url", "updated_at"}`, all strings:

| Field | Value |
|---|---|
| `id` | The source's own id: Outline UUID, Paperless and Vikunja integers from 1 to 10^18 − 1 (the same range `get` accepts), Karakeep id (`[A-Za-z0-9_-]`, at most 128). |
| `title` | Control characters removed, whitespace collapsed, at most 256 characters. |
| `text` | The whole indexed content: the title line, a blank line, then the body. Control characters other than tab and line breaks removed. At most 1 MiB of UTF-8; a larger document fails the scan. |
| `url` | A path relative to the source's own web address, built only from a checked id, or empty. Never a host, query or signed link. |
| `updated_at` | The source's timestamp as written, or empty when the source has none: an ISO 8601 date, optionally with a time to the minute, second or up to 9 fraction digits and a `Z`, `±HH:MM` or `±HHMM` zone, naming a real moment, at most 40 characters. The store applies the same rule, so a dry run refuses what a sync would. An empty string or any other value from the source is a source error. |

`get(id)` re-reads the document live. It returns `None` without a request for an id that
cannot exist in that source, and `None` when the source answers 403 or 404 or the
document is no longer live. Any other status, a redirect, an answer that breaks the rules
below, a record whose live state cannot be read, or a different document raises.

Errors are fixed messages such as `outline answered malformed JSON`: never a body, id,
key, URL or chained exception.

## Configuration

`sources()` reads one key per requested source from the environment, when it is called,
never at import. A key must be 8 to 512 visible ASCII characters. There is no URL
setting: origins are fixed, and proxy variables are ignored.

| Source | Key variable | Header | Origin (Service port 80) | Container port |
|---|---|---|---|---|
| `outline` | `OUTLINE_API_KEY` | `Authorization: Bearer` | `http://outline.notes.svc.cluster.local` | 3000 |
| `paperless` | `PAPERLESS_API_TOKEN` | `Authorization: Token`, `Accept: application/json; version=10` | `http://paperless.paperless.svc.cluster.local` | 8000 |
| `karakeep` | `KARAKEEP_API_KEY` | `Authorization: Bearer` | `http://karakeep.karakeep.svc.cluster.local` | 3000 |
| `vikunja` | `VIKUNJA_API_TOKEN` | `Authorization: Bearer` | `http://vikunja.vikunja.svc.cluster.local` | 3456 |

Every request also sends `Accept-Encoding: identity`.

Each key belongs to a dedicated account that sees only what may be indexed. The minimal
scopes, all read-only:

- **Outline:** an API key with the route scopes `/api/documents.list` and
  `/api/documents.info`. The account's collection memberships decide what is indexed.
- **Paperless:** a token of a user with view permission on documents and nothing else.
  Owner and object permissions decide what is indexed.
- **Karakeep:** an API key with the scope `bookmarks:read`. Only the key owner's own
  bookmarks are listed.
- **Vikunja:** an API token with `tasks` → `read_all` and `read_one`, and `projects` →
  `read_one`. The project permission is needed because `get` reads the task's project to
  check that it is still readable and unarchived. The token user's project shares decide
  what is indexed.

## What each source contributes

| Source | Calls | Included | Not included |
|---|---|---|---|
| Outline | `POST /api/documents.list` with `statusFilter: ["published"]`, sorted by `createdAt` ascending, `offset`/`limit` 10. `POST /api/documents.info` with `{"id"}`. Outline's RPC API reads with POST. | Published documents that are not archived, not deleted, not templates and not in a deleted collection: title and Markdown text. Link `/doc/<urlId>`. | Drafts, archived, deleted, templates, comments, attachments. |
| Paperless | `GET /api/documents/?page=N&page_size=10&ordering=id&fields=id,title,content,modified`. `GET /api/documents/<id>/?fields=…`. Paths end in `/`. | Title and OCR text (`content`) of documents the user may view. Paperless soft-deletes into its trash and leaves trashed documents out of both calls. Link `/documents/<id>/details`. | Files, thumbnails, notes, tags, correspondents, custom fields, metadata. |
| Vikunja | `GET /api/v1/tasks?page=N&per_page=50&sort_by=id&order_by=asc`. `get`: `GET /api/v1/tasks/<id>`, then `GET /api/v1/projects/<project_id>`. | Title and description (HTML reduced to text, scripts and styles dropped) of every task, done or open, in the token user's unarchived projects. Link `/tasks/<id>`. | Comments, attachments, labels, assignees, dates, other metadata. |
| Karakeep | `GET /api/v1/bookmarks?limit=50&includeContent=false&sortOrder=asc[&cursor=…]`. `GET /api/v1/bookmarks/<id>?includeContent=false`. | The key owner's bookmarks: title (a link's stored title when the bookmark has none), the owner's note and the text of text bookmarks. Link `/dashboard/preview/<id>`. | Crawled page content, assets and their extracted text, AI summaries, tags, source URLs, images. Nothing is fetched from the bookmarked sites. |

### Live state

- **Outline:** every record must carry `publishedAt`, `archivedAt` and `deletedAt`, each
  `null` or a full ISO 8601 timestamp with a zone, and `isCollectionDeleted` as a boolean;
  `template`, when present, must be a boolean. Outline 1.12.0 sends all four to signed-in
  readers (`presentDocument` with `isPublic` false). A missing or malformed field raises
  instead of counting as live or gone. A document is live when it is published, not
  archived, not deleted, not a template and `isCollectionDeleted` is false. Deleting a
  collection marks its unarchived documents deleted and archiving one archives them, so
  `isCollectionDeleted` is only true for a document that is already archived or deleted.
  A listed record that is not live fails the scan. On HTTP 200, `get` checks that the
  record has the requested UUID before treating it as hidden. A matching hidden record
  returns `None` without requiring title, text or `updatedAt`; a missing, malformed or
  different UUID raises `SourceError`.
- **Vikunja:** the task list leaves out tasks of archived projects, but a task stays
  readable by id after its project is archived. `get` therefore reads the task's
  `project_id` (a positive integer) and then the project. It answers `None` when the
  project answers 403 or 404 or has `is_archived: true`, and raises when the project
  answer is for another id, lacks a boolean `is_archived`, or cannot be read. Vikunja
  2.8.0 writes `is_archived` down to every descendant project when an ancestor is
  archived or unarchived, so the project's own flag covers archived ancestors.

## Paging guards

Paging never follows a URL from an answer (`next`, `nextPath`), and every scan runs on
one client per call, with cookies cleared before each request. A scan raises when:

- Outline's `pagination.total` or Paperless's `count` changes between pages, or a page
  holds other than `min(page size, total - already read)` records, including a total of 0
  with records or a total above 0 with too few;
- Vikunja's `x-pagination-total-pages` or `x-pagination-result-count` header is missing or
  not a number, the page count changes, the result count differs from the records in the
  answer (on every page, including an empty one), the answer is not a list (Vikunja 2.8.0
  sends `[]` when empty), a page before the last is shorter than the first, or 0 pages
  come with records;
- Karakeep's `nextCursor` is missing, not a short token of `[A-Za-z0-9._:+-]` or repeats,
  or a page that comes with a cursor holds other than the requested limit (Karakeep reads
  one row more than the limit and sends a cursor only when that row exists);
- the same id appears twice.

## Answers

Each answer is read only when all of these hold, else the call raises:

- status 200 (403 and 404 mean missing in `get`), no redirect;
- `Content-Type: application/json`, with no `charset` or `charset=utf-8`;
- no `Content-Encoding` other than `identity`, so nothing is decompressed;
- a `Content-Length`, when sent, of at most 8 MiB, checked before the body is read; the
  body is then read up to 8 MiB and no further;
- strict UTF-8, with no lone surrogate, whether raw or written as a `\u` escape;
- at most 100 000 JSON values, counted on the raw text before it is parsed;
- valid JSON with no repeated member name in any object, no `NaN` or `Infinity`, no number
  that overflows to infinity, no integer longer than 20 characters, and nesting shallow
  enough for Python's parser.

There is no partial result: one bad answer or record fails the whole scan or `get`.

## Limits and memory

| Constant | Value | Bound |
|---|---|---|
| `MAX_ITEMS` | 20 000 | Documents per source and scan; the sync job's own cap (`MAX_DOCUMENTS` in `sync.py`). A declared total above it fails before the records are read. |
| `MAX_SCAN_BYTES` | 128 MiB | Memory the kept documents of one scan take as Python objects (each dict and its strings, by `sys.getsizeof`), checked before each document is kept. Python stores a string at 1, 2 or 4 bytes per character, so text outside Latin-1 counts up to four times its length. |
| `MAX_TEXT_BYTES` | 1 MiB | UTF-8 bytes of one document's `text`. |
| `MAX_BODY_BYTES` | 8 MiB | One answer, as sent. |
| `MAX_JSON_VALUES` | 100 000 | JSON values in one answer. |

Reading one answer holds its bytes, then the decoded text (up to four bytes per
character), then the parsed values: measured at most 56 MiB for an 8 MiB answer. The
bound the tests check is one inventory plus nine times the answer cap plus 128 bytes per
JSON value: 128 + 72 + 12 MiB, about 212 MiB, under half of the sync job's 1 GiB memory
limit. The sync job scans its sources one after another (`sync_source` in `sync.py`), so
it holds one inventory at a time; the rest of the 1 GiB is left to its own passages and
vectors.

In practice `MAX_SCAN_BYTES` is the tighter cap for text-heavy sources: about 128 MiB of
Latin-1 text, or a quarter of that in characters outside the Basic Multilingual Plane,
per source and scan. For example, 2 500 Paperless documents averaging 50 KB of OCR text
fit, and 5 000 do not; such a source fails its scan with `<source> inventory is too large`
until the bound is raised together with the job's memory limit.

The answer cap applies to whole pages. With 10 records a page for Outline and Paperless
and up to 50 for Vikunja and Karakeep, a page of unusually long records can exceed 8 MiB
even when each record is under the 1 MiB text cap; the scan then fails with
`<source> answer is too large`.

### Timeouts

`TIMEOUT` is `httpx.Timeout(30.0)`: 30 seconds for each I/O step on its own, that is to
connect, for each read from the socket, for each write and to wait for a pooled
connection. It is not a deadline for a whole answer or scan. A source that keeps sending
at least one chunk every 30 seconds keeps an answer open until it reaches 8 MiB, and a
scan makes one such request per page. The sync job's own `activeDeadlineSeconds` (7200)
is the wall-clock bound on a sync run. There are no retries: the next sync tries again.

## Network policy

The pods that run `knowledge.sources` (the sync job and the API, which re-reads documents
with `get`) need:

- egress to the namespaces `notes` (TCP 3000), `paperless` (TCP 8000), `karakeep`
  (TCP 3000) and `vikunja` (TCP 3456), only for the sources that are enabled, plus DNS;
- an ingress rule in the source's own policy. `notes`, `karakeep` and `vikunja` admit only
  listed namespaces on those ports, so each needs one more peer for the `knowledge`
  namespace. `paperless` has no ingress policy.

Network policies match the container port, not the Service's port 80.

## Other limits

- Visibility is whatever the dedicated account can read. These are not per-user access
  rules.
- A document's visibility can change between syncs. `get` re-reads it, and for Vikunja
  its project, so a revoked, archived or deleted document answers `None`.
- Titles are cut to 256 characters. A document whose text exceeds 1 MiB fails its
  source's scan rather than being cut short.
- Vikunja's page size is capped by the server (`service.maxitemsperpage`, 50 by default).
  The pager uses whatever size the first page shows, and fails before reading on when the
  page count shows more than 20 000 tasks.
- Checked against the deployed versions: Outline 1.12.0, Paperless-ngx 3.4.2, Karakeep
  0.34.1 and Vikunja 2.8.0, from their public source at those tags.

## Tests

```sh
uv run --no-project --python 3.13 --with httpx==0.28.1 --with pytest \
  python -B -m pytest -p no:cacheprovider tests/test_sources.py
```

Run from `images/knowledge`. Most tests start a local HTTP server and send each adapter's
requests to it through an injected transport, keeping the in-cluster `Host` header;
a few use `httpx.MockTransport`. No test reaches a lab or public host. Synthetic Outline
records must carry `isCollectionDeleted` and the three dates, as Outline does.
