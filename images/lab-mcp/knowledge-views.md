# Knowledge result views

`knowledge_search` and `knowledge_retrieve` can format the same ranked passages they already return. Omit the new arguments to keep the original response exactly. No additional tools, data sources, lookups, or provider calls are used to build a view. `knowledge_retrieve` still performs its usual reranking.

## Arguments and results

- `query`: required, nonblank, up to 512 characters after trimming. `sources`: unique enabled source names, default `[]` (all enabled). `limit`: integer from 1 to 10, default 5. The limit applies to the original ranked passages, **before** any filtering or grouping. Views can return fewer results; they do not refill the window.
- `document`: optional (omitted or `null`), or exactly `{"source":"outline","id":"sample-doc"}`. Copy `source` and `id` from a hit. Both match exactly and case-sensitively; IDs must match `[A-Za-z0-9._-]{1,128}`. If `sources` is nonempty, it must contain the document's source. This narrows the returned window only and cannot retrieve a document by ID. No match does not establish that a document is absent, hidden, or stale.
- `view: "hits"` (default) returns `{"hits":[...]}` in the original ranked order, with the optional `document` filter applied.
- `view: "context"` returns `{"view":"context","documents":[...]}`. Each group is `{"source":...,"id":...,"hits":[...]}` and represents one exact `(source, id)` pair. Groups appear in first-hit order; their passages keep rank order. Repeated exact passage text within a group keeps only the highest-ranked hit. An inconsistent title, link, or timestamp within a group is rejected rather than combined.
- `view: "timeline"` returns `{"view":"timeline","last_edits":[...]}` with the same group shape. It sorts by the original `updated_at` instant, newest first, keeping rank order for ties. It includes hits from enabled sources whose adapter actually provides a modification time (Outline, Paperless, Vikunja), and only timestamps with a full date and time, seconds, and a `Z` or `±HH:MM` offset (up to six fractional digits). Missing or ambiguous times are omitted. Karakeep is omitted because its returned timestamp may be the creation time. This is not event history or a search by date.

Every result retains the leading untrusted-evidence warning. Each nested hit is an unchanged citation: `source`, `id`, `title`, `text`, `url`, `updated_at`, and `score`. A blank `url` remains blank; no relationships or links are inferred. MCP rejects invalid arguments before sending any request. The whole backend reply is checked before filtering or grouping. The existing opt-in, enabled sources, and live source checks still determine which passages can be returned.

## Example

Arguments for `knowledge_search` (copy the document identity from a previous result):

```json
{"query":"sample procedure","sources":["outline"],"limit":5,"document":{"source":"outline","id":"sample-doc"},"view":"context"}
```

No configuration is added. The local loopback tests in `tests/test_knowledge_views.py` exercise both existing MCP tools without contacting any configured source.
