"""Read-only source adapters for the knowledge index.

``sources(names)`` returns one adapter per requested source. ``adapter.scan()``
returns the complete inventory or raises ``SourceError``; ``adapter.get(id)``
returns the same document, ``None`` when the source says it is gone, hidden or
not live, and raises ``SourceError`` when the source cannot answer.

Each adapter calls one fixed in-cluster Service origin with its own dedicated
key, never follows redirects, links or cursors as URLs, and reads only the
fields it needs. Errors carry no bodies, ids, keys or exception details.
See SOURCES.md for routes, ports and limits.
"""

import json
import math
import os
import re
import sys
from html.parser import HTMLParser
from typing import NoReturn

import httpx

from knowledge.passages import valid_timestamp

MAX_ITEMS = 20_000  # documents per source and scan, the sync job's own cap
MAX_SCAN_BYTES = 128 * 1024 * 1024  # memory held by one scan's documents (dicts and strings)
MAX_TEXT_BYTES = 1024 * 1024  # UTF-8 bytes of one document's text
MAX_BODY_BYTES = 8 * 1024 * 1024  # one HTTP answer as sent; only identity encoding is read
MAX_JSON_VALUES = 100_000  # JSON values in one answer, counted before it is decoded
TIMEOUT = httpx.Timeout(30.0)  # per I/O step (connect, each read, each write, pool wait), not per answer

_TOKEN = re.compile(r"[\x21-\x7e]{8,512}")
_PATH_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")  # a contract id that is also one safe path segment
_NUMBER_ID = re.compile(r"[1-9][0-9]{0,17}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_OUTLINE_URL_ID = re.compile(r"[A-Za-z0-9]{10,15}")
_CURSOR = re.compile(r"[A-Za-z0-9._:+-]{1,200}")
_PAGES = re.compile(r"[0-9]{1,6}")
_MOMENT = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])"
)
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")
_DIGITS = re.compile(r"[0-9]{1,15}")
_JSON_STRING = re.compile(r'"(?:[^"\\]++|\\.)*+"?', re.DOTALL)  # possessive: one linear pass, never retried
_SURROGATE = re.compile("[\ud800-\udfff]")


class SourceError(Exception):
    """The source gave no usable answer; callers must fail closed."""


class _Invalid(Exception):
    """A record broke the expected shape; reported as a SourceError."""


def sources(names: list[str], *, transport: httpx.BaseTransport | None = None) -> dict:
    """Adapters for exactly the requested sources, each with its own key from the env."""
    if not isinstance(names, list) or not all(isinstance(n, str) and n in ADAPTERS for n in names):
        raise ValueError("sources must be a list of known source names")
    if len(set(names)) != len(names):
        raise ValueError("sources must not repeat a name")
    return {name: ADAPTERS[name](_key(ADAPTERS[name].key), transport) for name in names}


def _key(variable: str) -> str:
    value = os.environ.get(variable, "")
    if not _TOKEN.fullmatch(value):
        raise ValueError(f"{variable} is not set to a usable key")
    return value


def _field(item, key: str, kind: type, optional: bool = False):
    value = item.get(key) if isinstance(item, dict) else _fail()
    if value is None and optional:
        return None
    if type(value) is not kind:
        _fail()
    return value


def _fail():
    raise _Invalid


def _number(item, key: str) -> int:
    """A positive integer id that _NUMBER_ID also admits, so get() can read what scan() returns."""
    value = _field(item, key, int)
    if not 1 <= value < 10**18:
        _fail()
    return value


def _line(value: str) -> str:
    return " ".join(_CONTROL.sub(" ", value).split())[:256]


def _stamp(value: str | None) -> str:
    """A display timestamp under the shared rule; upstream null means none, but "" is malformed."""
    if value is None:
        return ""
    if value == "" or not valid_timestamp(value):
        _fail()
    return value


def _moment(item, key: str) -> str | None:
    """A required field that is null or a full ISO 8601 timestamp with a zone."""
    if not isinstance(item, dict) or key not in item:
        _fail()
    value = item[key]
    if value is None:
        return None
    if type(value) is not str or not _MOMENT.fullmatch(value):
        _fail()
    return _stamp(value)


def _json_values(text: str) -> int:
    """Upper bound of the values a JSON text decodes to, found without decoding it."""
    skeleton = _JSON_STRING.sub("", text)
    return 1 + sum(skeleton.count(mark) for mark in ",:[{")


def _members(pairs: list) -> dict:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("duplicate member")
    return found


def _constant(name: str):
    raise ValueError("non-finite number")


def _float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite number")
    return value


def _int(text: str) -> int:
    if len(text) > 20:
        raise ValueError("oversized integer")
    return int(text)


def _no_surrogates(value) -> None:
    """Lone UTF-16 surrogates can only come from \\u escapes; they are not text."""
    stack = [value]
    while stack:
        item = stack.pop()
        if type(item) is str:
            if _SURROGATE.search(item):
                raise ValueError("lone surrogate")
        elif type(item) is dict:
            stack.extend(item)
            stack.extend(item.values())
        elif type(item) is list:
            stack.extend(item)


def _utf8_json(kind: str) -> bool:
    """application/json with no charset, or charset=utf-8."""
    media, *params = kind.split(";")
    if media.strip().lower() != "application/json":
        return False
    for param in params:
        key, _, value = param.partition("=")
        if key.strip().lower() == "charset" and value.strip().strip('"').lower() != "utf-8":
            return False
    return True


def _held(doc: dict) -> int:
    """Memory a document holds: its dict and its strings, which widen for non-Latin-1 text."""
    return sys.getsizeof(doc) + sum(sys.getsizeof(value) for value in doc.values())


def _document(source: str, id: str, title: str | None, body: str, url: str, updated: str | None) -> dict:
    title = _line(title or "")
    text = "\n\n".join(part for part in (title, _CONTROL.sub("", body).strip()) if part)
    if len(text.encode()) > MAX_TEXT_BYTES:
        _fail()
    return {"source": source, "id": id, "title": title, "text": text, "url": url, "updated_at": _stamp(updated)}


class _Text(HTMLParser):
    """Visible text of rich-text HTML, one line per block."""

    BLOCKS = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.hidden = [], 0

    def handle_starttag(self, tag, attrs):
        self.hidden += tag in ("script", "style")
        self.parts.append("\n" if tag in self.BLOCKS else "")

    def handle_endtag(self, tag):
        self.hidden -= tag in ("script", "style") and self.hidden > 0
        self.parts.append("\n" if tag in self.BLOCKS else "")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _html_text(html: str) -> str:
    parser = _Text()
    parser.feed(html)
    parser.close()
    lines = (" ".join(line.split()) for line in "".join(parser.parts).splitlines())
    return "\n".join(line for line in lines if line)


class _Adapter:
    name = key = origin = ""
    scheme, accept = "Bearer", "application/json"
    ids = _PATH_ID

    def __init__(self, token: str, transport: httpx.BaseTransport | None = None):
        self._headers = {"Authorization": f"{self.scheme} {token}", "Accept": self.accept, "Accept-Encoding": "identity"}
        self._transport = transport

    def scan(self) -> list[dict]:
        docs, seen, held = [], set(), 0
        with self._client() as client:
            for item in self._pages(client):
                doc = self._checked(item, scan=True)
                if doc["id"] in seen:
                    raise SourceError(f"{self.name} repeated a document while paging")
                if len(docs) >= MAX_ITEMS:
                    self._too_many()
                held += _held(doc)
                if held > MAX_SCAN_BYTES:
                    raise SourceError(f"{self.name} inventory is too large") from None
                seen.add(doc["id"])
                docs.append(doc)
        return docs

    def get(self, id: str) -> dict | None:
        if not isinstance(id, str) or not self.ids.fullmatch(id):
            return None
        with self._client() as client:
            item = self._one(client, id)
        doc = None if item is None else self._checked(item, scan=False)
        if doc is not None and doc["id"] != id:
            raise SourceError(f"{self.name} answered another document")
        return doc

    def _checked(self, item, scan: bool) -> dict | None:
        try:
            visible = self._visible(item)
            doc = self._document(item) if visible else None
        except _Invalid:
            self._invalid()
        if doc is None and scan:
            raise SourceError(f"{self.name} listed a record that is not live")
        return doc

    def _visible(self, item) -> bool:
        return True

    def _client(self) -> httpx.Client:
        return httpx.Client(
            base_url=self.origin,
            headers=self._headers,
            transport=self._transport,
            timeout=TIMEOUT,
            follow_redirects=False,
            trust_env=False,
        )

    def _call(self, client, method, path, *, params=None, body=None, missing=False):
        """Decoded JSON and headers of a 200 answer, or None for 403/404 when ``missing``."""
        client.cookies.clear()
        try:
            with client.stream(method, path, params=params, json=body) as reply:
                if missing and reply.status_code in (403, 404):
                    return None
                if reply.status_code != 200:
                    raise SourceError(f"{self.name} answered HTTP {reply.status_code}")
                if not _utf8_json(reply.headers.get("content-type", "")):
                    raise SourceError(f"{self.name} did not answer UTF-8 JSON") from None
                if reply.headers.get("content-encoding", "identity").strip().lower() != "identity":
                    raise SourceError(f"{self.name} answered an encoded body") from None
                length = reply.headers.get("content-length")
                if length is not None and not (_DIGITS.fullmatch(length) and int(length) <= MAX_BODY_BYTES):
                    self._too_large()
                raw = bytearray()
                # identity only (checked above), so iter_bytes() hands over the bytes as sent;
                # unlike iter_raw() it also reads answers a transport has already loaded
                for chunk in reply.iter_bytes():
                    raw += chunk
                    if len(raw) > MAX_BODY_BYTES:
                        self._too_large()
                headers = reply.headers
        except httpx.HTTPError:
            raise SourceError(f"{self.name} is unavailable") from None
        text = self._text(raw)
        del raw  # the decoded text replaces the raw bytes before parsing allocates
        return self._parse(text), headers

    def _text(self, raw: bytearray) -> str:
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            self._malformed()

    def _parse(self, text: str):
        """Strict JSON: no duplicate members, finite numbers, no lone surrogates, bounded size."""
        if _json_values(text) > MAX_JSON_VALUES:
            self._too_large()
        try:
            data = json.loads(
                text, object_pairs_hook=_members, parse_constant=_constant, parse_float=_float, parse_int=_int
            )
            _no_surrogates(data)
        except (ValueError, RecursionError):
            self._malformed()
        return data

    def _malformed(self) -> NoReturn:
        raise SourceError(f"{self.name} answered malformed JSON") from None

    def _too_large(self) -> NoReturn:
        raise SourceError(f"{self.name} answer is too large") from None

    def _too_many(self) -> NoReturn:
        raise SourceError(f"{self.name} holds more than {MAX_ITEMS} documents") from None

    def _bad_paging(self):
        raise SourceError(f"{self.name} changed or broke paging")

    def _invalid(self):
        raise SourceError(f"{self.name} answered an invalid or oversized record") from None


class Outline(_Adapter):
    """Published, unarchived, undeleted documents in collections the key's user can read."""

    name, key, origin = "outline", "OUTLINE_API_KEY", "http://outline.notes.svc.cluster.local"
    ids, page = _UUID, 10

    def _pages(self, client):
        offset, total = 0, None
        while total is None or offset < total:
            answer, _ = self._call(
                client,
                "POST",
                "/api/documents.list",
                body={"statusFilter": ["published"], "sort": "createdAt", "direction": "ASC", "offset": offset, "limit": self.page},
            )
            data, count = self._page(answer)
            total = count if total is None else total
            if total > MAX_ITEMS:
                self._too_many()
            if count != total or len(data) != min(self.page, total - offset):
                self._bad_paging()
            yield from data
            offset += len(data)

    def _page(self, answer):
        data = answer.get("data") if isinstance(answer, dict) else None
        pagination = answer.get("pagination") if isinstance(answer, dict) else None
        count = pagination.get("total") if isinstance(pagination, dict) else None
        if type(data) is not list or type(count) is not int or count < 0:
            raise SourceError(f"{self.name} answered an invalid page")
        return data, count

    def _one(self, client, id):
        answer = self._call(client, "POST", "/api/documents.info", body={"id": id}, missing=True)
        if answer is None:
            return None
        data = answer[0].get("data") if isinstance(answer[0], dict) else None
        if not isinstance(data, dict):
            raise SourceError(f"{self.name} answered an invalid record")
        # A hidden document only establishes absence if it is the one requested.
        try:
            returned_id = self._document_id(data)
        except _Invalid:
            self._invalid()
        if returned_id != id:
            raise SourceError(f"{self.name} answered another document") from None
        return data

    def _visible(self, item):
        """Published, not archived, not deleted, not in a deleted collection.

        Outline sends all three dates (null or an ISO timestamp) and
        isCollectionDeleted to signed-in readers; any of them missing or
        malformed makes the record invalid rather than live or gone.
        """
        published, archived, deleted = (_moment(item, key) for key in ("publishedAt", "archivedAt", "deletedAt"))
        if "isCollectionDeleted" not in item or type(item["isCollectionDeleted"]) is not bool:
            _fail()
        if "template" in item and type(item["template"]) is not bool:
            _fail()
        gone = item["isCollectionDeleted"] or item.get("template", False)
        return published is not None and archived is None and deleted is None and not gone

    @staticmethod
    def _document_id(item) -> str:
        id = _field(item, "id", str)
        if not _UUID.fullmatch(id):
            _fail()
        return id

    def _document(self, item):
        id = self._document_id(item)
        url_id = item.get("urlId")
        url = f"/doc/{url_id}" if isinstance(url_id, str) and _OUTLINE_URL_ID.fullmatch(url_id) else ""
        title, text = _field(item, "title", str), _field(item, "text", str)
        return _document(self.name, id, title, text, url, _field(item, "updatedAt", str))


class Paperless(_Adapter):
    """Documents the token's user may view (trash excluded by Paperless), with OCR text."""

    name, key, origin = "paperless", "PAPERLESS_API_TOKEN", "http://paperless.paperless.svc.cluster.local"
    scheme, accept = "Token", "application/json; version=10"
    ids, page = _NUMBER_ID, 10
    fields = "id,title,content,modified"

    def _pages(self, client):
        number, seen, total = 1, 0, None
        while total is None or seen < total:
            params = {"page": number, "page_size": self.page, "ordering": "id", "fields": self.fields}
            answer, _ = self._call(client, "GET", "/api/documents/", params=params)
            results = answer.get("results") if isinstance(answer, dict) else None
            count = answer.get("count") if isinstance(answer, dict) else None
            if type(results) is not list or type(count) is not int or count < 0:
                raise SourceError(f"{self.name} answered an invalid page")
            total = count if total is None else total
            if total > MAX_ITEMS:
                self._too_many()
            if count != total or len(results) != min(self.page, total - seen):
                self._bad_paging()
            yield from results
            seen, number = seen + len(results), number + 1

    def _one(self, client, id):
        answer = self._call(client, "GET", f"/api/documents/{id}/", params={"fields": self.fields}, missing=True)
        return None if answer is None else answer[0]

    def _document(self, item):
        id = _number(item, "id")
        title, content = _field(item, "title", str), _field(item, "content", str)
        return _document(self.name, str(id), title, content, f"/documents/{id}/details", _field(item, "modified", str))


class Vikunja(_Adapter):
    """Tasks in the unarchived projects the token's user can read, done or not."""

    name, key, origin = "vikunja", "VIKUNJA_API_TOKEN", "http://vikunja.vikunja.svc.cluster.local"
    ids, page = _NUMBER_ID, 50

    def _pages(self, client):
        number, pages, size = 1, None, None
        while pages is None or number <= pages:
            params = {"page": number, "per_page": self.page, "sort_by": "id", "order_by": "asc"}
            answer, headers = self._call(client, "GET", "/api/v1/tasks", params=params)
            count, rows = (headers.get(f"x-pagination-{h}", "") for h in ("total-pages", "result-count"))
            if not (_PAGES.fullmatch(count) and _PAGES.fullmatch(rows)):
                raise SourceError(f"{self.name} answered without page or result counts")
            pages = int(count) if pages is None else pages
            if int(count) != pages or type(answer) is not list or len(answer) != int(rows) or len(answer) > self.page:
                self._bad_paging()
            if pages == 0:
                return None if not answer else self._bad_paging()
            size = size or len(answer)  # the server caps per_page (service.maxitemsperpage)
            if not answer or len(answer) > size or (number < pages and len(answer) != size):
                self._bad_paging()
            if (pages - 1) * size >= MAX_ITEMS:  # at least (pages - 1) * size + 1 tasks
                self._too_many()
            yield from answer
            number += 1

    def get(self, id: str) -> dict | None:
        if not isinstance(id, str) or not self.ids.fullmatch(id):
            return None
        with self._client() as client:
            answer = self._call(client, "GET", f"/api/v1/tasks/{id}", missing=True)
            if answer is None:
                return None
            task = answer[0]
            try:
                doc = self._document(task)
            except _Invalid:
                self._invalid()
            if doc["id"] != id:
                raise SourceError(f"{self.name} answered another document") from None
            return doc if self._project_is_live(client, task["project_id"]) else None

    def _project_is_live(self, client, project: int) -> bool:
        """Vikunja serves tasks by id even in archived projects, unlike its task list.

        Vikunja 2.8.0 propagates is_archived to descendants, so the project's
        own flag also covers archived ancestors.
        """
        found = self._call(client, "GET", f"/api/v1/projects/{project}", missing=True)
        if found is None:
            return False
        live = found[0]
        if not (isinstance(live, dict) and type(live.get("id")) is int and live["id"] == project):
            self._invalid()
        if type(live.get("is_archived")) is not bool:
            self._invalid()
        return not live["is_archived"]

    def _document(self, item):
        id = _number(item, "id")
        _number(item, "project_id")
        title, description = _field(item, "title", str), _field(item, "description", str)
        updated = _field(item, "updated", str)
        return _document(self.name, str(id), title, _html_text(description), f"/tasks/{id}", updated)


class Karakeep(_Adapter):
    """Bookmarks owned by the key's user: their title, note and saved text, never crawled pages."""

    name, key, origin = "karakeep", "KARAKEEP_API_KEY", "http://karakeep.karakeep.svc.cluster.local"
    page = 50

    def _pages(self, client):
        cursor, cursors = None, set()
        for _ in range(MAX_ITEMS // self.page + 1):
            params = {"limit": self.page, "includeContent": "false", "sortOrder": "asc"}
            if cursor is not None:
                params["cursor"] = cursor
            answer, _ = self._call(client, "GET", "/api/v1/bookmarks", params=params)
            if not isinstance(answer, dict) or "nextCursor" not in answer:
                raise SourceError(f"{self.name} answered an invalid page")
            items, cursor = answer.get("bookmarks"), answer["nextCursor"]
            if type(items) is not list or len(items) > self.page:
                raise SourceError(f"{self.name} answered an invalid page")
            # Karakeep reads limit + 1 rows and sends a cursor only for the extra row,
            # so a page that comes with a cursor holds exactly the limit.
            if cursor is not None and len(items) != self.page:
                self._bad_paging()
            yield from items
            if cursor is None:
                return
            if type(cursor) is not str or not _CURSOR.fullmatch(cursor) or cursor in cursors:
                self._bad_paging()
            cursors.add(cursor)
        self._too_many()

    def _one(self, client, id):
        answer = self._call(client, "GET", f"/api/v1/bookmarks/{id}", params={"includeContent": "false"}, missing=True)
        return None if answer is None else answer[0]

    def _document(self, item):
        id = _field(item, "id", str)
        if not _PATH_ID.fullmatch(id):
            _fail()
        content = _field(item, "content", dict)
        kind = _field(content, "type", str)
        title = _field(item, "title", str, optional=True)
        if not title and kind == "link":
            title = _field(content, "title", str, optional=True)
        note = _field(item, "note", str, optional=True) or ""
        saved = _field(content, "text", str) if kind == "text" else ""
        body = "\n\n".join(part for part in (note.strip(), saved.strip()) if part)
        updated = _field(item, "modifiedAt", str, optional=True) or _field(item, "createdAt", str)
        return _document(self.name, id, title, body, f"/dashboard/preview/{id}", updated)


ADAPTERS = {adapter.name: adapter for adapter in (Outline, Paperless, Karakeep, Vikunja)}
