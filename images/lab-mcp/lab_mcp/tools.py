"""The tools. Each is a plain async function; app.py registers them all.

Two kinds live here. The named tools (notes_search, task_save, ...) cover
what gets asked every day, with small inputs and short text answers.
api_call reaches everything else a service's API offers, and api_find says
what that is.
"""

from __future__ import annotations

import asyncio
import html
import json
import mimetypes
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from . import core, freshness, services
from .core import ToolError, clip
from .services import SERVICES, ask, env

TOOLS: list[Any] = []


def tool(fn: Any) -> Any:
    TOOLS.append(fn)
    return fn


def _strip_tags(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text or "")).strip()


def _obj(value: Any, what: str) -> Any:
    """Small models often send an object as a JSON string. Take both."""
    if isinstance(value, str):
        if not value.strip():
            return None
        try:
            return json.loads(value)
        except ValueError:
            raise ToolError(f"{what} must be a JSON object, like {{\"key\": \"value\"}}")
    return value


def _one_line(text: Any, width: int = 220) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= width else flat[: width - 1] + "…"


# --- finding your way ---------------------------------------------------------


@tool
async def lab_services() -> str:
    """List the home server's services, which tools reach each one, and how files move in and out. Start here when unsure."""
    lines = ["Services (use the name with api_call and api_find):"]
    for s in SERVICES.values():
        state = "" if s.enabled else "  [not set up yet]"
        mode = " (read only)" if s.read_only else ""
        lines.append(f"- {s.name}: {s.title}, {s.about}{mode}{state}")
    lines += [
        "",
        "Also: warehouse_* tools read the data warehouse (ClickHouse) that collects every service's data; "
        "warehouse_freshness says whether Telegram, Garmin and Home Assistant synced and whether the warehouse "
        "rebuilt, from the jobs' receipts and the newest build, and calls anything not proved UNKNOWN; "
        "web_search, web_read and web_download reach the internet; media_download saves video or audio from a link.",
        "",
        "metrics_query asks Prometheus (metrics) one instant or range query and gives compact rows. "
        "notes_backlinks lists the wiki documents that link to one document; notes_archive previews an archive "
        "and archives a document, with everything under it, only with its confirm phrase. files_inspect checks a "
        "workspace file's size and SHA-256 and reads every member of a ZIP or 3MF without extracting anything.",
        "",
        "3D models: sculta_spec reads the modeling language; sculta_eval runs a script and reports each part; "
        "sculta_inspect measures a script or a .glb/.obj/.stl file; sculta_preview renders a PNG; sculta_export "
        "writes 3MF, STL, STEP, GLB, OBJ or SVG; sculta_process converts, scales, centers or decimates a mesh file. "
        "Everything is in mm unless unit= says otherwise. The model library (Manyfold): models_search and models_get "
        "find a saved design and its source code; models_verify re-reads saved files and compares their sha256 "
        "(read only, safe to repeat). Only models_save (a new revision as source, 3MF and preview), models_package_save "
        "(a package: source, params, qa, preview and 1 to 8 exports, then a manifest that pins each by sha256) and "
        "models_preview (with a workspace PNG, add and select a cover or replace the selected standalone PNG) write to "
        "the model library, and only when the server allows saving; models_package_save needs "
        "MANYFOLD_PACKAGE_SAVE_ENABLED=true as well as MANYFOLD_SAVE_ENABLED=true. models_package_verify re-reads a "
        "package by its manifest's sha256 (read only, safe to repeat). Omit file from models_preview to inspect the "
        "selected cover without writing; api_call on models stays read only.",
        "",
        *([geometry.SERVICE_NOTE, ""] if geometry.enabled() else []),
        *([knowledge.SERVICE_NOTE, ""] if knowledge.enabled() else []),
        "Files: tools that produce a file save it in a scratch workspace on the server (files_list shows it). "
        f"The person downloads one with GET {core.PUBLIC_URL}/files/NAME and uploads one with "
        f"PUT {core.PUBLIC_URL}/files/NAME, both with the same Authorization header as this server. "
        f"Files are deleted after {core.KEEP_SECONDS // 3600} hours.",
    ]
    return "\n".join(lines)


@tool
async def api_find(service: str, keyword: str = "") -> str:
    """Look up how to use a service's API before calling api_call. With no keyword: the service's guide (main endpoints, examples). With a keyword: matching endpoints, e.g. api_find("documents", "tag")."""
    svc = services.get(service)
    word = keyword.strip().lower()
    if not word:
        return svc.guide()
    lines: list[str] = []
    if svc.openapi:
        try:
            for op in await services.operations(svc):
                haystack = f"{op['path']} {op['summary']} {op['id']} {op['tags']}".lower()
                if all(part in haystack for part in word.split()):
                    extra = ""
                    if op["query"]:
                        extra += f" | query: {', '.join(op['query'])}"
                    if op["body"]:
                        extra += f" | body: {', '.join(op['body'])}"
                    lines.append(f"{op['method']} {op['path']}: {op['summary']}{extra}")
        except (ToolError, ValueError) as exc:
            lines.append(f"(could not read the API description: {exc})")
    guide_hits = [line for line in svc.guide().splitlines() if word in line.lower()]
    if len(lines) > 40:
        lines = lines[:40] + [f"... {len(lines) - 40} more; use a narrower keyword"]
    if guide_hits:
        lines += ["", "From the guide:"] + guide_hits[:20]
    return "\n".join(lines) if lines else f"Nothing matches {keyword!r}. Call api_find({svc.name!r}) for the guide."


@tool
async def api_call(
    service: str,
    method: str,
    path: str,
    query: dict[str, Any] | str | None = None,
    body: Any = None,
    form: dict[str, Any] | str | None = None,
    files: dict[str, Any] | str | None = None,
    save_as: str = "",
    max_chars: int = core.DEFAULT_CHARS,
    start: int = 0,
) -> str:
    """Call any endpoint of a lab service's API, already signed in. Use api_find first to learn the path.

    service: a name from lab_services. method: GET, POST, PUT, PATCH or DELETE.
    path: the endpoint, starting with /, relative to the service's API root.
    query: URL parameters. body: a JSON body. form: form fields (for uploads).
    files: upload workspace files, as {"form field": "file name"} or a list of names.
    save_as: save the answer as this workspace file instead of returning it.
    A non-text answer (image, PDF, zip) is always saved to the workspace.
    """
    svc = services.get(service)
    query, body, form, files = _obj(query, "query"), _obj(body, "body"), _obj(form, "form"), _obj(files, "files")
    for what, value in (("query", query), ("form", form), ("files", files)):
        if value is not None and not isinstance(value, dict):
            raise ToolError(f"{what} must be a JSON object")
    opened = []
    upload = []
    try:
        for field_name, names in (files or {}).items():
            for name in names if isinstance(names, list) else [names]:
                file_path = core.work_path(str(name), must_exist=True)
                handle = file_path.open("rb")
                opened.append(handle)
                kind = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
                upload.append((field_name, (file_path.name, handle, kind)))
        reply = await services.call(
            svc, method, path, params=query, json_body=body, data=form,
            files=upload or None, save_as=save_as or None, timeout=600 if upload or save_as else None,
        )
    finally:
        for handle in opened:
            handle.close()
    if reply.saved:
        return f"HTTP {reply.status}. Saved {core.describe(reply.saved)}"
    text = reply.text or ""
    try:
        text = json.dumps(json.loads(text), ensure_ascii=False, separators=(",", ":"))
    except ValueError:
        pass
    hint = ""
    if reply.status == 404:
        root = core.httpx.URL(svc.url).path.rstrip("/")
        endpoint = path.split("?", 1)[0]
        if root and (endpoint == root or endpoint.startswith(root + "/")):
            relative = path[len(root):]
            if not relative.startswith("/"):
                relative = "/" + relative
            hint = (f"[paths are relative to {svc.name}'s API root, which already ends in {root}: "
                    f'try {relative}. api_find("{svc.name}") lists the endpoints.]\n')
    return f"HTTP {reply.status}\n{hint}{clip(text, max_chars, start)}"


# --- the warehouse --------------------------------------------------------------


async def _clickhouse(sql: str) -> dict[str, Any]:
    if not env("CLICKHOUSE_PASSWORD"):
        raise ToolError("the warehouse has no password set on the server yet, so it cannot be used.")
    response = await core.client().post(
        services.CLICKHOUSE_URL,
        params={"default_format": "JSONCompact"},
        content=sql.encode(),
        headers={
            "X-ClickHouse-User": env("CLICKHOUSE_USER") or "labmcp",
            "X-ClickHouse-Key": env("CLICKHOUSE_PASSWORD"),
        },
        timeout=90,
    )
    if response.status_code != 200:
        raise ToolError(f"ClickHouse refused the query: {response.text.strip()[:800]}")
    try:
        return response.json()
    except ValueError:
        return {"meta": [{"name": "result"}], "data": [[response.text.strip()]], "rows": 1}


def _table(result: dict[str, Any], max_rows: int, cell_width: int = 300) -> str:
    names = [column["name"] for column in result.get("meta", [])]
    rows = result.get("data", [])
    table_width = 30000
    header = "\t".join(names)

    def cut_header(row_notice: str = "") -> str:
        notice = f"[column names cut at {table_width} characters; select fewer columns]"
        if row_notice:
            notice += f"\n{row_notice}"
        boundary = header.rfind("\t", 0, table_width - len(notice))
        return f"{header[:boundary]}\n{notice}" if boundary > 0 else notice

    if len(header) > table_width:
        return cut_header(f"[0 of {len(rows)} rows shown because the header exceeded the response budget]" if rows else "")
    lines = [header]
    size, cells_cut = len(header), 0
    row_cuts = []
    budget_cut = False
    for row in rows[:max_rows]:
        cells = [
            json.dumps(v, ensure_ascii=False) if isinstance(v, (bool, dict, list))
            else "" if v is None else " ".join(str(v).split())
            for v in row
        ]
        line = "\t".join(v if len(v) <= cell_width else v[:cell_width - 1] + "…" for v in cells)
        if size + 1 + len(line) > table_width:
            budget_cut = True
            break
        lines.append(line)
        size += 1 + len(line)
        row_cuts.append(sum(len(v) > cell_width for v in cells))
        cells_cut += row_cuts[-1]

    # Reserve space for the actual notices, counting only cells in rows we keep.
    while True:
        shown = len(row_cuts)
        notices = []
        if cells_cut:
            label = "cell" if cells_cut == 1 else "cells"
            notices.append(f"[{cells_cut} {label} cut at {cell_width} characters, marked …; "
                           "select a substring or a narrower column to read one whole]")
        if budget_cut:
            notices.append(f"[output cut after {shown} of {len(rows)} rows at {table_width} characters; "
                           "add LIMIT/OFFSET, fewer columns or aggregate]")
        elif shown < len(rows):
            notices.append(f"[{len(rows) - shown} more rows not shown; add LIMIT/OFFSET or aggregate]")
        if size + sum(len(notice) + 1 for notice in notices) <= table_width:
            return "\n".join(lines + notices)
        if not shown:
            return cut_header(notices[-1])
        size -= len(lines.pop()) + 1
        cells_cut -= row_cuts.pop()
        budget_cut = True


@tool
async def warehouse_tables(search: str = "") -> str:
    """List the data warehouse's tables with their descriptions. The warehouse holds data from every lab service (photos, location, fitness, tasks, messages, searches, 3D prints, logs...). `search` filters by name or description."""
    result = await _clickhouse(
        "SELECT concat(database, '.', name) AS table, total_rows AS rows, comment FROM system.tables "
        "WHERE database NOT IN ('system', 'INFORMATION_SCHEMA', 'information_schema') ORDER BY database, name"
    )
    word = search.strip().lower()
    rows = [r for r in result["data"] if not word or word in f"{r[0]} {r[2]}".lower()]
    if not rows:
        return f"No table matches {search!r}."
    return "\n".join(f"{r[0]} ({r[1] or 0} rows): {_one_line(r[2], 200)}" for r in rows[:300])


@tool
async def warehouse_columns(table: str) -> str:
    """Show a warehouse table's columns, types and descriptions. `table` is database.table, for example ods.vikunja_tasks."""
    database, _, name = table.strip().partition(".")
    if not name or not re.fullmatch(r"\w+", database) or not re.fullmatch(r"\w+", name):
        raise ToolError("give the table as database.table")
    result = await _clickhouse(
        f"SELECT name, type, comment FROM system.columns WHERE database = '{database}' AND table = '{name}' ORDER BY position"
    )
    if not result["data"]:
        raise ToolError(f"no table {table}; see warehouse_tables")
    return "\n".join(f"{r[0]}  {r[1]}  {_one_line(r[2], 160)}".rstrip() for r in result["data"])


@tool
async def warehouse_query(sql: str, max_rows: int = 100, max_cell: int = 300) -> str:
    """Run one read-only SQL query (ClickHouse dialect) and get tab-separated rows. Check warehouse_tables and warehouse_columns first; use LIMIT or aggregate. `max_cell` (1–8192, default 300) caps each cell; the entire response is capped at 30,000 characters."""
    if type(max_cell) is not int or not 1 <= max_cell <= 8192:
        raise ToolError("max_cell must be an integer from 1 to 8192")
    result = await _clickhouse(sql.strip().rstrip(";"))
    return _table(result, max(1, min(int(max_rows), 1000)), max_cell)


@tool
async def warehouse_freshness(source: str = "") -> str:
    """Whether each source synced and whether the warehouse rebuilt, judged against the warehouse's own clock (UTC). `source`: telegram, garmin, homeassistant, warehouse, or empty for all. Each line gives a health (OK, PARTIAL, LATE, STALE, FAILING or UNKNOWN) led by the newest observed try, with the last observed complete success and its age apart, the expected cadence and the newest event and extraction; Home Assistant gives raw and ODS arrival apart. Sync health comes from the jobs' receipts, never from the newest row; anything not proved, including a warehouse that cannot be read, is UNKNOWN, never OK. Two fixed queries; no SQL is taken."""
    return await freshness.report(_clickhouse, source)


# --- the internet ---------------------------------------------------------------


@tool
async def web_search(query: str, limit: int = 8, language: str = "", category: str = "") -> str:
    """Search the web through the house's own search engine. Returns titles, links and snippets. language: e.g. "ru" or "en". category: general (default), news, images, videos, it, science, map."""
    params: dict[str, Any] = {"q": query, "format": "json"}
    if language:
        params["language"] = language
    if category:
        params["categories"] = category
    reply = await core.send("GET", services.SEARXNG_URL + "/search", params=params, timeout=30)
    if not reply.ok:
        raise ToolError(f"the search engine answered HTTP {reply.status}")
    data = reply.json()
    lines = []
    for answer in data.get("answers", [])[:2]:
        lines.append(f"Answer: {_one_line(answer.get('answer') if isinstance(answer, dict) else answer, 400)}")
    results = data.get("results", [])
    usable = []
    for item in results:
        try:
            url = core.httpx.URL(item.get("url"))
            if url.scheme in ("http", "https") and url.host:
                usable.append(item)
        except (TypeError, ValueError, core.httpx.InvalidURL):
            continue
    for index, item in enumerate(usable[: max(1, min(int(limit), 30))], 1):
        lines.append(f"{index}. {_one_line(item.get('title'), 160)}\n   {item.get('url')}\n   {_one_line(item.get('content'), 300)}")
    omitted = len(results) - len(usable)
    if not lines or (omitted and not usable):
        lines.append("No results.")
    if omitted:
        lines.append(f"[{omitted} results without a usable link left out]")
    return "\n".join(lines)


def _pdf_text(path: Any) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    pages = [f"--- page {number} ---\n{page.extract_text() or ''}" for number, page in enumerate(reader.pages, 1)]
    return f"[PDF, {len(reader.pages)} pages]\n" + "\n".join(pages)


class _PageFallback(HTMLParser):
    """Keep the page text, without repeating the title or navigation."""

    _blocks = {"title", "script", "style", "noscript", "nav", "header", "footer", "aside"}
    _preview_keys = ("og:title", "og:description", "description")

    def __init__(self) -> None:
        super().__init__()
        self._skipped: list[str] = []
        self.parts: list[str] = []
        self.preview: dict[str, str] = {}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._blocks:
            if not self._skipped:
                self.parts.append(" ")
            self._skipped.append(tag)
        elif tag == "meta" and not self._skipped:
            fields = dict(attrs)
            key = (fields.get("property") or fields.get("name") or "").lower()
            value = _one_line(fields.get("content"), 400)
            if key in self._preview_keys and value:
                self.preview.setdefault(key, value)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self._skipped) - 1, -1, -1):
            if self._skipped[index] == tag:
                del self._skipped[index:]
                break

    def body_text(self, source: str) -> str:
        if self._skipped:
            # Broken markup can hide the rest of the page. Drop only closed
            # script, style and noscript blocks when the skip stack is unclosed.
            return _strip_tags(re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", source))
        return "".join(self.parts).strip()

    def handle_data(self, data: str) -> None:
        if not self._skipped:
            self.parts.append(data)

    def preview_text(self) -> str:
        values = (self.preview[key] for key in self._preview_keys if key in self.preview)
        return "\n".join(dict.fromkeys(values))


def _web_read_now():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


async def _web_read_wait(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _web_read_retry_delay(headers: core.httpx.Headers) -> float | None:
    from datetime import datetime, timedelta, timezone

    ceiling = 5
    values = headers.get_list("retry-after")
    if not values:
        return 1
    if len(values) != 1:
        return None
    value = values[0].strip(" \t")
    if re.fullmatch(r"[0-9]+", value):
        digits = value.lstrip("0") or "0"
        return int(digits) if len(digits) == 1 and int(digits) <= ceiling else None

    # HTTP-date (RFC 9110 §5.6.7) includes both obsolete date forms. Match
    # the entire field so a second value or free text cannot shorten a delay.
    clock = r"([0-9]{2}):([0-9]{2}):([0-9]{2})"
    standard = re.fullmatch(r"([A-Za-z]{3}), ([0-9]{2}) ([A-Za-z]{3}) ([0-9]{4}) " + clock + r" GMT", value)
    old = re.fullmatch(r"([A-Za-z]+), ([0-9]{2})-([A-Za-z]{3})-([0-9]{2}) " + clock + r" GMT", value)
    asc = re.fullmatch(r"([A-Za-z]{3}) ([A-Za-z]{3}) ([0-9]{2}| [0-9]) " + clock + r" ([0-9]{4})", value)
    date = standard or old
    if date:
        weekday, day, month, year, hour, minute, second = date.groups()
    elif asc:
        weekday, month, day, hour, minute, second, year = asc.groups()
    else:
        return None
    now = _web_read_now()
    try:
        m = next(i for i, name in enumerate("Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1) if name == month)
        y, d, hh, mm, ss = map(int, (year, day, hour, minute, second))
        if old:
            limit = now.year + 50
            y += (limit - y) // 100 * 100
            if y == limit and (m, d, hh, mm, ss) > (now.month, now.day, now.hour, now.minute, now.second):
                y -= 100
        when = datetime(y, m, d, hh, mm, min(ss, 59), tzinfo=timezone.utc)
        expected = "Monday Tuesday Wednesday Thursday Friday Saturday Sunday".split()[when.weekday()]
        if ss > 60 or weekday != (expected if old else expected[:3]):
            return None
        when += timedelta(seconds=(ss == 60))
    except (ValueError, OverflowError, StopIteration):
        return None
    delay = max(0, (when - now).total_seconds())
    return delay if delay <= ceiling else None


@tool
async def web_read(url: str, max_chars: int = core.DEFAULT_CHARS, start: int = 0) -> str:
    """Read a web page (or an online PDF) as plain text. Use after web_search to read a result. For long pages call again with `start`. HTML pages with little or no readable text are flagged. Recovers HTML tables as Markdown when possible. HTTP 429/503 may be retried once, respecting a valid Retry-After of up to five seconds."""
    retried = False

    async def fetch(**kwargs: Any) -> core.Reply:
        nonlocal retried
        reply = await core.fetch_public(url, **kwargs)
        if not retried and reply.status in (429, 503):
            delay = _web_read_retry_delay(reply.headers)
            if delay is not None:
                retried = True
                if delay:
                    await _web_read_wait(delay)
                reply = await core.fetch_public(url, **kwargs)
        return reply

    reply = await fetch(save_binary=False)
    if not reply.ok:
        raise ToolError(f"the site answered HTTP {reply.status}")
    kind = reply.headers.get("content-type", "").lower()
    if "pdf" in kind or url.lower().split("?")[0].endswith(".pdf"):
        saved = await fetch(save_as=core.safe_name(url.split("?")[0].rsplit("/", 1)[-1] or "page.pdf"))
        if not saved.ok or saved.saved is None:
            raise ToolError(f"the PDF download failed: HTTP {saved.status}")
        return clip(_pdf_text(saved.saved), max_chars, start)
    text = reply.text or ""
    if "html" in kind or "<html" in text[:2000].lower():
        from . import web_tables

        title_match = re.search(r"<title[^>]*>(.*?)</title>", text, re.S | re.I)
        title = _strip_tags(title_match.group(1)) if title_match else ""
        heading = f"# {title}\n\n" if title_match else ""
        main = web_tables.extract(text)
        if main and main.strip():
            return clip(heading + main, max_chars, start)

        fallback = _PageFallback()
        fallback.feed(text)
        fallback.close()
        body = fallback.body_text(text)
        page = clip(heading + body, max_chars, start)
        readable = " ".join(body.split())
        if len(readable) >= 200 and readable != " ".join(title.split()):
            return page

        warning = ("[Little or no readable text came back from this page. It may need JavaScript or a login, "
                   "or it may have refused the request. What did come back follows.]")
        preview = fallback.preview_text()
        if preview:
            page = page.rstrip("\r\n")
            page += ("\n\n" if page else "") + "Link preview, from the page's own tags (may be cut short):\n" + preview
        return warning + ("\n" + page if page else "")
    return clip(text, max_chars, start)


@tool
async def web_download(url: str, save_as: str = "") -> str:
    """Download a file from the internet into the workspace. For video or audio pages (YouTube, etc.) use media_download instead."""
    reply = await core.fetch_public(url, save_as=core.safe_name(save_as or url.split("?")[0].rstrip("/").rsplit("/", 1)[-1] or "download.bin"))
    if not reply.ok or not reply.saved:
        raise ToolError(f"the site answered HTTP {reply.status}")
    return f"Saved {core.describe(reply.saved)}"


@tool
async def media_download(url: str, audio_only: bool = False, save_as: str = "") -> str:
    """Download the video or audio behind a link (YouTube, Instagram, TikTok, X, SoundCloud and others) into the workspace."""
    await core.require_public(url)
    reply = await core.send(
        "POST", services.COBALT_URL + "/",
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        json_body={"url": url, "downloadMode": "audio" if audio_only else "auto", "filenameStyle": "basic"},
        timeout=120,
    )
    answer = reply.json() if reply.text else {}
    status = answer.get("status")
    if status == "error" or not reply.ok:
        raise ToolError(f"the downloader could not handle this link: {(answer.get('error') or {}).get('code', reply.status)}")
    if status == "picker":
        targets = [(item.get("url"), None) for item in answer.get("picker", [])[:10] if item.get("url")]
    elif status in ("tunnel", "redirect"):
        targets = [(answer.get("url"), answer.get("filename"))]
    else:
        raise ToolError(f"the downloader answered {status!r}, which this tool does not handle")
    saved = []
    for index, (target, filename) in enumerate(targets, 1):
        parsed = core.httpx.URL(target)
        if parsed.path.startswith("/tunnel"):
            # A link back to the downloader itself, by its public name. Fetch it inside the cluster.
            base = core.httpx.URL(services.COBALT_URL)
            reply = await core.send(
                "GET", str(parsed.copy_with(scheme=base.scheme, host=base.host, port=base.port)),
                save_as=core.safe_name(save_as or filename or f"media-{index}.bin"), timeout=3600,
            )
        else:
            name = save_as or filename or parsed.path.rsplit("/", 1)[-1] or f"media-{index}.bin"
            if len(targets) > 1:
                stem, dot, ext = core.safe_name(name).rpartition(".")
                name = f"{stem or ext}-{index}{dot}{ext if stem else ''}"
            reply = await core.fetch_public(target, save_as=core.safe_name(name))
        if not reply.ok or not reply.saved:
            raise ToolError(f"downloading the media failed: HTTP {reply.status}")
        saved.append(core.describe(reply.saved))
    return "Saved:\n" + "\n".join(saved)


# --- notes (Outline) ------------------------------------------------------------


def _notes_link(doc: dict[str, Any]) -> str:
    path = doc.get("url")
    if not isinstance(path, str):
        return ""
    if path.startswith("/") and not path.startswith("//"):
        return env("NOTES_PUBLIC_URL").rstrip("/") + path
    return path


@tool
async def notes_search(query: str, limit: int = 8) -> str:
    """Search the household wiki (Outline) and get matching documents with their ids."""
    data = await ask("notes", "POST", "/documents.search", json_body={"query": query, "limit": max(1, min(int(limit), 25))})
    lines = []
    for hit in data.get("data", []):
        doc = hit.get("document", {})
        link = _notes_link(doc)
        lines.append(f"{doc.get('title')}  [id {doc.get('id')}]  updated {str(doc.get('updatedAt'))[:10]}"
                     + (f"  {link}" if link else "")
                     + f"\n   {_one_line(_strip_tags(hit.get('context', '')), 300)}")
    return "\n".join(lines) if lines else "No documents match."


def _notes_headings(markdown: str):
    """Yield column-zero Outline heading source (level, text, offset)."""
    fence = ""
    in_callout = False
    previous = None
    for line_match in re.finditer(r"[^\r\n]*(?:\r\n|\r|\n|$)", markdown):
        offset = line_match.start()
        line = line_match[0].rstrip("\r\n")
        if fence:
            if re.fullmatch(r" {0,3}" + fence[0] + rf"{{{len(fence)},}}[ \t]*", line):
                fence = ""
            continue
        opening = re.match(r" {0,3}(`{3,}(?!`)(?=[^`]*$)|~{3,})", line)
        if opening:
            fence = opening[1]
            previous = None
            continue
        # Fence markers take precedence: `:::` can be code inside a callout.
        if in_callout:
            if line.rstrip(" \t") == ":::":
                in_callout = False
            continue
        if re.fullmatch(r":::[A-Za-z]+[ \t]*", line):
            in_callout, previous = True, None
            continue
        # Outline indents list continuations, including nested headings.
        if not line or line[0] in " \t":
            previous = None
            continue
        atx = re.match(r"(#{1,6})(?:[ \t]+|$)(.*)", line)
        underline = re.fullmatch(r"(=+|-+)[ \t]*", line)
        if atx:
            # Strip a closing run only when separated from the heading text.
            # Work from the end rather than rescanning runs of whitespace.
            title = atx[2].rstrip(" \t")
            bare = title.rstrip("#")
            if not bare or bare[-1] in " \t":
                title = bare
            yield len(atx[1]), title.strip(), offset
            previous = None
        elif underline:
            if previous:
                title, first_offset = previous
                yield (1 if underline[1][0] == "=" else 2), title, first_offset
            previous = None
        elif (title := line.strip()) and not re.match(r"[><]|[-+*][ \t]|\d+[.)][ \t]", line):
            previous = (title, offset)
        else:
            previous = None


def _notes_section(markdown: str, title: str) -> tuple[int, int] | None:
    selected = None
    end = len(markdown)
    for level, heading, offset in _notes_headings(markdown):
        if selected is not None and level <= selected[0] and end == len(markdown):
            end = offset
        if heading == title:
            if selected is not None:
                raise ToolError("section is ambiguous; more than one heading has that text")
            selected = (level, offset)
    return (selected[1], end) if selected is not None else None


@tool
async def notes_read(
    id: str, max_chars: int = core.DEFAULT_CHARS, start: int = 0, *,
    find: str | None = None, section: str | None = None, context: int = 200,
) -> str:
    """Read a wiki document as Markdown. `find` selects one case-sensitive literal match with up to `context` characters on each side (0–4000); `section` selects one exact column-zero heading and its subtree, ignoring headings in lists, Outline callouts and code fences. Use either selector, not both. Offsets are absolute Unicode character positions in the normal title-plus-body view. Keep the selector when paging within a selection."""
    if find is not None and (not isinstance(find, str) or not find.strip()):
        raise ToolError("find must be a non-empty literal passage")
    if section is not None and (not isinstance(section, str) or not section.strip() or re.search(r"[\r\n]", section)):
        raise ToolError("section must be non-empty, single-line heading text")
    if find is not None and section is not None:
        raise ToolError("use find or section, not both")
    if type(context) is not int or not 0 <= context <= 4000:
        raise ToolError("context must be an integer from 0 to 4000")
    svc = services.get("notes")
    try:
        reply = await _notes_request(svc, "/documents.info", {"id": id})
    except (ToolError, ValueError, RecursionError):
        raise ToolError("could not read the Outline document") from None
    if not reply.ok:
        raise ToolError(f"could not read the Outline document (HTTP {reply.status})")
    doc = _notes_reply_doc(reply)
    if not doc:
        raise ToolError("Outline did not return a complete document")
    link = _notes_link(doc)
    banner = f"Link: {link}\n" if link else ""
    prefix, body = f"# {doc.get('title')}\n\n", doc.get("text", "")
    full = prefix + str(body)
    if (find is not None or section is not None) and not isinstance(body, str):
        raise ToolError("Outline did not return Markdown text for this document")
    if find is not None:
        position = body.find(find)
        if position < 0:
            return banner + "[literal passage not found]"
        if body.find(find, position + 1) >= 0:
            raise ToolError("find is ambiguous; use a longer literal passage")
        offset = len(prefix) + position
        lo = offset - min(context, position)
        hi = offset + len(find) + context
        label = "match"
        # Let the match start on the first page even if context is wider than it.
        width = max(200, min(int(max_chars), 100_000))
        if start == 0:
            lo = max(lo, offset - max(0, width - len(find)) // 2)
    elif section is not None:
        bounds = _notes_section(body, section.strip())
        if bounds is None:
            return banner + "[section heading not found]"
        lo, hi = (len(prefix) + index for index in bounds)
        offset, label = lo, "section"
    else:
        return banner + clip(full, max_chars, start)
    return banner + f"[{label} at start={offset}]\n" + clip(full[:hi], max_chars, max(lo, int(start)))


def _notes_text_file(name: str) -> str:
    try:
        path = core.work_path(name, must_exist=True)
        with path.open("rb") as src:
            raw = src.read(core.MAX_TEXT_BYTES + 1)
    except OSError:
        raise ToolError("could not read the workspace text file") from None
    if len(raw) > core.MAX_TEXT_BYTES:
        raise ToolError(f"the workspace text file is larger than {core.MAX_TEXT_BYTES >> 20} MiB")
    if b"\x00" in raw:
        raise ToolError("the workspace text file contains a NUL byte")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ToolError("the workspace text file is not valid UTF-8") from None
    if not text.strip():
        raise ToolError("the workspace text file is empty or only whitespace")
    return text


async def _notes_request(svc: services.Service, path: str, body: dict[str, Any]) -> core.Reply:
    # Fixed Outline paths only. An unexpected binary reply must not write a file.
    headers = {**svc.headers(), "Accept": "application/json"}
    return await core.send("POST", svc.url + path, headers=headers, json_body=body, save_binary=False)


def _notes_json(reply: core.Reply) -> dict[str, Any]:
    raw = reply.text or ""
    if "\ufffd" not in raw and len(raw.encode()) <= core.MAX_TEXT_BYTES:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                return data
        except (ValueError, RecursionError):
            pass
    return {}


def _notes_reply_doc(reply: core.Reply) -> dict[str, Any]:
    doc = _notes_json(reply).get("data")
    return doc if isinstance(doc, dict) else {}


def _notes_revision(doc: dict[str, Any]) -> int | None:
    value = doc.get("revision")
    return value if type(value) is int and value >= 0 else None


def _notes_target(doc: dict[str, Any], requested: str) -> bool:
    actual, slug = doc.get("id"), doc.get("urlId")
    if actual == requested:
        return True
    if re.fullmatch(_UUID, requested):
        return isinstance(actual, str) and actual.lower() == requested.lower()
    # A title change can change the slug prefix but not the URL id.
    return isinstance(slug, str) and bool(slug) and requested.rsplit("-", 1)[-1] == slug


async def _notes_before(svc: services.Service, id: str) -> tuple[str, int]:
    incomplete = "could not read a complete, valid page from Outline; nothing was written"
    try:
        reply = await _notes_request(svc, "/documents.info", {"id": id})
    except (ToolError, ValueError, RecursionError):
        raise ToolError(incomplete) from None
    if not reply.ok:
        raise ToolError(f"could not read the page from Outline (HTTP {reply.status}); nothing was written")
    doc = _notes_reply_doc(reply)
    before, revision = doc.get("text"), _notes_revision(doc)
    if not isinstance(before, str) or revision is None or ("id" in doc and not _notes_target(doc, id)):
        raise ToolError("could not read the page text and revision from Outline; nothing was written")
    return before, revision


async def _notes_save(
    svc: services.Service, path: str, body: dict[str, Any], *, expected: str | None,
    operation: str, passage_lengths: tuple[int, int] | None = None, collection_name: str = "",
) -> str:
    uncertain = "the write may have taken effect; check the document or collection and do not repeat the write automatically"
    try:
        reply = await _notes_request(svc, path, body)
    except UnicodeEncodeError:
        raise ToolError("could not encode the edited page as UTF-8; nothing was written") from None
    except (ToolError, ValueError, RecursionError):
        raise ToolError(f"Outline did not confirm the {operation}; {uncertain}") from None
    if reply.status == 409 and _notes_json(reply).get("error") == "document_conflict":
        raise ToolError("the page was changed by someone while it was being edited; nothing was written. "
                        "Please read the page again and repeat the edit.")
    if not reply.ok:
        if reply.status in {400, 401, 403, 404, 409, 422, 429}:
            message = f"Outline refused the {operation} (HTTP {reply.status}); nothing was written"
            if reply.status == 400 and passage_lengths is not None:
                message += (f". The edited page would be {passage_lengths[1]} characters long; "
                            "Outline limits the length of a page.")
            raise ToolError(message)
        raise ToolError(f"Outline answered HTTP {reply.status} and did not confirm the {operation}; {uncertain}")

    receipt = _notes_reply_doc(reply)
    title, doc_id = receipt.get("title"), receipt.get("id")
    if not isinstance(title, str) or not isinstance(doc_id, str) or not doc_id or (
        "id" in body and not _notes_target(receipt, body["id"])
    ):
        raise ToolError(f"Outline did not confirm the exact document for the {operation}; {uncertain}")

    if "id" not in body:
        summary = f"Created {title!r} [id {doc_id}] in {collection_name!r}"
    else:
        summary = f"Updated {title!r} [id {doc_id}]"
    if passage_lengths is not None:
        summary += f": passage edit ({passage_lengths[0]} -> {passage_lengths[1]} characters requested)"

    try:
        readback = await _notes_request(svc, "/documents.info", {"id": doc_id})
        saved = _notes_reply_doc(readback) if readback.ok else {}
    except (ToolError, ValueError, RecursionError):
        saved = {}
    revision = _notes_revision(receipt)
    saved_revision, saved_text = _notes_revision(saved), saved.get("text")
    receipt_text = receipt.get("text")
    if saved.get("id") != doc_id or saved_revision is None or not isinstance(saved_text, str) or not isinstance(saved.get("title"), str):
        reason = "exact document read-back unavailable"
        observed = ""
        if revision is not None and isinstance(receipt_text, str):
            observed = f" (write response: revision {revision}, length {len(receipt_text)} characters)"
    else:
        observed = f" (read-back: revision {saved_revision}, length {len(saved_text)} characters)"
        if revision is None or not isinstance(receipt_text, str):
            reason = "write response lacked revision or text"
        elif (saved_revision != revision or saved_text != receipt_text or saved["title"] != title
              or ("updatedAt" in receipt and "updatedAt" in saved and saved["updatedAt"] != receipt["updatedAt"])
              or ("collectionId" in receipt and saved.get("collectionId") != receipt["collectionId"])):
            reason = "document changed after the write response or no longer matches it"
        elif ((expected is not None and saved_text != expected)
              or ("title" in body and saved["title"] != body["title"])
              or ("collectionId" in body and saved.get("collectionId") != body["collectionId"])):
            reason = "stored document differed from the requested edit"
        else:
            return f"{summary}\n[verified at revision {saved_revision}; saved length {len(saved_text)} characters]"
    return (f"{summary}\n[verification unavailable: {reason}{observed}; "
            "check the exact document and do not repeat the write automatically]")


async def _replace_note_passage(id: str, find: str, text: str) -> str:
    svc = services.get("notes")
    before, revision = await _notes_before(svc, id)

    start = before.find(find)
    if start == -1:
        raise ToolError("the passage was not found; nothing changed. The stored Markdown can differ from what you "
                        "typed (escaped characters, list markers or line breaks); read the page again and copy the passage from it.")
    count, position = 1, before.find(find, start + 1)
    while position != -1:
        count += 1
        position = before.find(find, position + 1)  # include overlapping matches
    if count > 1:
        raise ToolError(f"the passage occurs {count} times; nothing changed. Include more surrounding text until it occurs once.")
    after = before[:start] + text + before[start + len(find):]
    return await _notes_save(svc, "/documents.update", {
        "id": id, "text": after, "lastRevision": revision, "editMode": "replace",
    }, expected=after, operation="passage edit", passage_lengths=(len(before), len(after)))


@tool
async def notes_write(
    title: str = "", text: str = "", id: str = "", collection: str = "", append: bool = False,
    text_file: str = "", find: str | None = None,
) -> str:
    """Create a wiki document with `title` and a `collection` name or id (omit it to list collections).

    With `id`, update the title or replace the text you supply.
    Set `append=True` to add text to the end of that document instead; it keeps the rest of the page.
    Set `find` with `id` to replace one exact passage with the supplied text, put in exactly as given
    (a file's last newline included).
    `find` refuses when the passage is missing or occurs more than once, and when someone saves the
    page between the tool's read and write.
    Recent text typed in the browser editor may not be saved yet, so that check cannot see unsaved edits.
    Replacing text, with or without `find`, makes Outline rebuild the whole page from Markdown:
    comment anchors, highlight colours, merged table cells and column widths anywhere on the page are lost.
    Use `text_file` instead of `text` to read UTF-8 text from a workspace file.
    The result marks an edit verified only after exact ID, revision and text read-back.
    If Outline normalized the edit or the outcome is unclear, inspect it without repeating the write.
    """
    if find == "":
        raise ToolError("find is empty; nothing changed. Leave find out to replace the whole page.")
    if text_file:
        if text:
            raise ToolError("give text or text_file, not both")
        text = _notes_text_file(text_file)
    if find is not None:
        if not id:
            raise ToolError("find needs a document id")
        if append or title or collection:
            raise ToolError("find cannot be combined with append, title or collection")
        if not text.strip():
            raise ToolError("find needs replacement text; to delete a passage, put a neighbouring line into find and repeat it in text")
        return await _replace_note_passage(id, find, text)
    svc = services.get("notes")
    if id:
        body: dict[str, Any] = {"id": id}
        if title:
            body["title"] = title
        expected = text or None
        if text:
            body.update(text=text, append=bool(append))
            if append:
                before, revision = await _notes_before(svc, id)
                body["lastRevision"] = revision
                expected = before + text
        return await _notes_save(svc, "/documents.update", body, expected=expected, operation="update")
    try:
        catalog = await _notes_request(svc, "/collections.list", {"limit": 100})
    except (ToolError, ValueError, RecursionError):
        raise ToolError("could not read Outline collections; nothing was written") from None
    collections = _notes_json(catalog).get("data") if catalog.ok else None
    if not isinstance(collections, list) or any(
        not isinstance(entry, dict) or not isinstance(entry.get("id"), str) or not isinstance(entry.get("name"), str)
        for entry in collections
    ):
        raise ToolError("could not read Outline collections; nothing was written")
    wanted = collection.strip().lower()
    match = [c for c in collections if wanted and wanted in (c["id"].lower(), c["name"].lower())]
    if not match:
        names = ", ".join(f"{c['name']!r}" for c in collections)
        raise ToolError(f"say which collection the new document goes in. Collections: {names}")
    if not title:
        raise ToolError("a new document needs a title")
    return await _notes_save(svc, "/documents.create", {
        "title": title, "text": text, "collectionId": match[0]["id"], "publish": True,
    }, expected=text, operation="create", collection_name=match[0]["name"])


# --- tasks (Vikunja) --------------------------------------------------------------

_NO_DATE = "0001-01-01"


def _vikunja_total_pages(reply: core.Reply) -> int | None:
    try:
        total = int(reply.headers.get("x-pagination-total-pages", ""))
    except ValueError:
        return None
    return total if total >= 0 else None


async def _task_projects(svc: services.Service) -> list[dict[str, Any]]:
    projects: dict[int, dict[str, Any]] = {}
    for page in range(1, 11):
        reply = await services.call(svc, "GET", "/projects", params={"per_page": 200, "page": page})
        if not reply.ok:
            raise ToolError(f"Vikunja answered HTTP {reply.status}: {(reply.text or '')[:300]}")
        batch = reply.json() or []
        if not isinstance(batch, list) or any(
            not isinstance(p, dict) or type(p.get("id")) is not int or not isinstance(p.get("title"), str)
            for p in batch
        ):
            raise ToolError("Vikunja did not return a list of projects with ids and titles")
        projects.update((p["id"], p) for p in batch)
        total = _vikunja_total_pages(reply)
        if not batch or (total is not None and page >= total):
            break
    return list(projects.values())


def _task_line(task: dict[str, Any], project_name: str = "") -> str:
    due = str(task.get("due_date") or "")
    parts = [f"#{task.get('id')}", "[done]" if task.get("done") else "[open]", str(task.get("title"))]
    if due and not due.startswith(_NO_DATE):
        parts.append(f"due {due[:16].replace('T', ' ')}")
    project = f"project {task.get('project_id')}"
    parts.append(f"({project_name}, {project})" if project_name else f"({project})")
    return " ".join(parts)


@tool
async def tasks_list(search: str = "", include_done: bool = False, limit: int = 50, project: str = "") -> str:
    """List tasks from the to-do app (Vikunja), open ones by default, soonest due first.

    Use `project` to list one project by name or id.
    A notice says when more tasks exist or the request cap prevents checking for more.
    """
    limit = max(1, min(int(limit), 200))
    params: dict[str, Any] = {"per_page": limit, "sort_by": "due_date", "order_by": "asc"}
    if search:
        params["s"] = search
    svc = services.get("tasks")
    filters = [] if include_done else ["done = false"]
    projects = None
    if project:
        projects = await _task_projects(svc)
        wanted = project.strip().lower()
        matches = [p for p in projects if wanted and wanted in (str(p["id"]), p["title"].lower())]
        if not matches:
            raise ToolError(f"no project {project!r}. Projects: {', '.join(repr(p['title']) for p in projects)}")
        if len(matches) > 1:
            options = ", ".join(f"{p['title']!r} (id {p['id']})" for p in matches)
            raise ToolError(f"project {project!r} is ambiguous. Matches: {options}")
        filters.append(f"project = {matches[0]['id']}")
    if filters:
        params["filter"] = " && ".join(filters)

    path, page = "/tasks", 1
    tasks: dict[int, dict[str, Any]] = {}
    more = capped = False
    for _ in range(8):
        reply = await services.call(svc, "GET", path, params={**params, "page": page})
        if reply.status == 404 and path == "/tasks" and page == 1:
            path = "/tasks/all"  # older servers; retry this page within the request cap
            continue
        if not reply.ok:
            raise ToolError(f"Vikunja answered HTTP {reply.status}: {(reply.text or '')[:300]}")
        batch = reply.json()
        if not isinstance(batch, list) or any(
            not isinstance(task, dict) or type(task.get("id")) is not int for task in batch
        ):
            raise ToolError("Vikunja did not return a list of tasks with ids")
        for task in batch:
            tasks.setdefault(task["id"], task)
        more = len(tasks) > limit
        total = _vikunja_total_pages(reply)
        # At the exact limit, check for another unique task, not just another row.
        if more or not batch or (total is not None and page >= total):
            break
        page += 1
    else:
        more = total is not None
        capped = not more

    if not tasks:
        return "No tasks."
    if projects is None:
        try:
            projects = await _task_projects(svc)
        except ToolError:
            projects = []
    names = {p["id"]: p["title"] for p in projects}
    shown = list(tasks.values())[:limit]
    lines = [_task_line(t, names.get(t.get("project_id"), "")) for t in shown]
    if more:
        lines.append(f"[more tasks exist than the {len(shown)} shown: raise limit (at most 200), or narrow with search or project]")
    elif capped:
        lines.append("[stopped after 8 task requests: narrow with search or project to check for more tasks]")
    return "\n".join(lines)


@tool
async def task_save(title: str = "", id: int = 0, project: str = "", description: str = "", due: str = "", done: bool | None = None) -> str:
    """Add a task, or change one (to finish or delete tasks use task_done / task_delete). With `id`: update that task (only the fields given). Without: create it in `project` (name or id; the first project if empty). `due` is a date or date-time like 2026-12-01 or 2026-12-01T18:00:00Z."""
    if due and re.fullmatch(r"\d{4}-\d{2}-\d{2}", due):
        due += "T12:00:00Z"
    if id:
        task = await ask("tasks", "GET", f"/tasks/{int(id)}")
        if title:
            task["title"] = title
        if description:
            task["description"] = description
        if due:
            task["due_date"] = due
        if done is not None:
            task["done"] = bool(done)
        return "Updated " + _task_line(await ask("tasks", "POST", f"/tasks/{int(id)}", json_body=task))
    if not title:
        raise ToolError("a new task needs a title")
    projects = await ask("tasks", "GET", "/projects", params={"per_page": 200}) or []
    wanted = project.strip().lower()
    match = [p for p in projects if wanted in (str(p["id"]), p["title"].lower())] if wanted else projects[:1]
    if not match:
        raise ToolError(f"no project {project!r}. Projects: {', '.join(repr(p['title']) for p in projects)}")
    body: dict[str, Any] = {"title": title}
    if description:
        body["description"] = description
    if due:
        body["due_date"] = due
    created = await ask("tasks", "PUT", f"/projects/{match[0]['id']}/tasks", json_body=body)
    return f"Created {_task_line(created)} in {match[0]['title']!r}"


def _ids(ids: Any) -> list[int]:
    """One id or several, as numbers, a list, or text like "3, 4 5"."""
    if isinstance(ids, str):
        ids = re.findall(r"\d+", ids)
    elif not isinstance(ids, (list, tuple)):
        ids = [ids]
    try:
        found = list(dict.fromkeys(int(i) for i in ids))
    except (TypeError, ValueError):
        raise ToolError("ids are task numbers, like [12, 15]")
    if not found:
        raise ToolError("give at least one task id, like [12, 15]")
    if len(found) > 100:
        raise ToolError("at most 100 tasks in one call")
    return found


@tool
async def task_done(ids: list[int] | int | str, done: bool = True) -> str:
    """Mark one or many tasks as done in a single call, e.g. ids=[12, 15, 19]. done=False reopens them."""
    lines = []
    for task_id in _ids(ids):
        try:
            task = await ask("tasks", "GET", f"/tasks/{task_id}")
            task["done"] = bool(done)
            lines.append(_task_line(await ask("tasks", "POST", f"/tasks/{task_id}", json_body=task)))
        except ToolError as exc:
            lines.append(f"#{task_id} FAILED: {_one_line(exc, 160)}")
    return "\n".join(lines)


@tool
async def task_delete(ids: list[int] | int | str) -> str:
    """Delete one or many tasks for good, in a single call, e.g. ids=[12, 15]. Only when the person asked to delete; to finish a task use task_done."""
    lines = []
    for task_id in _ids(ids):
        reply = await services.call(services.get("tasks"), "DELETE", f"/tasks/{task_id}")
        lines.append(f"#{task_id} deleted" if reply.ok else f"#{task_id} FAILED: HTTP {reply.status} {_one_line(reply.text, 120)}")
    return "\n".join(lines)


# --- links (Karakeep) -------------------------------------------------------------


@tool
async def links_search(query: str, limit: int = 10) -> str:
    """Search the saved links and notes (Karakeep)."""
    data = await ask("links", "GET", "/bookmarks/search", params={"q": query, "limit": max(1, min(int(limit), 50))})
    lines = []
    for mark in data.get("bookmarks", []):
        content = mark.get("content") or {}
        title = mark.get("title") or content.get("title") or content.get("url") or _one_line(content.get("text"), 80)
        tags = ", ".join(t.get("name", "") for t in mark.get("tags", []))
        lines.append(f"{_one_line(title, 150)}  [id {mark.get('id')}]\n   {content.get('url', '')}  saved {str(mark.get('createdAt'))[:10]}"
                     + (f"  tags: {tags}" if tags else "")
                     + (f"\n   note: {_one_line(mark.get('note'))}" if mark.get("note") else ""))
    return "\n".join(lines) if lines else "No saved links match."


async def _bookmark_list(wanted: str) -> tuple[str, str]:
    data = await ask("links", "GET", "/lists")
    rows = data.get("lists") if isinstance(data, dict) else None
    if not isinstance(rows, list) or any(
        not isinstance(row, dict)
        or not isinstance(row.get("id"), str)
        or not isinstance(row.get("name"), str)
        for row in rows
    ):
        raise ToolError("Karakeep did not return lists with ids and names")
    wanted = wanted.strip()
    matches = [row for row in rows if row["id"] == wanted] or [
        row for row in rows if row["name"].casefold() == wanted.casefold()
    ]
    if not matches:
        raise ToolError(f"no list {wanted!r}. Lists: {', '.join(repr(row['name']) for row in rows)}")
    if len(matches) > 1:
        options = ", ".join(f"{row['name']!r} (id {row['id']})" for row in matches)
        raise ToolError(f"list {wanted!r} is ambiguous. Matches: {options}")
    row = matches[0]
    if row.get("type") == "smart":
        raise ToolError(f"list {row['name']!r} is a smart list and cannot hold bookmarks")
    if row.get("type") != "manual" or not re.fullmatch(r"[a-zA-Z0-9_-]+", row["id"]):
        raise ToolError("Karakeep did not return a usable manual list")
    return row["id"], row["name"]


@tool
async def link_save(url: str, note: str = "", title: str = "", list: str = "") -> str:
    """Save a link to the read-later app (Karakeep), optionally with a note.

    `title` sets the bookmark's title; `list` files the link by manual list name or id.
    Saving a URL that is already saved moves it to the top of the list, takes it out of the archive
    and replaces its title or note when you give one; the answer says when that happened.
    """
    target = await _bookmark_list(list) if list else None
    body: dict[str, Any] = {"type": "link", "url": url}
    if note:
        body["note"] = note
    if title:
        body["title"] = title
    mark = await ask("links", "POST", "/bookmarks", json_body=body)
    id = mark.get("id") if isinstance(mark, dict) else None
    if not isinstance(id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", id):
        raise ToolError("Karakeep did not return a bookmark id that can be used")
    saved = f"Saved [id {id}]"
    resaved = ""
    if mark.get("alreadyExists") is True:
        resaved = ("Karakeep already had this link: it moved it to the top of the list "
                   "and took it out of the archive if it was there")
        fields = [field for field in ("title", "note") if field in body]
        if fields:
            resaved += ", and replaced its " + " and ".join(fields)
        resaved += "."
    suffix = f". {resaved}" if resaved else ""
    if target is None:
        return saved + suffix
    list_id, name = target
    path = f"/lists/{list_id}/bookmarks/{id}"
    try:
        reply = await services.call(services.get("links"), "PUT", path)
        if reply.ok:
            return f"{saved} in list {name!r}{suffix}"
        failure = f"HTTP {reply.status} {_one_line(reply.text)}".rstrip()
    except ToolError as exc:
        failure = _one_line(exc)
    return (f"{saved}, but adding it to list {name!r} failed ({failure}). "
            f'The link is saved: repeat only the list step with api_call("links", "PUT", "{path}").'
            + (f" {resaved}" if resaved else ""))


# --- photos (Immich) --------------------------------------------------------------


@tool
async def photos_search(query: str, limit: int = 10) -> str:
    """Search the photo library (Immich) by what a photo shows, in plain words: "dog on a beach", "birthday cake"."""
    data = await ask("photos", "POST", "/search/smart", json_body={"query": query, "size": max(1, min(int(limit), 50))})
    lines = []
    for asset in (data.get("assets") or {}).get("items", []):
        exif = asset.get("exifInfo") or {}
        place = ", ".join(x for x in (exif.get("city"), exif.get("country")) if x)
        lines.append(f"{asset.get('originalFileName')}  [id {asset.get('id')}]  {asset.get('type', '').lower()}  "
                     f"{str(asset.get('localDateTime'))[:16].replace('T', ' ')}"
                     + (f"  {place}" if place else "")
                     + (f"\n   {_one_line(exif.get('description'))}" if exif.get("description") else ""))
    return "\n".join(lines) if lines else "No photos match."


@tool
async def photo_get(id: str, original: bool = False) -> str:
    """Save a photo from the library into the workspace: a screen-size JPEG by default, or the original file."""
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", id):
        raise ToolError("the id is the one in square brackets from photos_search")
    svc = services.get("photos")
    if original:
        reply = await services.call(svc, "GET", f"/assets/{id}/original", save_as=None, timeout=600)
    else:
        reply = await services.call(svc, "GET", f"/assets/{id}/thumbnail", params={"size": "preview"}, save_as=f"photo-{id[:8]}.jpg")
    if not reply.ok or not reply.saved:
        raise ToolError(f"Immich answered HTTP {reply.status}: {(reply.text or '')[:200]}")
    return f"Saved {core.describe(reply.saved)}"


_UUID = r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}"


async def _each(items: list[Any], work: Any, at_once: int = 6) -> list[Any]:
    """`work` on every item, a few at a time, answers in the same order."""
    gate = asyncio.Semaphore(at_once)

    async def one(item: Any) -> Any:
        async with gate:
            return await work(item)

    return await asyncio.gather(*(one(item) for item in items))


async def _people() -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for page in range(1, 21):
        data = await ask("photos", "GET", "/people", params={"size": 500, "page": page, "withHidden": "false"})
        found += data.get("people") or []
        if not data.get("hasNextPage"):
            break
    return found


async def _person(person: str) -> tuple[str, str]:
    """A person's (id, name) from a name or an id."""
    wanted = str(person).strip()
    if not wanted:
        raise ToolError("say which person: a name or an id from photos_people")
    people = await _people()
    if re.fullmatch(_UUID, wanted):
        return wanted.lower(), next((p.get("name") or "" for p in people if p.get("id") == wanted.lower()), "")
    named = [p for p in people if p.get("name")]
    match = [p for p in named if p["name"].lower() == wanted.lower()] or [p for p in named if wanted.lower() in p["name"].lower()]
    if len(match) != 1:
        names = ", ".join(sorted(p["name"] for p in (match or named))[:60]) or "nobody has a name yet"
        raise ToolError(f"{'several people match' if match else 'no person named'} {wanted!r}. People: {names}")
    return match[0]["id"], match[0]["name"]


def _face(faces: list[dict[str, Any]], person_id: str = "") -> dict[str, Any] | None:
    """The person's face among a photo's faces, or the largest when no person is given."""
    if person_id:
        faces = [f for f in faces if (f.get("person") or {}).get("id") == person_id]
    faces = [f for f in faces if f.get("imageWidth") and f.get("imageHeight")]
    return max(faces, key=lambda f: (f["boundingBoxX2"] - f["boundingBoxX1"]) * (f["boundingBoxY2"] - f["boundingBoxY1"]), default=None)


async def _faces(asset_id: str) -> list[dict[str, Any]]:
    return await ask("photos", "GET", "/faces", params={"id": asset_id}) or []


@tool
async def photos_people(search: str = "", include_unnamed: bool = False, limit: int = 100) -> str:
    """List the people the photo library (Immich) recognized, with how many photos each is in, most first. `search` filters by name. People without a name are left out unless include_unnamed is true."""
    people = [p for p in await _people() if (include_unnamed or p.get("name")) and search.lower() in (p.get("name") or "").lower()]
    people = people[: max(1, min(int(limit), 300))]

    async def count(person: dict[str, Any]) -> int:
        try:
            return int((await ask("photos", "GET", f"/people/{person['id']}/statistics") or {}).get("assets", 0))
        except ToolError:
            return -1

    counts = await _each(people, count, 8)
    rows = sorted(zip(counts, people), key=lambda row: -row[0])
    lines = [f"{p.get('name') or '(no name)'}  [id {p['id']}]  {'?' if n < 0 else n} photos" for n, p in rows]
    return "\n".join(lines) if lines else "No people match."


def _person_face_box(faces: Any, person_id: str) -> tuple[float, str] | None:
    """The requested person's largest visible face, measured relative to its frame."""
    if not isinstance(faces, list):
        return None
    largest = None
    for face in faces:
        person = face.get("person") if isinstance(face, dict) else None
        if not isinstance(person, dict) or person.get("id") != person_id:
            continue
        values = tuple(face.get(field) for field in (
            "imageWidth", "imageHeight", "boundingBoxX1", "boundingBoxY1", "boundingBoxX2", "boundingBoxY2",
        ))
        if any(type(value) is not int for value in values):
            continue
        w, h, x1, y1, x2, y2 = values
        if w <= 0 or h <= 0:
            continue
        visible_w = min(w, x2) - max(0, x1)
        visible_h = min(h, y2) - max(0, y1)
        if visible_w > 0 and visible_h > 0:
            fraction = (visible_w * visible_h) / (w * h)
            if largest is None or fraction > largest[0]:
                largest = (fraction, f"face {x1},{y1},{x2},{y2} of {w}x{h}")
    return largest


@tool
async def photos_by_person(
    person: str, limit: int = 40, page: int = 1, *,
    favorite: bool | None = None, media_type: str = "IMAGE", min_face_size: float | None = None,
    group_duplicates: bool = False,
) -> str:
    """List one person's assets newest first, with ids and face boxes. `person` is a name or an id from photos_people. `media_type` defaults to IMAGE; VIDEO, AUDIO and OTHER are accepted. Set `favorite` to true or false for a server-side filter. `min_face_size` is the visible area of that person's box divided by its frame area (0–1); unknown sizes are omitted only when this filter is set. `group_duplicates` keeps the first eligible asset per Immich duplicate group on this page only. Follow `page` even if no assets are shown."""
    kind = media_type.upper() if isinstance(media_type, str) else ""
    if kind not in {"IMAGE", "VIDEO", "AUDIO", "OTHER"}:
        raise ToolError("media_type must be IMAGE, VIDEO, AUDIO or OTHER")
    if favorite is not None and type(favorite) is not bool:
        raise ToolError("favorite must be true or false")
    if min_face_size is not None and (type(min_face_size) not in (int, float) or not 0 <= min_face_size <= 1):
        raise ToolError("min_face_size must be a number from 0 to 1")
    person_id, name = await _person(person)
    query = {"personIds": [person_id], "type": kind, "size": max(1, min(int(limit), 200)), "page": max(1, int(page))}
    if favorite is not None:
        query["isFavorite"] = favorite
    data = await ask("photos", "POST", "/search/metadata", json_body=query)
    found = data.get("assets") or {}
    items = found.get("items") or []

    async def sized(asset: dict[str, Any]) -> tuple[float, str] | None:
        asset_id = asset.get("id")
        if not isinstance(asset_id, str) or not asset_id:
            return None
        try:
            return _person_face_box(await _faces(asset_id), person_id)
        except ToolError:
            return None

    lines = []
    small = missing = grouped = 0
    seen_groups = set()
    for asset, face in zip(items, await _each(items, sized, 8)):
        if min_face_size is not None:
            if face is None:
                missing += 1
                continue
            if face[0] < min_face_size:
                small += 1
                continue
        group = asset.get("duplicateId")
        group = group if isinstance(group, str) and group else None
        if group_duplicates and group is not None:
            if group in seen_groups:
                grouped += 1
                continue
            seen_groups.add(group)
        text = f"{asset.get('originalFileName')}  [id {asset.get('id')}]  {str(asset.get('localDateTime'))[:16].replace('T', ' ')}"
        if face:
            text += f"  {face[1]} ({face[0]:.2%} of frame)"
        else:
            text += "  [face data unavailable]"
        if group is not None:
            text += f"  [duplicate group {group}]"
        lines.append(text)
    next_page = found.get("nextPage")
    noun = "photos" if kind == "IMAGE" else f"{kind} assets"
    if not items and not next_page:
        return f"No {noun} of {name or person}."
    if min_face_size is not None or group_duplicates or not items:
        heading = f"{len(lines)} of {len(items)} {noun} of {name or person_id} on this page:"
    else:
        heading = f"{len(items)} {noun} of {name or person_id}:"
    omissions = [f"{count} {reason}" for count, reason in (
        (small, "below minimum face size"), (missing, "without usable face data"), (grouped, "grouped on this page"),
    ) if count]
    if omissions:
        lines.append("[omitted: " + "; ".join(omissions) + "]")
    if next_page:
        lines.append(f"[more: call again with page={next_page}]")
    return "\n".join([heading, *lines])


def _crop_face(source: Any, face: dict[str, Any], margin: float) -> bytes:
    """A square JPEG around a face. The box is in the pixels of the image the
    faces were found on, so it is scaled to the image in hand."""
    import io

    from PIL import Image, ImageOps

    with Image.open(source) as opened:
        image = ImageOps.exif_transpose(opened).convert("RGB")
    sx, sy = image.width / face["imageWidth"], image.height / face["imageHeight"]
    x1, y1, x2, y2 = face["boundingBoxX1"] * sx, face["boundingBoxY1"] * sy, face["boundingBoxX2"] * sx, face["boundingBoxY2"] * sy
    side = min(max(x2 - x1, y2 - y1) * (1 + 2 * margin), image.width, image.height)
    left = min(max((x1 + x2) / 2 - side / 2, 0), image.width - side)
    top = min(max((y1 + y2) / 2 - side / 2, 0), image.height - side)
    out = io.BytesIO()
    image.crop((round(left), round(top), round(left + side), round(top + side))).save(out, "JPEG", quality=92)
    return out.getvalue()


@tool
async def photos_export(
    ids: list[str] | str, size: str = "preview", crop: str = "", person: str = "", margin: float = 0.4, save_as: str = "",
) -> str:
    """Put many photos into the workspace as ONE zip, in a single call, e.g. to build a dataset: ids from photos_search or photos_by_person, up to 300.
    size: "preview" (screen size JPEG, the default), "thumbnail" (small) or "original" (the file as uploaded).
    crop="face" cuts each photo to a square around one face: `person`'s (a name or id) when given, else the largest face in the photo. `margin` is the space kept around the face, as a share of its size. Cropping needs size "preview" or "thumbnail"."""
    import zipfile

    if isinstance(ids, str):
        ids = re.findall(_UUID, ids)
    ids = list(dict.fromkeys(str(i).strip().lower() for i in ids or []))
    if not ids or not all(re.fullmatch(_UUID, i) for i in ids):
        raise ToolError("ids are photo ids, the ones in square brackets from photos_search or photos_by_person")
    if len(ids) > 300:
        raise ToolError("at most 300 photos in one call")
    size, crop = str(size).strip().lower(), str(crop).strip().lower()
    if size not in ("preview", "thumbnail", "original"):
        raise ToolError('size is "preview", "thumbnail" or "original"')
    if crop in ("none", "no", "false"):
        crop = ""
    if crop not in ("", "face"):
        raise ToolError('crop is "face" or empty')
    if crop and size == "original":
        raise ToolError('cropping works on size "preview" or "thumbnail", not "original"')
    margin = max(0.0, min(float(margin), 3.0))
    person_id, name = await _person(person) if (crop and person) else ("", "")
    svc = services.get("photos")
    core.sweep()
    target = core.work_path(save_as or (f"{name or 'faces'}-faces.zip" if crop else "photos.zip"))
    if target.suffix.lower() != ".zip":
        target = target.with_name(target.name + ".zip")
    failed: list[str] = []
    done = 0

    with zipfile.ZipFile(target, "w", zipfile.ZIP_STORED) as archive:

        async def one(asset_id: str) -> None:
            nonlocal done
            temp = f"export-{asset_id}.part"
            try:
                if size == "original":
                    reply = await services.call(svc, "GET", f"/assets/{asset_id}/original", save_as=temp, timeout=600)
                else:
                    reply = await services.call(svc, "GET", f"/assets/{asset_id}/thumbnail", params={"size": size}, save_as=temp)
                if not reply.ok or not reply.saved:
                    raise ToolError(f"HTTP {reply.status} {_one_line(reply.text, 100)}")
                if crop:
                    face = _face(await _faces(asset_id), person_id)
                    if face is None:
                        raise ToolError(f"no face of {name or 'anyone'} found in it")
                    archive.writestr(f"{asset_id}.jpg", await asyncio.to_thread(_crop_face, reply.saved, face, margin))
                else:
                    kind = reply.headers.get("content-type", "").split(";")[0].strip()
                    named = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", reply.headers.get("content-disposition", ""), re.I)
                    ext = Path(named.group(1)).suffix.lower() if named else ""
                    archive.write(reply.saved, f"{asset_id}{ext or mimetypes.guess_extension(kind) or '.jpg'}")
                done += 1
            except ToolError as exc:
                failed.append(f"{asset_id} FAILED: {_one_line(exc, 160)}")
            except Exception as exc:  # a picture Pillow cannot read
                failed.append(f"{asset_id} FAILED: {type(exc).__name__}: {_one_line(exc, 120)}")
            finally:
                core.work_path(temp).unlink(missing_ok=True)

        await _each(ids, one, 4)

    if not done:
        target.unlink(missing_ok=True)
        raise ToolError("nothing was exported:\n" + "\n".join(failed[:20]))
    what = f"faces of {name}" if crop and name else "faces" if crop else "photos"
    return (f"Saved {core.describe(target)}: {done} {what}, named by photo id"
            + (f"\n{len(failed)} left out:\n" + "\n".join(failed[:40]) if failed else ""))


# --- documents (Paperless) -----------------------------------------------------------


@tool
async def documents_search(query: str, limit: int = 10) -> str:
    """Search the scanned documents (Paperless: letters, bills, contracts, manuals) by their text."""
    data = await ask("documents", "GET", "/documents/", params={"query": query, "page_size": max(1, min(int(limit), 50))})
    lines = [f"{data.get('count', 0)} documents match."]
    for doc in data.get("results", []):
        hit = (doc.get("__search_hit__") or {}).get("highlights", "")
        lines.append(f"{doc.get('title')}  [id {doc.get('id')}]  dated {str(doc.get('created'))[:10]}"
                     + (f"\n   {_one_line(_strip_tags(hit), 300)}" if hit else ""))
    return "\n".join(lines)


@tool
async def document_read(id: int, max_chars: int = core.DEFAULT_CHARS, start: int = 0) -> str:
    """Read the text of one scanned document, by the id from documents_search."""
    doc = await ask("documents", "GET", f"/documents/{int(id)}/")
    return clip(f"# {doc.get('title')}\ndated {str(doc.get('created'))[:10]}\n\n{doc.get('content', '')}", max_chars, start)


@tool
async def document_download(id: int, original: bool = False) -> str:
    """Save a scanned document's PDF into the workspace (the archived, searchable version by default)."""
    reply = await services.call(
        services.get("documents"), "GET", f"/documents/{int(id)}/download/",
        params={"original": "true"} if original else None, save_as=None, timeout=300,
    )
    if not reply.ok or not reply.saved:
        raise ToolError(f"Paperless answered HTTP {reply.status}: {(reply.text or '')[:200]}")
    return f"Saved {core.describe(reply.saved)}"


@tool
async def document_upload(file: str, title: str = "") -> str:
    """Add a workspace file (PDF, image, office document) to the scanned documents. Paperless reads its text and files it."""
    path = core.work_path(file, must_exist=True)
    with path.open("rb") as handle:
        reply = await services.call(
            services.get("documents"), "POST", "/documents/post_document/",
            data={"title": title} if title else None,
            files=[("document", (path.name, handle, mimetypes.guess_type(path.name)[0] or "application/octet-stream"))],
            timeout=300,
        )
    if not reply.ok:
        raise ToolError(f"Paperless answered HTTP {reply.status}: {(reply.text or '')[:300]}")
    return f"Handed {path.name} to Paperless; it appears in documents_search in a minute or two."


# --- recipes (Mealie) -------------------------------------------------------------


@tool
async def recipes_search(query: str = "", limit: int = 10) -> str:
    """Search the recipe book (Mealie)."""
    data = await ask("recipes", "GET", "/recipes", params={"search": query, "perPage": max(1, min(int(limit), 50)), "page": 1})
    lines = [f"{item.get('name')}  [slug {item.get('slug')}]" + (f"\n   {_one_line(item.get('description'))}" if item.get("description") else "")
             for item in data.get("items", [])]
    return "\n".join(lines) if lines else "No recipes match."


@tool
async def recipe_read(slug: str) -> str:
    """Read one recipe (ingredients and steps), by the slug from recipes_search."""
    if not re.fullmatch(r"[\w-]+", slug):
        raise ToolError("the slug is the one in square brackets from recipes_search")
    recipe = await ask("recipes", "GET", f"/recipes/{slug}")
    lines = [f"# {recipe.get('name')}", _one_line(recipe.get("description"), 500)]
    for label, key in (("Makes", "recipeYield"), ("Total time", "totalTime")):
        if recipe.get(key):
            lines.append(f"{label}: {recipe[key]}")
    lines.append("\nIngredients:")
    lines += [f"- {i.get('display') or i.get('note') or ''}" for i in recipe.get("recipeIngredient", [])]
    lines.append("\nSteps:")
    lines += [f"{n}. {step.get('text', '').strip()}" for n, step in enumerate(recipe.get("recipeInstructions", []), 1)]
    return "\n".join(lines)


# --- the house (Home Assistant) --------------------------------------------------------


@tool
async def home_states(search: str = "", limit: int = 100) -> str:
    """List the house's devices and sensors with their current state (Home Assistant). `search` filters by name or entity id, e.g. "light", "temperature", "kitchen"."""
    states = await ask("home", "GET", "/states")
    word = search.strip().lower()
    lines = []
    for state in sorted(states, key=lambda s: s.get("entity_id", "")):
        attributes = state.get("attributes") or {}
        name = attributes.get("friendly_name", "")
        if word and word not in f"{state.get('entity_id')} {name}".lower():
            continue
        unit = attributes.get("unit_of_measurement", "")
        lines.append(f"{state.get('entity_id')} = {state.get('state')}{' ' + unit if unit else ''}  ({name})")
    shown = lines[: max(1, min(int(limit), 500))]
    if len(lines) > len(shown):
        shown.append(f"[{len(lines) - len(shown)} more; narrow the search]")
    return "\n".join(shown) if shown else "Nothing matches."


@tool
async def home_call(domain: str, service: str, data: dict[str, Any] | str | None = None) -> str:
    """Control the house: call a Home Assistant service, e.g. domain="light", service="turn_on", data={"entity_id": "light.kitchen", "brightness_pct": 40}."""
    if not re.fullmatch(r"\w+", domain) or not re.fullmatch(r"\w+", service):
        raise ToolError("domain and service are single words, like light and turn_on")
    changed = await ask("home", "POST", f"/services/{domain}/{service}", json_body=_obj(data, "data") or {})
    lines = [f"{s.get('entity_id')} = {s.get('state')}" for s in changed or [] if isinstance(s, dict)]
    return "Done." + ("\n" + "\n".join(lines[:40]) if lines else "")


# --- money (Firefly III) ----------------------------------------------------------


@tool
async def money_accounts(type: str = "asset") -> str:
    """List the household's accounts with balances (Firefly III). type: asset (default), expense, revenue, liabilities or all."""
    data = await ask("money", "GET", "/accounts", params={"type": type, "limit": 200})
    lines = []
    for account in data.get("data", []):
        a = account.get("attributes", {})
        lines.append(f"{a.get('name')}  [id {account.get('id')}]  {a.get('current_balance')} {a.get('currency_code')}  ({a.get('type')})")
    return "\n".join(lines) if lines else "No accounts."


@tool
async def money_transactions(start: str = "", end: str = "", search: str = "", limit: int = 50) -> str:
    """List transactions from the household's books. Dates are YYYY-MM-DD. With `search`: find by text instead (Firefly's search syntax also works, e.g. "category:Groceries amount_more:50")."""
    params: dict[str, Any] = {"limit": max(1, min(int(limit), 200))}
    if search:
        data = await ask("money", "GET", "/search/transactions", params={**params, "query": search})
    else:
        if start:
            params["start"] = start
        if end:
            params["end"] = end
        data = await ask("money", "GET", "/transactions", params={**params, "type": "all"})
    lines = []
    for journal in data.get("data", []):
        for split in journal.get("attributes", {}).get("transactions", []):
            amount = str(split.get("amount", ""))
            amount = amount.rstrip("0").rstrip(".") if "." in amount else amount
            lines.append(
                f"{str(split.get('date'))[:10]}  {split.get('type')}  {amount} {split.get('currency_code')}  "
                f"{split.get('source_name')} -> {split.get('destination_name')}  {_one_line(split.get('description'), 100)}"
                + (f"  [{split.get('category_name')}]" if split.get("category_name") else "")
                + f"  (id {journal.get('id')})"
            )
    return "\n".join(lines) if lines else "No transactions."


# --- workspace files and PDFs -----------------------------------------------------------


@tool
async def files_list() -> str:
    """List the files in the server's scratch workspace (downloads, results of other tools, files the person uploaded)."""
    core.sweep()
    paths = sorted((p for p in core.WORK.iterdir() if p.is_file()), key=lambda p: p.stat().st_mtime, reverse=True)
    return "\n".join(core.describe(p) for p in paths) if paths else "The workspace is empty."


@tool
async def file_text(name: str, max_chars: int = core.DEFAULT_CHARS, start: int = 0) -> str:
    """Read a workspace file as text. PDFs are read page by page; other files are read as plain text."""
    path = core.work_path(name, must_exist=True)
    if path.suffix.lower() == ".pdf":
        return clip(_pdf_text(path), max_chars, start)
    raw = path.read_bytes()[: core.MAX_TEXT_BYTES]
    if b"\x00" in raw[:4096]:
        raise ToolError(f"{path.name} is not a text file. For a scan or image, use pdf_ocr or document_upload.")
    return clip(raw.decode("utf-8", "replace"), max_chars, start)


@tool
async def file_write(name: str, text: str) -> str:
    """Write a text file into the workspace (to upload somewhere or hand to the person)."""
    core.sweep()
    path = core.work_path(name)
    path.write_text(text)
    return f"Wrote {core.describe(path)}"


@tool
async def file_delete(name: str) -> str:
    """Delete a file from the workspace."""
    core.work_path(name, must_exist=True).unlink()
    return "Deleted."


def _page_numbers(spec: str, total: int) -> list[int]:
    pages: list[int] = []
    for part in spec.replace(" ", "").split(","):
        if not part:
            continue
        first, _, last = part.partition("-")
        try:
            a = int(first)
            b = int(last) if last else a
        except ValueError:
            raise ToolError('pages look like "1-3,5,8-10"')
        if not 1 <= a <= b <= total:
            raise ToolError(f"pages must be between 1 and {total}")
        pages += range(a, b + 1)
    if not pages:
        raise ToolError('say which pages, like "1-3,5"')
    return pages


@tool
async def pdf_merge(files: list[str], save_as: str = "merged.pdf") -> str:
    """Join workspace PDFs into one, in the order given."""
    from pypdf import PdfWriter

    writer = PdfWriter()
    for name in files:
        writer.append(str(core.work_path(name, must_exist=True)))
    out = core.work_path(save_as)
    with out.open("wb") as handle:
        writer.write(handle)
    return f"Saved {core.describe(out)}"


@tool
async def pdf_split(file: str, pages: str, save_as: str = "") -> str:
    """Take pages out of a workspace PDF into a new PDF. pages: "1-3,5,8-10" (also reorders: pages come out in the order written)."""
    from pypdf import PdfReader, PdfWriter

    source = core.work_path(file, must_exist=True)
    reader = PdfReader(str(source))
    writer = PdfWriter()
    for number in _page_numbers(pages, len(reader.pages)):
        writer.add_page(reader.pages[number - 1])
    out = core.work_path(save_as or f"{source.stem}-pages.pdf")
    with out.open("wb") as handle:
        writer.write(handle)
    return f"Saved {core.describe(out)}"


@tool
async def pdf_ocr(file: str, languages: str = "eng+rus", save_as: str = "") -> str:
    """Make a scanned PDF searchable by recognising its text (Stirling-PDF). languages: Tesseract codes joined by +, e.g. eng+rus+srp. Then read it with file_text."""
    source = core.work_path(file, must_exist=True)
    with source.open("rb") as handle:
        reply = await services.call(
            services.get("pdf"), "POST", "/misc/ocr-pdf",
            data={"languages": [code for code in languages.split("+") if code], "ocrType": "skip-text", "ocrRenderType": "hocr"},
            files=[("fileInput", (source.name, handle, "application/pdf"))],
            save_as=core.safe_name(save_as or f"{source.stem}-ocr.pdf"), timeout=900,
        )
    if not reply.ok:
        detail = (reply.text or "")[:300]
        raise ToolError(f"Stirling-PDF answered HTTP {reply.status}: {detail}")
    return f"Saved {core.describe(reply.saved)}"


# --- 3D models: the model library (Manyfold), then Sculta -------------------------

from . import geometry, knowledge  # noqa: E402
from .inspection import files_inspect  # noqa: E402
from .metrics import metrics_query  # noqa: E402
from .models import MODEL_TOOLS, models_preview, models_verify  # noqa: E402
from .packages import PACKAGE_TOOLS  # noqa: E402
from .sculta import SCULTA_TOOLS  # noqa: E402
from .wiki import notes_archive, notes_backlinks  # noqa: E402

# Kept in their own modules: metrics, the wiki's links and archive, file checks.
TOOLS.extend([metrics_query, notes_backlinks, notes_archive, files_inspect])
TOOLS.extend(MODEL_TOOLS)
TOOLS.extend([models_verify, models_preview])
# Packages in the model library: models_package_save, models_package_verify.
TOOLS.extend(PACKAGE_TOOLS)
TOOLS.extend(SCULTA_TOOLS)
# The geometry tools only on a server with a geometry worker (GEOMETRY_WORKER_URL).
TOOLS.extend(geometry.registered_tools())
