# Reading and checking lab data

## Warehouse results

`warehouse_query(sql, max_rows=100, max_cell=300)` returns tab-separated ClickHouse
rows. `max_cell` accepts integers from 1 to 8192 Unicode characters; an ellipsis
marks each cut cell. Zero and false are values, not empty cells. The 30,000-character
response cap includes the header and notices. Row truncation leaves whole rows, and
the cell notice counts only cells actually shown. An over-budget header omits the
rows and keeps only complete column names that fit. For more data, narrow the
query, aggregate, or use an explicit `ORDER BY` and `LIMIT`/`OFFSET` in SQL.

## Reading an Outline note

`notes_read(id)` still returns the title and Markdown; `max_chars` and `start`
page through that view, with the link outside the window. Use at most one selector:

- `find` matches one exact, case-sensitive passage in the stored Markdown. `context`
  controls how many characters to include on either side (default 200, range 0–4000).
- `section` matches the exact source text of one top-level ATX or single-line
  Setext heading, without its Markdown heading marker. It returns that heading
  and its descendants, stopping before the next heading of equal or higher level.
  Backtick and tilde fences are not section boundaries.

Both selectors report misses and refuse ambiguous matches. The match or heading
offset refers to the normal title-plus-body view, not to the link or the excerpt.
Reuse the same selector and a displayed `start` to continue paging the selection,
or use that offset without a selector to read the normal view at that position.

## Reading an internet page or PDF

`web_read` retries HTTP 429 or 503 at most once across the call, including the
PDF detection and download requests. A missing `Retry-After` gets a one-second
delay. A valid delay in seconds or HTTP-date (RFC 9110 §10.2.3) is honored up to
five seconds; a longer or malformed value returns the HTTP error without retrying.
Each attempt and redirect goes through the normal public-target check. The retry
does not apply to `web_download` or other tools and adds no proxy fallback.
