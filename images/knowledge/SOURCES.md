# Knowledge sources

`knowledge/sources.py` turns four opt-in household services into plain text documents for
the index. It is read-only, takes no URLs from configuration or from answers, and fails
closed: a scan either returns the whole inventory or raises `SourceError`.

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
| `id` | The source's own id: Outline UUID, Paperless and Vikunja positive integers, Karakeep id (`[A-Za-z0-9_-]`, at most 128). |
| `title` | Control characters removed, whitespace collapsed, at most 256 characters. |
| `text` | The whole indexed content: the title line, a blank line, then the body. Control characters other than tab and line breaks removed. At most 1 MiB of UTF-8; a larger document fails the scan. |
| `url` | A path relative to the source's own web address, built only from a checked id, or empty. Never a host, query or signed link. |
| `updated_at` | The source's ISO 8601 timestamp (at most 40 characters), or empty. |

`get(id)` returns `None` without a request for an id that cannot exist in that source,
and `None` when the source answers 403 or 404 or the document is no longer live. Any other
status, a redirect, a non-JSON answer, a malformed record or a different document raises.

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

Each key belongs to a dedicated account that sees only what may be indexed, and allows
reading only:

- **Outline:** an API key with the route scopes `/api/documents.list` and
  `/api/documents.info`. The account's collection memberships decide what is indexed.
- **Paperless:** a token of a user with view permission on documents and nothing else.
  Owner and object permissions decide what is indexed.
- **Karakeep:** an API key with the scope `bookmarks:read`. Only the key owner's own
  bookmarks are listed.
- **Vikunja:** an API token with only `tasks` → `read_all` and `read_one`. The token
  user's project shares decide what is indexed.

## What each source contributes

| Source | Calls | Included | Not included |
|---|---|---|---|
| Outline | `POST /api/documents.list` with `statusFilter: ["published"]`, sorted by `createdAt` ascending, `offset`/`limit` 25. `POST /api/documents.info` with `{"id"}`. Outline's RPC API reads with POST. | Published documents that are not archived, deleted or templates: title and Markdown text. Link `/doc/<urlId>`. | Drafts, archived, deleted, templates, comments, attachments. A listed record that is not live fails the scan; `get` answers `None` for it. |
| Paperless | `GET /api/documents/?page=N&page_size=25&ordering=id&fields=id,title,content,modified`. `GET /api/documents/<id>/?fields=…`. Paths end in `/`. | Title and OCR text (`content`) of documents the user may view. Paperless leaves trashed documents out. Link `/documents/<id>/details`. | Files, thumbnails, notes, tags, correspondents, custom fields, metadata. |
| Vikunja | `GET /api/v1/tasks?page=N&per_page=50&sort_by=id&order_by=asc`. `GET /api/v1/tasks/<id>`. | Title and description (HTML reduced to text, scripts and styles dropped) of every task, done or open, in the token user's unarchived projects. Link `/tasks/<id>`. | Comments, attachments, labels, assignees, dates, other metadata. |
| Karakeep | `GET /api/v1/bookmarks?limit=50&includeContent=false&sortOrder=asc[&cursor=…]`. `GET /api/v1/bookmarks/<id>?includeContent=false`. | The key owner's bookmarks: title (a link's stored title when the bookmark has none), the owner's note and the text of text bookmarks. Link `/dashboard/preview/<id>`. | Crawled page content, assets and their extracted text, AI summaries, tags, source URLs, images. Nothing is fetched from the bookmarked sites. |

## Paging guards

Paging never follows a URL from an answer (`next`, `nextPath`), and every scan runs on
one client per call, with cookies cleared before each request. A scan raises when:

- Outline's `pagination.total` or Paperless's `count` changes between pages, or a page
  holds other than the expected number of records;
- Vikunja's `x-pagination-total-pages` header is missing, not a number, or changes, a
  page before the last is shorter than the first, or a non-empty answer comes with 0
  pages (an empty answer may be `[]` or `null`);
- Karakeep's `nextCursor` is missing, not a short token of `[A-Za-z0-9._:+-]`, repeats,
  or comes with an empty page;
- the same id appears twice, more than 50 000 documents arrive, or one answer is larger
  than 32 MiB.

The 50 000 bound, the 1 MiB text cap and the 32 MiB answer cap are `MAX_ITEMS`,
`MAX_TEXT_BYTES` and `MAX_BODY_BYTES`. Requests time out after 30 seconds. There are no
retries: the next sync tries again.

## Network policy

The pods that run `knowledge.sources` (the sync job and the API, which re-reads documents
with `get`) need:

- egress to the namespaces `notes` (TCP 3000), `paperless` (TCP 8000), `karakeep`
  (TCP 3000) and `vikunja` (TCP 3456), only for the sources that are enabled, plus DNS;
- an ingress rule in the source's own policy. `notes`, `karakeep` and `vikunja` admit only
  listed namespaces on those ports, so each needs one more peer for the `knowledge`
  namespace. `paperless` has no ingress policy.

Network policies match the container port, not the Service's port 80.

## Limits

- Visibility is whatever the dedicated account can read. These are not per-user access
  rules.
- A document's visibility can change between syncs. `get` re-reads it, so a revoked,
  archived or deleted document answers `None`. Vikunja tasks in a project archived after
  the last sync stay readable until the next one.
- Titles are cut to 256 characters. A document whose text exceeds 1 MiB fails its
  source's scan rather than being cut short.
- Vikunja's page size is capped by the server (`service.maxitemsperpage`, 50 by default).
  The pager uses whatever size the first page shows.
- Checked against the deployed versions: Outline 1.12.0, Paperless-ngx 3.4.2, Karakeep
  0.34.1 and Vikunja 2.8.0, from their public source at those tags.

## Tests

```sh
uv run --no-project --python 3.13 --with httpx==0.28.1 --with pytest \
  python -B -m pytest -p no:cacheprovider tests/test_sources.py
```

Run from `images/knowledge`. The tests start a local HTTP server and send each adapter's
requests to it through an injected transport, keeping the in-cluster `Host` header. No
test reaches a lab or public host.
