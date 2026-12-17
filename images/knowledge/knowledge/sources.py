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
import os
import re
from datetime import datetime
from html.parser import HTMLParser

import httpx

MAX_ITEMS = 50_000  # documents per source and scan
MAX_TEXT_BYTES = 1024 * 1024  # UTF-8 bytes of one document's text
MAX_BODY_BYTES = 32 * 1024 * 1024  # one HTTP answer
TIMEOUT = httpx.Timeout(30.0)

_TOKEN = re.compile(r"[\x21-\x7e]{8,512}")
_PATH_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")  # a contract id that is also one safe path segment
_NUMBER_ID = re.compile(r"[1-9][0-9]{0,17}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_OUTLINE_URL_ID = re.compile(r"[A-Za-z0-9]{10,15}")
_CURSOR = re.compile(r"[A-Za-z0-9._:+-]{1,200}")
_PAGES = re.compile(r"[0-9]{1,6}")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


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


def _line(value: str) -> str:
    return " ".join(_CONTROL.sub(" ", value).split())[:256]


def _stamp(value: str | None) -> str:
    if value is None:
        return ""
    if len(value) > 40:
        _fail()
    try:
        datetime.fromisoformat(value)
    except ValueError:
        _fail()
    return value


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
        self._headers = {"Authorization": f"{self.scheme} {token}", "Accept": self.accept}
        self._transport = transport

    def scan(self) -> list[dict]:
        docs, seen = [], set()
        with self._client() as client:
            for item in self._pages(client):
                doc = self._checked(item, scan=True)
                if doc["id"] in seen:
                    raise SourceError(f"{self.name} repeated a document while paging")
                seen.add(doc["id"])
                docs.append(doc)
                if len(docs) > MAX_ITEMS:
                    raise SourceError(f"{self.name} holds more than {MAX_ITEMS} documents")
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
            raise SourceError(f"{self.name} answered an invalid or oversized record") from None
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
                kind = reply.headers.get("content-type", "").split(";")[0].strip().lower()
                if kind != "application/json":
                    raise SourceError(f"{self.name} did not answer JSON")
                raw = bytearray()
                for chunk in reply.iter_bytes():
                    raw += chunk
                    if len(raw) > MAX_BODY_BYTES:
                        raise SourceError(f"{self.name} answer is too large")
                headers = reply.headers
        except httpx.HTTPError:
            raise SourceError(f"{self.name} is unavailable") from None
        try:
            return json.loads(raw), headers
        except (ValueError, RecursionError):
            raise SourceError(f"{self.name} answered malformed JSON") from None

    def _bad_paging(self):
        raise SourceError(f"{self.name} changed or broke paging")


class Outline(_Adapter):
    """Published, unarchived, undeleted documents in collections the key's user can read."""

    name, key, origin = "outline", "OUTLINE_API_KEY", "http://outline.notes.svc.cluster.local"
    ids, page = _UUID, 25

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
            if count != total or total > MAX_ITEMS or len(data) != min(self.page, total - offset):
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
        return data

    def _visible(self, item):
        _field(item, "publishedAt", str, optional=True)
        return (
            item.get("publishedAt") is not None
            and item.get("archivedAt") is None
            and item.get("deletedAt") is None
            and item.get("template") in (None, False)
        )

    def _document(self, item):
        id = _field(item, "id", str)
        if not _UUID.fullmatch(id):
            _fail()
        url_id = item.get("urlId")
        url = f"/doc/{url_id}" if isinstance(url_id, str) and _OUTLINE_URL_ID.fullmatch(url_id) else ""
        title, text = _field(item, "title", str), _field(item, "text", str)
        return _document(self.name, id, title, text, url, _field(item, "updatedAt", str))


class Paperless(_Adapter):
    """Documents the token's user may view (trash excluded by Paperless), with OCR text."""

    name, key, origin = "paperless", "PAPERLESS_API_TOKEN", "http://paperless.paperless.svc.cluster.local"
    scheme, accept = "Token", "application/json; version=10"
    ids, page = _NUMBER_ID, 25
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
            if count != total or total > MAX_ITEMS or len(results) != min(self.page, total - seen):
                self._bad_paging()
            yield from results
            seen, number = seen + len(results), number + 1

    def _one(self, client, id):
        answer = self._call(client, "GET", f"/api/documents/{id}/", params={"fields": self.fields}, missing=True)
        return None if answer is None else answer[0]

    def _document(self, item):
        id = _field(item, "id", int)
        if id < 1:
            _fail()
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
            count = headers.get("x-pagination-total-pages", "")
            if not _PAGES.fullmatch(count):
                raise SourceError(f"{self.name} answered without a page count")
            pages = int(count) if pages is None else pages
            if int(count) != pages or pages * self.page > MAX_ITEMS:
                self._bad_paging()
            if pages == 0:
                return None if answer in (None, []) else self._bad_paging()
            if type(answer) is not list or not answer or len(answer) > self.page:
                self._bad_paging()
            size = size or len(answer)
            if len(answer) > size or (number < pages and len(answer) != size):
                self._bad_paging()
            yield from answer
            number += 1

    def _one(self, client, id):
        answer = self._call(client, "GET", f"/api/v1/tasks/{id}", missing=True)
        return None if answer is None else answer[0]

    def _document(self, item):
        id = _field(item, "id", int)
        if id < 1:
            _fail()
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
            yield from items
            if cursor is None:
                return
            if type(cursor) is not str or not _CURSOR.fullmatch(cursor) or cursor in cursors or not items:
                self._bad_paging()
            cursors.add(cursor)
        raise SourceError(f"{self.name} holds more than {MAX_ITEMS} documents")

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
