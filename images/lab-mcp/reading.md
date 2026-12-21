# Reading and checking lab data

## Warehouse results

`warehouse_query(sql, max_rows=100, max_cell=300)` returns tab-separated ClickHouse
rows. `max_cell` accepts integers from 1 to 8192 Unicode characters; an ellipsis
marks each cut cell. Zero and false are values, not empty cells. The 30,000-character
response cap includes the header and notices. Row truncation leaves whole rows, and
the cell notice counts only cells actually shown. An over-budget header keeps
only complete column names that fit and reports any rows omitted. For more data, narrow the
query, aggregate, or use an explicit `ORDER BY` and `LIMIT`/`OFFSET` in SQL.

## Reading an Outline note

`notes_read(id)` still returns the title and Markdown; `max_chars` and `start`
page through that view, with the link outside the window. Use at most one selector:

- `find` matches one exact, case-sensitive passage in the stored Markdown. `context`
  controls how many characters to include on either side (default 200, range 0–4000).
- `section` matches the source text of one column-zero `#` heading (one to six
  hashes), without the opening marker or any whitespace-separated closing hashes.
  It also recognizes a column-zero text line immediately above a column-zero
  Setext underline (`===` or `---`). The selection stops before the next
  recognized heading of equal or higher level. Headings in Outline callouts
  (`:::info` and other word styles, closed by `:::`), indented list content, and
  backtick or tilde fences do not match or end a section; their source remains
  in the excerpt. This is a scan of Outline Markdown, not a full Markdown parser.

Both selectors report misses and refuse ambiguous matches. The match or heading
offset refers to the normal title-plus-body view, not to the link or the excerpt.
Reuse the same selector and a displayed `start` to continue paging the selection,
or use that offset without a selector to read the normal view at that position.

## Checking a saved Outline note

`notes_write` creates, renames, replaces, appends to, or edits one literal
passage in a note. After the write acknowledges an ID, the tool reads back
that exact document. A verified result reports its revision and saved Markdown
length in Unicode characters. Verification requires the returned revision,
title and text to agree with read-back, and the requested fields to match
literally. Append verifies the old Markdown followed by the supplied text.
Start the appended text with a blank line to request a separate block; otherwise
Outline may join adjacent paragraphs. If Outline inserts a separator or otherwise
normalizes the Markdown, the tool reports the observed revision and length without
claiming an exact match.

Append and passage replacement read the previous revision and send it with the
update. This refuses concurrent saved changes before writing; it cannot detect
unsaved browser edits. Passage replacement still refuses missing or repeated
matches and rebuilds the affected note from Markdown. No mutation is retried.
If the write may have taken effect, inspect the exact document or collection
before making another change rather than replaying the request.

## Reading an internet page or PDF

`web_read` retries HTTP 429 or 503 at most once across the call, including the
PDF detection and download requests. A missing `Retry-After` gets a one-second
delay. A valid delay in seconds or HTTP-date (RFC 9110 §10.2.3) is honored up to
five seconds; a longer or malformed value returns the HTTP error without retrying.
Each attempt and redirect goes through the normal public-target check. The retry
does not apply to `web_download` or other tools and adds no proxy fallback.

## Filtering photos by person

`photos_by_person(person, limit=40, page=1)` still requests `IMAGE` assets.
`media_type` can also be `VIDEO`, `AUDIO`, or `OTHER`. `favorite=true` and
`favorite=false` are Immich metadata-search filters; omit `favorite` to leave
that field out of the request. Follow `page` when the server has a next page,
even when no assets were displayed on the current page.

`min_face_size` is a fraction from 0 to 1. It compares the visible area of the
requested person's largest face box to its own frame, not the image's largest
face of any person. Missing or unusable boxes are shown as unavailable without
a minimum, and counted separately from small boxes when a minimum is set.

The list marks Immich `duplicateId` values when present. `group_duplicates=true`
keeps the first otherwise eligible asset for each reported group on this page;
it does not group across pages, pick a group survivor, or imply that an unmarked
asset is unique. The response counts locally omitted results by reason.

Wire fields were checked in Immich v3.4.0's OpenAPI document, metadata search
service and repository/filter code, asset mapper, and face controller. The
tool intentionally keeps legacy page-based search (`nextPage`), supported at
that pin but deprecated upstream. Live behavior has not been verified.
