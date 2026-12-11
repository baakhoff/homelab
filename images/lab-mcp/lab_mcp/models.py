"""Manyfold, the 3D model library: typed tools to search it, read a model or
file, and save Sculta revisions into it.

Every request goes to the fixed Manyfold address in services.SERVICES. Links
in Manyfold's answers (model, file and upload addresses) are only read for
the ids and file names in their paths; they are never fetched, so a token is
never sent anywhere else. Reads use the shared read-only token
(services._manyfold_headers). Wire shapes follow Manyfold v0.154.1; see
clusters/lab/manyfold/README.md#sculta-revisions.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx

from . import core, services
from .core import ToolError

API = services.MANYFOLD_API
SETUP = services.MANYFOLD_SETUP
FILES_PER_PAGE = 50  # file details fetched per models_get call
MAX_COLLECTION_PAGES = 20  # pages of collections walked to find one by name
MAX_INLINE_SOURCE = 100_000  # characters of Sculta source shown in the answer
_PARALLEL = 8

# Manyfold's public ids (PublicIDable): 12 characters from this alphabet.
_PUBLIC_ID = re.compile(r"[bcdfghjklmnpqrstvwxz0-9]{12}")
# What a model or file id may look like here: no slashes, dots or spaces.
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# A Sculta revision saved by models_save: <stem>.<rev>.<part>
REVISION = re.compile(r"^(?P<stem>[^/]+)\.(?P<rev>r\d{8}T\d{6}Z-[0-9a-f]{8})\.(?P<part>sculta\.txt|3mf|png)$")
_PARTS = {"sculta.txt": "source", "3mf": "mesh", "png": "preview"}


class _NoAnswer(Exception):
    """The request may or may not have reached Manyfold."""


def _origin() -> str:
    return services.SERVICES["models"].url


def _check_id(value: Any, what: str = "model_id") -> str:
    text = str(value or "").strip()
    if not _ID.fullmatch(text):
        raise ToolError(f"{what} must be a Manyfold id like 'bcdfghjklmnp' (from models_search), not {text[:80]!r}")
    return text


def _check_filename(value: str) -> str:
    """A file name inside a model: relative, no empty, '.' or '..' parts."""
    parts = value.split("/")
    if (
        not value or len(value) > 1000 or value.startswith("/") or "\\" in value
        or any(part in ("", ".", "..") for part in parts)
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    ):
        raise ToolError(f"file must be a file id or a file name inside the model, not {value[:120]!r}")
    return value


def _raw_path(model_id: str, filename: str) -> str:
    return f"/models/{model_id}/raw/{quote(filename, safe='/')}"


def _id_from(link: Any, before: str) -> str:
    """The id after `before` in a link's path, e.g. ('.../models/abc', '/models/') -> 'abc'."""
    path = urlsplit(str(link or "")).path
    if before not in path:
        return ""
    tail = path.rsplit(before, 1)[1].rstrip("/")
    return tail if _ID.fullmatch(tail) else ""


def _filename_from(content_url: Any, model_id: str) -> str:
    """The file name in a file's contentUrl (/models/<id>/raw/<url-encoded name>)."""
    path = urlsplit(str(content_url or "")).path
    marker = f"/models/{model_id}/raw/"
    if path.count(marker) != 1:
        return ""
    try:
        return _check_filename(unquote(path.split(marker, 1)[1], errors="strict"))
    except (ToolError, UnicodeDecodeError):
        return ""


def _size(count: Any) -> str:
    try:
        size = float(count)
    except (TypeError, ValueError):
        return "size unknown"
    for unit in ("bytes", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            break
        size /= 1024
    return f"{size:.0f} {unit}" if unit == "bytes" else f"{size:.1f} {unit}"


async def _request(
    method: str,
    path: str,
    headers: dict[str, str],
    *,
    params: Any = None,
    content: bytes | None = None,
    limit: int = core.MAX_TEXT_BYTES,
    timeout: float = 60,
) -> tuple[int, httpx.Headers, bytes]:
    """One request to the fixed Manyfold address, redirects not followed, at most `limit` bytes read."""
    try:
        async with core.client().stream(
            method, _origin() + path, headers=headers, params=params, content=content,
            timeout=httpx.Timeout(timeout, connect=10), follow_redirects=False,
        ) as response:
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > limit:
                    break
            return response.status_code, response.headers, bytes(body)
    except httpx.TimeoutException:
        raise _NoAnswer("no answer in time")
    except httpx.HTTPError as exc:
        raise _NoAnswer(type(exc).__name__)


async def _read(path: str, params: Any = None, what: str = "") -> tuple[int, Any]:
    """GET with the read token; JSON back on 200, the status otherwise."""
    headers = await services._manyfold_headers()
    try:
        status, answer_headers, body = await _request("GET", path, headers, params=params)
    except _NoAnswer as exc:
        raise ToolError(f"Manyfold did not answer {what or 'the request'}: {exc}")
    if status in (301, 302, 303, 307, 308):
        raise ToolError(f"Manyfold answered {what or 'the request'} with a redirect, which is not followed")
    if status in (401, 403):
        raise ToolError(
            f"Manyfold refused {what or 'the request'} (HTTP {status}). The API app's token or its owner "
            f"may not be allowed to read this; see {SETUP}."
        )
    if status != 200:
        return status, None
    try:
        return status, json.loads(body)
    except ValueError:
        raise ToolError(f"Manyfold answered {what or 'the request'} with something that is not JSON")


def _page_of(link: Any) -> int:
    found = re.search(r"[?&]page=(\d+)", str(link or ""))
    return int(found.group(1)) if found else 0


def _tag_list(tags: Any) -> list[str]:
    if tags is None:
        return []
    items = tags.split(",") if isinstance(tags, str) else list(tags)
    cleaned = [str(tag).strip() for tag in items if str(tag).strip()]
    if len(cleaned) > 20 or any(len(tag) > 100 for tag in cleaned):
        raise ToolError("tags: at most 20, each at most 100 characters")
    return list(dict.fromkeys(cleaned))


async def _collection_id(collection: str) -> tuple[str, str]:
    """A collection given by id or by name (case-insensitive, exact) -> (id, name)."""
    wanted = collection.strip()
    if _PUBLIC_ID.fullmatch(wanted):
        status, found = await _read(f"/collections/{wanted}", what="the collection")
        if status == 200 and isinstance(found, dict):
            return wanted, str(found.get("name") or wanted)
    matches: list[tuple[str, str]] = []
    page, pages = 1, 1
    while page <= pages:
        if page > MAX_COLLECTION_PAGES:
            raise ToolError(
                f"there are more than {MAX_COLLECTION_PAGES} pages of collections; give the collection's id instead of its name"
            )
        status, listing = await _read("/collections", params={"page": page}, what="the collection list")
        if status != 200 or not isinstance(listing, dict):
            raise ToolError(f"Manyfold answered the collection list with HTTP {status}")
        for member in listing.get("member") or []:
            name = str(member.get("name") or "")
            cid = _id_from(member.get("@id"), "/collections/")
            if cid and name.casefold() == wanted.casefold():
                matches.append((cid, name))
        pages = max(1, _page_of((listing.get("view") or {}).get("last")))
        page += 1
    if not matches:
        raise ToolError(f"no collection named {wanted!r}; models_search without a collection lists everything")
    if len(matches) > 1:
        listed = ", ".join(f"{name} [id {cid}]" for cid, name in matches)
        raise ToolError(f"more than one collection is called {wanted!r}: {listed}. Give the id instead.")
    return matches[0]


async def models_search(query: str = "", tags: list[str] | str | None = None, collection: str = "", page: int = 1) -> str:
    """Search the 3D model library (Manyfold) by words in the name, tags (all must match) and a collection (its name or id). One page at a time; the answer says how to get the next page. Gives each model's id for models_get and models_save."""
    try:
        page = int(page)
    except (TypeError, ValueError):
        raise ToolError("page must be a whole number, 1 or more")
    if page < 1:
        raise ToolError("page must be 1 or more")
    query = str(query or "").strip()
    if len(query) > 200:
        raise ToolError("query: at most 200 characters")
    tag_list = _tag_list(tags)
    params: list[tuple[str, Any]] = [("page", page)]
    if query:
        params.append(("q", query))
    params += [("tag[]", tag) for tag in tag_list]
    shown_collection = ""
    collection = str(collection or "").strip()
    if collection:
        cid, shown_collection = await _collection_id(collection)
        params.append(("collection", cid))
    status, listing = await _read("/models", params=params, what="the search")
    if status != 200 or not isinstance(listing, dict):
        raise ToolError(f"Manyfold answered the search with HTTP {status}")
    total = int(listing.get("totalItems") or 0)
    pages = max(1, _page_of((listing.get("view") or {}).get("last")))
    asked = []
    if query:
        asked.append(f"words {query!r}")
    if tag_list:
        asked.append("tags " + ", ".join(tag_list))
    if shown_collection:
        asked.append(f"collection {shown_collection}")
    lines = [
        f"{total} model{'s' if total != 1 else ''}"
        + (f" matching {'; '.join(asked)}" if asked else " in the library")
        + f", page {page} of {pages}:"
    ]
    members = listing.get("member") or []
    for member in members:
        mid = _id_from(member.get("@id"), "/models/")
        lines.append(f"- {member.get('name') or '(no name)'}  [id {mid or '?'}]")
    if not members:
        lines.append("(no models on this page)")
    if page < pages:
        again = [f"query={query!r}"] if query else []
        if tag_list:
            again.append(f"tags={tag_list!r}")
        if collection:
            again.append(f"collection={dict(params)['collection']!r}")
        again.append(f"page={page + 1}")
        lines.append(f"More: models_search({', '.join(again)})")
    else:
        lines.append("This is the last page.")
    lines.append("Open one with models_get(model_id).")
    return "\n".join(lines)


async def _file_details(model_id: str, entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each listed file's real name and size, from its own detail page."""
    gate = asyncio.Semaphore(_PARALLEL)

    async def one(entry: dict[str, Any]) -> dict[str, Any]:
        fid = _id_from(entry.get("@id"), "/model_files/")
        row = {"id": fid, "display": str(entry.get("name") or ""), "type": str(entry.get("encodingFormat") or ""),
               "filename": "", "size": None, "problem": ""}
        if not fid:
            row["problem"] = "no file id in Manyfold's answer"
            return row
        async with gate:
            status, detail = await _read(f"/models/{model_id}/model_files/{fid}", what="a file's details")
        if status != 200 or not isinstance(detail, dict):
            row["problem"] = f"details unavailable (HTTP {status})"
            return row
        row["filename"] = _filename_from(detail.get("contentUrl"), model_id)
        row["size"] = detail.get("contentSize")
        if not row["filename"]:
            row["problem"] = "file name not readable from Manyfold's answer"
        return row

    return list(await asyncio.gather(*(one(entry) for entry in entries)))


def _revisions(rows: list[dict[str, Any]]) -> list[str]:
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        match = REVISION.match(row["filename"])
        if match:
            entry = found.setdefault(match["rev"], {"stem": match["stem"], "parts": {}})
            entry["parts"][_PARTS[match["part"]]] = row["id"]
    lines = []
    for rev in sorted(found, reverse=True):
        parts = found[rev]["parts"]
        shown = ", ".join(
            f"{role} [file {parts[role]}]" if role in parts else f"{role} missing" for role in ("source", "mesh", "preview")
        )
        lines.append(f"- {rev}  {found[rev]['stem']}: {shown}")
    return lines


async def _download(model_id: str, filename: str) -> tuple[Path, bytes | None]:
    """The file's bytes into the workspace; for Sculta source also returned in memory."""
    headers = {**await services._manyfold_headers(), "Accept": "*/*"}
    limit = core.MAX_FILE_BYTES
    core.sweep()
    final = core.work_path(f"{model_id}-{Path(filename).name}")
    part = final.with_name(final.name + ".part")
    keep_text = filename.endswith(".sculta.txt")
    text = bytearray()
    try:
        async with core.client().stream(
            "GET", _origin() + _raw_path(model_id, filename), headers=headers,
            timeout=httpx.Timeout(120, connect=10), follow_redirects=False,
        ) as response:
            if response.status_code == 404:
                raise ToolError(f"no file named {filename!r} in model {model_id} (or no such model)")
            if response.status_code in (401, 403):
                raise ToolError(f"Manyfold refused the download (HTTP {response.status_code}); see {SETUP}")
            if response.status_code != 200:
                raise ToolError(f"Manyfold answered the download with HTTP {response.status_code}")
            declared = response.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > limit:
                raise ToolError(f"the file is larger than the {limit >> 20} MB limit")
            size = 0
            with part.open("wb") as out:
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > limit:
                        raise ToolError(f"the file is larger than the {limit >> 20} MB limit")
                    out.write(chunk)
                    if keep_text and size <= core.MAX_TEXT_BYTES:
                        text += chunk
            part.replace(final)
    except httpx.TimeoutException:
        raise ToolError("Manyfold did not answer the download in time")
    except httpx.HTTPError as exc:
        raise ToolError(f"the download from Manyfold failed: {type(exc).__name__}")
    finally:
        part.unlink(missing_ok=True)
    return final, (bytes(text) if keep_text and final.stat().st_size <= core.MAX_TEXT_BYTES else None)


async def _get_file(model_id: str, file: str) -> str:
    filename = ""
    if _PUBLIC_ID.fullmatch(file):
        status, detail = await _read(f"/models/{model_id}/model_files/{file}", what="the file's details")
        if status == 200 and isinstance(detail, dict):
            filename = _filename_from(detail.get("contentUrl"), model_id)
            if not filename:
                raise ToolError("Manyfold's answer for that file has no usable file name")
    if not filename:
        filename = _check_filename(file)
    saved, source = await _download(model_id, filename)
    lines = [f"{filename} from model {model_id}: {core.describe(saved)}"]
    if source is not None:
        digest = hashlib.sha256(source).hexdigest()
        try:
            code = source.decode("utf-8")
        except UnicodeDecodeError:
            code = None
        match = REVISION.match(filename)
        stem = match["stem"] if match else Path(filename).name.split(".")[0]
        lines.append(f"Sculta source, {len(source)} bytes, sha256 {digest}.")
        if code is None:
            lines.append("It is not valid UTF-8, so it is not shown; use the workspace copy.")
        elif len(code) > MAX_INLINE_SOURCE:
            lines.append(f"It is longer than {MAX_INLINE_SOURCE} characters, so it is not shown; use the workspace copy.")
        else:
            lines += ["----- source begins on the next line -----", code, "----- source ended on the line above -----"]
        lines.append(
            f'To save an edited version as a new revision: models_save(name="{stem}", code=<the whole edited source>, '
            f'model_id="{model_id}")'
        )
    return "\n".join(lines)


async def models_get(model_id: str, file: str = "", page: int = 1) -> str:
    """Open one model of the 3D model library (Manyfold): its link, tags, Sculta revisions (newest first) and files with real names and sizes, 50 files per page. With `file` (a file id or file name from that list) the file is copied into the workspace for download; a Sculta source (.sculta.txt) is also shown in full, ready to edit and save with models_save."""
    model_id = _check_id(model_id)
    file = str(file or "").strip()
    if file:
        if not _PUBLIC_ID.fullmatch(file):
            _check_filename(file)
        return await _get_file(model_id, file)
    try:
        page = int(page)
    except (TypeError, ValueError):
        raise ToolError("page must be a whole number, 1 or more")
    if page < 1:
        raise ToolError("page must be 1 or more")
    status, model = await _read(f"/models/{model_id}", what="the model")
    if status == 404:
        raise ToolError(f"no model with id {model_id!r} (or this API app cannot see it); find one with models_search")
    if status != 200 or not isinstance(model, dict):
        raise ToolError(f"Manyfold answered the model with HTTP {status}")
    entries = [part for part in model.get("hasPart") or [] if isinstance(part, dict)]
    pages = max(1, -(-len(entries) // FILES_PER_PAGE))
    shown = entries[(page - 1) * FILES_PER_PAGE : page * FILES_PER_PAGE]
    rows = await _file_details(model_id, shown)
    lines = [f"{model.get('name') or '(no name)'}  [id {model_id}]"]
    if model.get("@id"):
        lines.append(f"Link: {model['@id']}")
    if model.get("keywords"):
        lines.append("Tags: " + ", ".join(str(tag) for tag in model["keywords"]))
    license_id = (model.get("spdx:license") or {}).get("licenseId")
    if license_id:
        lines.append(f"License: {license_id}")
    collections = [_id_from(ref.get("@id"), "/collections/") for ref in model.get("isPartOf") or [] if isinstance(ref, dict)]
    if any(collections):
        lines.append("Collections (ids): " + ", ".join(c for c in collections if c))
    revisions = _revisions(rows)
    if revisions:
        lines.append("Sculta revisions on this page, newest first (open a source with models_get(model_id, file=<its file id>)):")
        lines += revisions
    first = (page - 1) * FILES_PER_PAGE + 1
    if not entries:
        lines.append("Files: none yet.")
    elif not rows:
        lines.append(f"Files: {len(entries)}, so page {page} is past the end (last page {pages}).")
    else:
        lines.append(f"Files {first}-{first + len(rows) - 1} of {len(entries)}:")
        for row in rows:
            name = row["filename"] or row["display"] or "(no name)"
            extra = row["problem"] or _size(row["size"])
            lines.append(f"- {name}  {extra}  {row['type']}  [file {row['id'] or '?'}]")
        if page < pages:
            lines.append(f'More files: models_get(model_id="{model_id}", page={page + 1})')
    lines.append("Get a file with models_get(model_id, file=<file id or name>).")
    return "\n".join(lines)


MODEL_TOOLS = [models_search, models_get]
