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
import base64
import hashlib
import io
import json
import os
import re
import secrets
import stat
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

import httpx
from PIL import Image

from . import core, services
from .core import ToolError
from .sculta import MAX_CODE_CHARS, _note, heavy_call

API = services.MANYFOLD_API
SETUP = services.MANYFOLD_SETUP
FILES_PER_PAGE = 50
REVISIONS_PER_PAGE = 10
_REVISION_DETAILS = 5  # per group; never guess completeness if it exceeds this
MAX_COLLECTION_PAGES = 20  # pages of collections walked to find one by name
MAX_INLINE_SOURCE = 100_000  # characters of Sculta source shown in the answer
_PARALLEL = 8
SAVE_WAIT_SECONDS = 120.0  # how long models_save waits for Manyfold's import jobs
SAVE_POLL_SECONDS = 2.0
UPLOAD_CHUNK = 16 << 20
SAVE_SCOPE = "write upload"  # the save path's own token; never cached, never used for reads
MAX_PREVIEW_BYTES = 16 << 20  # a PNG models_preview attaches
MAX_PREVIEW_SIDE = 4096  # pixels, each side
MAX_PREVIEW_PIXELS = 4096 * 4096

# Manyfold's public ids (PublicIDable): 12 characters from this alphabet.
_PUBLIC_ID = re.compile(r"[bcdfghjklmnpqrstvwxz0-9]{12}")
# What a model or file id may look like here: no slashes, dots or spaces.
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# A Sculta revision saved by models_save: <stem>.<rev>.<part>
REVISION = re.compile(r"^(?P<stem>[^/]+)\.(?P<rev>r\d{8}T\d{6}Z-[0-9a-f]{8})\.(?P<part>sculta\.txt|3mf|png)$")
# Manyfold's summary humanizes names (e.g. "Bracket.R20261211t090000z 1a1b1c1d").
_REVISION_HINT = re.compile(r"\.((?:r\d{8}t\d{6}z))[- ]([0-9a-f]{8})(?=\.|$)", re.I)
_PARTS = {"sculta.txt": "source", "3mf": "mesh", "png": "preview"}
_UPLOAD_ID = re.compile(r"[A-Za-z0-9_-]{8,128}")
_MESH_START = b"PK\x03\x04"  # a 3MF file is a zip
_PNG_START = b"\x89PNG\r\n\x1a\n"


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

    # Wait for every detail request to finish or be cancelled before returning.
    results = await asyncio.gather(*(one(entry) for entry in entries), return_exceptions=True)
    rows = []
    for result in results:
        if isinstance(result, BaseException):
            raise result
        rows.append(result)
    return rows


def _revision_groups(entries: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Find candidate tags in the size-bounded model response, not just its current file page."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        matches = list(_REVISION_HINT.finditer(str(entry.get("name") or "")))
        if matches:
            stamp, suffix = matches[-1].groups()
            rev = "r" + stamp[1:].upper() + "-" + suffix.lower()
            group = groups.setdefault(rev, [])
            if len(group) <= _REVISION_DETAILS:  # keep one extra to flag an ambiguous group
                group.append(entry)
    return groups


def _revisions(rev: str, rows: list[dict[str, Any]]) -> list[str]:
    found: dict[str, dict[str, str]] = {}
    unknown = False
    for row in rows:
        match = REVISION.fullmatch(row["filename"])
        if match and match["rev"] == rev and row["id"]:
            found.setdefault(match["stem"], {})[_PARTS[match["part"]]] = row["id"]
        elif not row["filename"]:
            unknown = True
    lines = []
    for stem, parts in sorted(found.items()):
        shown = ", ".join(
            f"{role} [file {parts[role]}]" if role in parts else f"{role} {'unconfirmed' if unknown else 'missing'}"
            for role in ("source", "mesh", "preview")
        )
        lines.append(f"- {rev}  {stem}: {shown}")
    if unknown and not lines:
        lines.append(f"- {rev}: file details unavailable; revision not confirmed")
    return lines


async def _download(model_id: str, filename: str) -> tuple[Path, str, bytes | None]:
    """The file's bytes into the workspace, their sha256, and for Sculta source the bytes too."""
    headers = {**await services._manyfold_headers(), "Accept": "*/*"}
    limit = core.MAX_FILE_BYTES
    core.sweep()
    suffix = Path(filename).suffix.lower()
    if suffix not in {".glb", ".gltf", ".obj", ".stl", ".3mf", ".step", ".stp", ".png", ".svg", ".txt"}:
        suffix = ".bin"
    part = None
    keep_text = filename.endswith(".sculta.txt")
    text = bytearray()
    digest = hashlib.sha256()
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
            with tempfile.NamedTemporaryFile(dir=core.WORK, prefix=".manyfold-", suffix=".part", delete=False) as out:
                part = Path(out.name)
                async for chunk in response.aiter_bytes(chunk_size=64 << 10):
                    size += len(chunk)
                    if size > limit:
                        raise ToolError(f"the file is larger than the {limit >> 20} MB limit")
                    out.write(chunk)
                    digest.update(chunk)
                    if keep_text and size <= core.MAX_TEXT_BYTES:
                        text += chunk
        for _ in range(3):
            final = core.WORK / f"manyfold-{secrets.token_hex(16)}{suffix}"
            try:
                os.link(part, final)  # atomic publication, never replaces an existing name
            except FileExistsError:
                continue
            break
        else:
            raise ToolError("could not allocate a new workspace file name; try again")
    except httpx.TimeoutException:
        raise ToolError("Manyfold did not answer the download in time")
    except httpx.HTTPError as exc:
        raise ToolError(f"the download from Manyfold failed: {type(exc).__name__}")
    finally:
        if part is not None:
            part.unlink(missing_ok=True)
    source = bytes(text) if keep_text and size <= core.MAX_TEXT_BYTES else None
    return final, digest.hexdigest(), source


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
    saved, digest, source = await _download(model_id, filename)
    lines = [f"{filename} from model {model_id}, sha256 {digest}: {core.describe(saved)}"]
    if source is not None:
        try:
            code = source.decode("utf-8")
        except UnicodeDecodeError:
            code = None
        match = REVISION.match(filename)
        stem = match["stem"] if match else Path(filename).name.split(".")[0]
        lines.append(f"Sculta source, {len(source)} bytes.")
        if code is None:
            lines.append("It is not valid UTF-8, so it is not shown; use the workspace copy.")
        elif len(code) > MAX_INLINE_SOURCE:
            lines.append(f"It is longer than {MAX_INLINE_SOURCE} characters, so it is not shown; use the workspace copy.")
        else:
            ending = "" if code.endswith("\n") else "\n[the source does not end with a newline]\n"
            lines.append(f"----- source begins on the next line -----\n{code}{ending}----- source ended -----")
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
    groups = _revision_groups(entries)
    rev_pages = -(-len(groups) // REVISIONS_PER_PAGE)
    tags = sorted(groups, reverse=True)[(page - 1) * REVISIONS_PER_PAGE : page * REVISIONS_PER_PAGE]

    def key(entry: dict[str, Any]) -> str | int:
        return _id_from(entry.get("@id"), "/model_files/") or id(entry)

    candidates = (entry for tag in tags if len(groups[tag]) <= _REVISION_DETAILS for entry in groups[tag])
    selected = {key(entry): entry for entry in (*shown, *candidates)}
    details = dict(zip(selected, await _file_details(model_id, list(selected.values()))))
    rows = [details[key(entry)] for entry in shown]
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
    if tags:
        lines.append(f"Sculta revisions (page {page} of {rev_pages}, newest first; open a source with models_get(model_id, file=<its file id>)):")
        for tag in tags:
            if len(groups[tag]) > _REVISION_DETAILS:
                lines.append(f"- {tag}: too many candidate files to confirm this revision")
            else:
                lines += _revisions(tag, [details[key(entry)] for entry in groups[tag]])
        if page < rev_pages:
            lines.append(f'More revisions: models_get(model_id="{model_id}", page={page + 1})')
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


# --- saving a Sculta revision ---------------------------------------------------


@dataclass
class _Part:
    role: str
    filename: str
    data: bytes
    state: str = "pending"
    note: str = ""
    file_id: str = ""

    @property
    def sha(self) -> str:
        return hashlib.sha256(self.data).hexdigest()


class _Refused(Exception):
    """Manyfold clearly said no; nothing was added to any model."""


def _save_enabled() -> bool:
    return services.env("MANYFOLD_SAVE_ENABLED").lower() == "true"


def _revision_tag() -> str:
    """Unique per save: UTC time to the second, then 32 random bits."""
    return f"r{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{secrets.token_hex(4)}"


def _stem(name: str) -> str:
    stem = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60].strip("-")
    return stem or "design"


def _write_headers(token: str, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", **extra}


def _check_outputs(built: Any) -> tuple[bytes, bytes]:
    if not (isinstance(built, tuple) and len(built) == 2 and all(isinstance(item, bytes) for item in built)):
        raise ToolError("Sculta returned something other than a 3MF and a PNG, so nothing was saved")
    mesh, preview = built
    if not mesh.startswith(_MESH_START):
        raise ToolError("Sculta's 3MF is empty or not a 3MF file, so nothing was saved")
    if not preview.startswith(_PNG_START):
        raise ToolError("Sculta's preview is empty or not a PNG, so nothing was saved")
    if max(len(mesh), len(preview)) > core.MAX_FILE_BYTES:
        raise ToolError(f"Sculta's output is larger than the {core.MAX_FILE_BYTES >> 20} MB limit, so nothing was saved")
    return mesh, preview


async def _check_target(model_id: str, parts: list[_Part]) -> str:
    """The model exists and none of the new names is taken (a taken name would be replaced)."""
    status, model = await _read(f"/models/{model_id}", what="the model")
    if status == 404:
        raise ToolError(f"no model with id {model_id!r} (or this API app cannot see it); nothing was saved")
    if status != 200 or not isinstance(model, dict):
        raise ToolError(f"Manyfold answered the model with HTTP {status}; nothing was saved")
    headers = {**await services._manyfold_headers(), "Accept": "*/*"}
    for part in parts:
        try:
            status, _, _ = await _request("HEAD", _raw_path(model_id, part.filename), headers, limit=0)
        except _NoAnswer as exc:
            raise ToolError(f"could not check whether {part.filename} is free ({exc}); nothing was written")
        if status == 200:
            raise ToolError(
                f"model {model_id} already has a file named {part.filename!r}; nothing was written. "
                "Save again: each save picks a new revision name."
            )
        if status != 404:
            raise ToolError(f"could not check whether {part.filename} is free (HTTP {status}); nothing was written")
    return str(model.get("name") or "")


async def _upload(token: str, part: _Part) -> str:
    """One file through Manyfold's tus endpoint; returns the upload's id URL on the fixed origin."""
    metadata = "filename " + base64.b64encode(part.filename.encode()).decode()
    headers = _write_headers(token, **{"Tus-Resumable": "1.0.0", "Upload-Length": str(len(part.data)), "Upload-Metadata": metadata})
    try:
        status, answer, _ = await _request("POST", "/upload", headers, limit=4096)
    except _NoAnswer as exc:
        raise _Refused(f"starting the upload of {part.filename} got no answer ({exc})")
    if status != 201:
        raise _Refused(f"Manyfold refused to start the upload of {part.filename} (HTTP {status})")
    path = urlsplit(answer.get("location", "")).path.rstrip("/")
    upload_id = path.rsplit("/", 1)[-1]
    if not path.endswith(f"/upload/{upload_id}") or not _UPLOAD_ID.fullmatch(upload_id):
        raise _Refused(f"Manyfold's answer to the upload of {part.filename} had no usable upload address")
    offset = 0
    while offset < len(part.data):
        chunk = part.data[offset : offset + UPLOAD_CHUNK]
        headers = _write_headers(token, **{
            "Tus-Resumable": "1.0.0", "Content-Type": "application/offset+octet-stream", "Upload-Offset": str(offset),
        })
        try:
            status, answer, _ = await _request("PATCH", f"/upload/{upload_id}", headers, content=chunk, limit=4096, timeout=300)
        except _NoAnswer as exc:
            raise _Refused(f"the upload of {part.filename} got no answer ({exc})")
        if status != 204:
            raise _Refused(f"the upload of {part.filename} failed (HTTP {status})")
        if answer.get("upload-offset") != str(offset + len(chunk)):
            raise _Refused(f"Manyfold confirmed a different amount of {part.filename} than was sent")
        offset += len(chunk)
    return f"{_origin()}/upload/{upload_id}"


def _errors_of(body: bytes) -> str:
    """Manyfold's validation errors ({"field": ["message"]}), shortened; nothing else of the answer."""
    try:
        found = json.loads(body)
    except ValueError:
        return ""
    if not isinstance(found, dict):
        return ""
    shown = [f"{key} {' '.join(str(m) for m in value)}" for key, value in found.items() if isinstance(value, list)]
    return ("; ".join(shown))[:200]


async def _verify(model_id: str, parts: list[_Part], rev: str = "") -> tuple[str, str]:
    """One absolute deadline for read-back, including authentication and optional metadata."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SAVE_WAIT_SECONDS
    try:
        async with asyncio.timeout_at(deadline):
            await _poll_parts(model_id, parts, deadline)
            if rev and loop.time() < deadline:
                return await _model_facts(model_id, parts, rev)
    except TimeoutError:
        if any(part.state == "pending" for part in parts):
            _note(failure_kind="timeout")
        for part in parts:
            if part.state == "pending":
                last = f"; last check: {part.note}" if part.note else ""
                part.note = f"verification deadline reached ({SAVE_WAIT_SECONDS:g} s){last}"
    return "", ""


async def _poll_parts(model_id: str, parts: list[_Part], deadline: float) -> None:
    loop = asyncio.get_running_loop()
    while True:
        for part in parts:
            if part.state != "pending":
                continue
            if loop.time() >= deadline:
                raise TimeoutError
            try:
                headers = {**await services._manyfold_headers(), "Accept": "*/*"}
                if loop.time() >= deadline:
                    raise TimeoutError
                status, _, data = await _request("GET", _raw_path(model_id, part.filename), headers, limit=len(part.data))
                if loop.time() >= deadline:
                    raise TimeoutError
            except ToolError as exc:
                part.note = f"could not read it back: {exc}"
                continue
            except _NoAnswer as exc:
                part.note = f"reading it back got no answer ({exc})"
                continue
            if status == 200 and data == part.data:
                part.state, part.note = "verified", ""
            elif status == 200:
                part.state = "MISMATCH"
                more = "more than " if len(data) > len(part.data) else ""
                part.note = (
                    f"Manyfold has different bytes ({more}{len(data)} bytes, sha256 {hashlib.sha256(data).hexdigest()}; "
                    f"sent {len(part.data)} bytes, sha256 {part.sha})"
                )
            elif status == 404:
                part.note = ""
            else:
                part.note = f"reading it back answered HTTP {status}"
        if all(part.state != "pending" for part in parts):
            return
        await asyncio.sleep(SAVE_POLL_SECONDS)


async def _model_facts(model_id: str, parts: list[_Part], rev: str) -> tuple[str, str]:
    """The model's link and name, and the new files' ids (found by the revision tag in their display names)."""
    try:
        status, model = await _read(f"/models/{model_id}", what="the model")
    except ToolError:
        return "", ""
    if status != 200 or not isinstance(model, dict):
        return "", ""
    key = re.sub(r"[^a-z0-9]", "", rev.lower())
    candidates = [
        entry for entry in model.get("hasPart") or []
        if isinstance(entry, dict) and key in re.sub(r"[^a-z0-9]", "", str(entry.get("name") or "").lower())
    ][:12]
    try:
        rows = await _file_details(model_id, candidates)
    except ToolError:
        rows = []
    found = {row["filename"]: row["id"] for row in rows if row["filename"] and row["id"]}
    for part in parts:
        part.file_id = found.get(part.filename, "")
    return str(model.get("@id") or ""), str(model.get("name") or "")


def _part_line(part: _Part) -> str:
    where = f"  [file {part.file_id}]" if part.file_id else ""
    if part.state == "verified":
        return f"- {part.role} {part.filename}: verified, {_size(len(part.data))}, sha256 {part.sha}{where}"
    if part.state == "MISMATCH":
        return f"- {part.role} {part.filename}: MISMATCH: {part.note}{where}"
    waited = f"not in the model after {SAVE_WAIT_SECONDS:g} s"
    return f"- {part.role} {part.filename}: pending: {part.note or waited}; expected sha256 {part.sha}"


def _verify_call(model_id: str, rev: str, parts: list[_Part]) -> str:
    """The exact models_verify call that checks this save later."""
    expected = ", ".join(f'"{part.role}": "{part.sha}"' for part in parts)
    return f'models_verify(model_id="{model_id}", revision="{rev}", expected={{{expected}}})'


async def models_save(name: str, code: str, model_id: str = "", tags: list[str] | str | None = None) -> str:
    """Save Sculta source (self-contained, mm) into the 3D model library (Manyfold) as one revision: the exact source (.sculta.txt), a 3MF and a PNG preview, under new unique names. Without model_id it makes a new model called `name`; with model_id (from models_search or models_get) it adds the revision to that exact model and never replaces its files. Each file is read back and compared before the save counts as done. Off unless the server has MANYFOLD_SAVE_ENABLED=true."""
    if not _save_enabled():
        _note(failure_kind="disabled")
        raise ToolError(
            "saving to Manyfold is switched off on this server: it needs MANYFOLD_SAVE_ENABLED=true and an API app "
            f"allowed read, write and upload; see {SETUP}. Nothing was saved."
        )
    return await _save_revision(name, code, model_id, tags)


@heavy_call
async def _save_revision(name: str, code: str, model_id: str, tags: list[str] | str | None) -> str:
    name = str(name or "").strip()
    if not name or len(name) > 200 or any(ord(ch) < 32 for ch in name):
        raise ToolError("name must be one line of 1 to 200 characters")
    if not isinstance(code, str) or len(code) > MAX_CODE_CHARS or not code.strip():
        raise ToolError(f"code must be the whole Sculta source to save, up to {MAX_CODE_CHARS} characters")
    try:
        source = code.encode("utf-8")
    except UnicodeEncodeError:
        raise ToolError("code is not valid text (it cannot be written as UTF-8)")
    if len(source) > core.MAX_TEXT_BYTES:
        raise ToolError(f"code is larger than {core.MAX_TEXT_BYTES >> 20} MB")
    model_id = _check_id(model_id) if str(model_id or "").strip() else ""
    tag_list = _tag_list(tags)
    if model_id and tag_list:
        raise ToolError("tags can only be given for a new model (without model_id); nothing was saved")
    try:
        from .sculta import revision_outputs
    except ImportError:
        raise ToolError("Sculta is not part of this lab-mcp build, so the 3MF and preview cannot be made. Nothing was saved.")
    try:
        built = await revision_outputs(code)
    except ToolError as exc:
        raise ToolError(f"Sculta could not build this source, so nothing was saved: {exc}")
    except Exception as exc:
        raise ToolError(f"Sculta failed ({type(exc).__name__}), so nothing was saved")
    mesh, preview = _check_outputs(built)

    rev = _revision_tag()
    stem = _stem(name)
    parts = [
        _Part("source", f"{stem}.{rev}.sculta.txt", source),
        _Part("mesh", f"{stem}.{rev}.3mf", mesh),
        _Part("preview", f"{stem}.{rev}.png", preview),
    ]
    await services._manyfold_headers()  # reading back must work before anything is written
    if model_id:
        await _check_target(model_id, parts)
    try:
        token, _ = await services.manyfold_token(SAVE_SCOPE)
    except ToolError as exc:
        raise ToolError(f"{exc} Nothing was saved.")

    try:
        uploads = [await _upload(token, part) for part in parts]
    except _Refused as exc:
        raise ToolError(
            f"NOT SAVED: {exc}. Nothing was added to Manyfold: uploads are not part of any model until they are "
            f"attached. The API app's owner needs the contributor role and the app needs the upload scope; see {SETUP}."
        )
    files = [{"id": url, "name": part.filename} for url, part in zip(uploads, parts)]
    json_headers = _write_headers(token, Accept=API, **{"Content-Type": API})
    attach_note = ""
    if model_id:
        try:
            status, _, body = await _request(
                "POST", f"/models/{model_id}/model_files", json_headers,
                content=json.dumps({"files": files}).encode(), limit=65536,
            )
        except _NoAnswer as exc:
            status, body = 0, b""
            attach_note = f"Manyfold gave no answer when the files were attached ({exc}); reading back settled it."
        if 400 <= status < 500:
            errors = _errors_of(body)
            raise ToolError(
                f"NOT SAVED: Manyfold refused to add the files to model {model_id} (HTTP {status}"
                f"{': ' + errors if errors else ''}). Nothing was added. The API app's owner needs permission to "
                f"edit that model and the app needs the write scope; see {SETUP}."
            )
        if status and status not in (201, 202):
            attach_note = f"Manyfold answered HTTP {status} when the files were attached; reading back settled it."
        new = False
    else:
        body_json = {"name": name, "files": files, **({"keywords": tag_list} if tag_list else {})}
        unclear = ""
        try:
            status, answer, body = await _request("POST", "/models", json_headers, content=json.dumps(body_json).encode(), limit=65536)
        except _NoAnswer as exc:
            status, answer, body = 0, httpx.Headers(), b""
            unclear = f"gave no answer ({exc})"
        if 400 <= status < 500:
            errors = _errors_of(body)
            raise ToolError(
                f"NOT SAVED: Manyfold refused to create the model (HTTP {status}{': ' + errors if errors else ''}). "
                f"Nothing was added. The API app's owner needs the contributor role and the app needs the write scope; see {SETUP}."
            )
        location = urlsplit(answer.get("location", "")).path.rstrip("/")
        model_id = _id_from(location, "/models/") if status == 201 and location.count("/") == 2 else ""
        if not model_id:
            unclear = unclear or (f"answered HTTP {status}" if status != 201 else "did not say which model it made")
            raise ToolError(
                f"UNKNOWN: Manyfold {unclear} when asked to create the model {name!r}, so it is not known whether it "
                f"exists. It was not retried, to avoid a second copy. Its files would be named {stem}.{rev}.sculta.txt, "
                f".3mf and .png. Look with models_search(query={name!r}) and models_get; once you have its id, "
                f'models_verify(model_id=<its id>, revision="{rev}") checks the files by reading only. If the model '
                "is not there after a few minutes, save again."
            )
        new = True

    link, model_name = await _verify(model_id, parts, rev)
    shown = f"{(model_name or name)!r} [id {model_id}]"
    where = "as a new model" if new else "added to the existing model"
    verified = sum(part.state == "verified" for part in parts)
    if verified < len(parts):
        lines = [
            f"NOT SAVED: revision {rev} was sent to {'a new' if new else 'the existing'} model {shown}, "
            f"but only {verified} of {len(parts)} files were verified by reading them back:",
            *(_part_line(part) for part in parts),
            "Nothing was deleted or overwritten. Manyfold adds uploaded files in background jobs, so a pending file "
            "may still arrive. Check it in a few minutes, before saving again, with this call (it only reads and is "
            f'safe to repeat): {_verify_call(model_id, rev, parts)}. models_get(model_id="{model_id}") lists the '
            "model's files. Only if a file is still absent then, call models_save with "
            f'model_id="{model_id}": it adds a new revision under new names and leaves these files alone.',
        ]
        if attach_note:
            lines.insert(1, attach_note)
        raise ToolError("\n".join(lines))
    source_ref = parts[0].file_id or parts[0].filename
    lines = [f"Saved revision {rev} {where} {shown}."]
    if link:
        lines.append(f"Link: {link}")
    if attach_note:
        lines.append(attach_note)
    lines.append("Each file was read back from Manyfold and matches what was sent:")
    lines += [_part_line(part) for part in parts]
    lines.append(
        f'To edit: models_get(model_id="{model_id}", file="{source_ref}") gives the exact source; '
        f'models_save(name={name!r}, code=<the whole edited source>, model_id="{model_id}") adds the next revision.'
    )
    return "\n".join(lines)


# --- verifying what a model holds, by reading only -----------------------------------

_ROLES = (("source", "sculta.txt"), ("mesh", "3mf"), ("preview", "png"))
_VERIFY_DETAILS = 12  # files that look like one revision; more is unclear and never guessed
_EXACT_DETAILS = 50  # cap for checks that need the complete list of real filenames
_SHA256 = re.compile(r"[0-9a-f]{64}")
_REVISION_TAG = re.compile(r"r(\d{8})t(\d{6})z-([0-9a-f]{8})", re.I)
_REDIRECTS = (301, 302, 303, 307, 308)
_SHOWN = {
    "match": "match", "MISMATCH": "MISMATCH", "read": "no expected sha256", "absent": "absent",
    "unreadable": "unreadable", "unconfirmed": "unconfirmed",
}


@dataclass
class _Check:
    label: str
    filename: str = ""
    file_id: str = ""
    expected: str = ""
    state: str = ""
    size: int = 0
    sha: str = ""
    note: str = ""


def _check_revision(value: Any) -> str:
    """A Sculta revision tag in its canonical form, e.g. r20261211T090000Z-1a1b1c1d."""
    text = str(value or "").strip()
    match = _REVISION_TAG.fullmatch(text)
    if not match:
        raise ToolError(
            "revision must be a Sculta revision tag like 'r20261211T090000Z-1a1b1c1d' (from models_save or "
            f"models_get), not {text[:80]!r}"
        )
    day, clock, suffix = match.groups()
    return f"r{day}T{clock}Z-{suffix.lower()}"


def _check_sha(value: Any, what: str) -> str:
    text = value.strip().lower() if isinstance(value, str) else ""
    if not _SHA256.fullmatch(text):
        raise ToolError(f"{what} must be a sha256: 64 hex digits, as models_save printed it")
    return text


def _expected_by_role(expected: Any) -> dict[str, str]:
    if expected is None or expected == "" or expected == {}:
        return {}
    if not isinstance(expected, dict):
        raise ToolError(
            'for a revision, expected maps roles to sha256s: {"source": "<sha256>", "mesh": "<sha256>", '
            '"preview": "<sha256>"} (any of them)'
        )
    wanted: dict[str, str] = {}
    for role, value in expected.items():
        name = str(role).strip().lower()
        if name not in dict(_ROLES):
            raise ToolError(f"expected: each key is source, mesh or preview, not {str(role)[:40]!r}")
        wanted[name] = _check_sha(value, f"expected[{name!r}]")
    return wanted


def _expected_one(expected: Any) -> str:
    if expected is None or expected == "" or expected == {}:
        return ""
    if not isinstance(expected, str):
        raise ToolError('for one file, expected is that file\'s sha256 as one string: expected="<sha256>"')
    return _check_sha(expected, "expected")


async def _hash_remote(model_id: str, filename: str, *, max_bytes: int | None = None) -> tuple[str, int, str, str]:
    """Stream one file of the model through sha256, keeping nothing: (state, size, sha256, note)."""
    limit = core.MAX_FILE_BYTES if max_bytes is None else min(core.MAX_FILE_BYTES, max_bytes)
    too_big = f"larger than the {_size(limit)} limit, so it was not read"
    digest, size = hashlib.sha256(), 0
    try:
        headers = {**await services._manyfold_headers(), "Accept": "*/*"}
        async with core.client().stream(
            "GET", _origin() + _raw_path(model_id, filename), headers=headers,
            timeout=httpx.Timeout(120, connect=10), follow_redirects=False,
        ) as response:
            status = response.status_code
            if status == 404:
                return "absent", 0, "", "not in the model"
            if status in _REDIRECTS:
                return "unreadable", 0, "", "reading it answered a redirect, which is not followed"
            if status != 200:
                return "unreadable", 0, "", f"reading it answered HTTP {status}"
            declared = response.headers.get("content-length", "")
            if declared.isdigit() and int(declared) > limit:
                return "unreadable", 0, "", too_big
            async for chunk in response.aiter_bytes(chunk_size=64 << 10):
                size += len(chunk)
                if size > limit:
                    return "unreadable", 0, "", too_big
                digest.update(chunk)
    except httpx.TimeoutException:
        return "unreadable", 0, "", "reading it got no answer in time"
    except (httpx.RemoteProtocolError, httpx.ReadError) as exc:
        return "unreadable", 0, "", f"the answer was cut off ({type(exc).__name__})"
    except httpx.HTTPError as exc:
        return "unreadable", 0, "", f"reading it failed ({type(exc).__name__})"
    except ToolError:
        return "unreadable", 0, "", "read authorization was unavailable"
    return "read", size, digest.hexdigest(), ""


async def _existing_model(model_id: str) -> dict[str, Any]:
    status, model = await _read(f"/models/{model_id}", what="the model")
    if status == 404:
        raise ToolError(f"no model with id {model_id!r} (or this API app cannot see it); find one with models_search")
    if status != 200 or not isinstance(model, dict):
        raise ToolError(f"Manyfold answered the model with HTTP {status}")
    return model


def _resource_path(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 4096:
        return ""
    try:
        return urlsplit(value).path
    except ValueError:
        return ""


def _bound_file_id(model_id: str, ref: Any) -> str:
    path = _resource_path(ref.get("@id")) if isinstance(ref, dict) else ""
    fid = path.removeprefix(f"/models/{model_id}/model_files/")
    return fid if fid != path and _ID.fullmatch(fid) else ""


def _model_parts(model_id: str, model: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Manyfold emits all non-special file summaries in one required array."""
    entries = model.get("hasPart")
    if _resource_path(model.get("@id")) != f"/models/{model_id}" or not isinstance(entries, list):
        raise ToolError("Manyfold's model identity or complete file list (hasPart) is unavailable")
    parts = {}
    for entry in entries:
        fid = _bound_file_id(model_id, entry)
        if not fid or fid in parts or not isinstance(entry.get("name"), str) or not isinstance(entry.get("encodingFormat"), str):
            raise ToolError("Manyfold's file list (hasPart) is malformed or ambiguous")
        parts[fid] = entry
    return parts


async def _exact_file(model_id: str, fid: str) -> tuple[str, dict[str, Any], str]:
    """Pin a detail to its model/file ID, never following returned links."""
    try:
        status, detail = await _read(f"/models/{model_id}/model_files/{fid}", what="file details")
        if status != 200:
            return "", {}, f"details unavailable (HTTP {status})"
        if _bound_file_id(model_id, detail) == fid:
            url = _resource_path(detail.get("contentUrl"))
            if url.startswith(f"/models/{model_id}/raw/") and (name := _filename_from(url, model_id)):
                return name, detail, ""
    except ToolError:
        return "", {}, "details could not be read"
    return "", {}, "no exact model-bound filename in file details"


async def _exact_files(model_id: str, ids: list[str]) -> list[tuple[str, str, dict[str, Any], str]]:
    gate = asyncio.Semaphore(_PARALLEL)

    async def one(fid: str) -> tuple[str, str, dict[str, Any], str]:
        async with gate:
            return fid, *await _exact_file(model_id, fid)

    return await asyncio.gather(*(one(fid) for fid in ids))


_SPECIAL_FILENAMES = {"datapackage.json"}  # v0.154.1 ModelFile::SPECIAL_FILES, omitted from hasPart


async def _verification_names(
    model_id: str, parts: dict[str, dict[str, Any]],
) -> tuple[dict[str, str], str]:
    """Read each model-bound detail at most once, retaining known names on incomplete reads."""
    if len(parts) > _EXACT_DETAILS:
        return {}, f"too many files for a complete exact-name check (limit {_EXACT_DETAILS})"
    names, problems = {}, []
    for fid, name, detail, problem in await _exact_files(model_id, list(parts)):
        if problem:
            problems.append(problem)
        elif detail.get("encodingFormat") != parts[fid]["encodingFormat"]:
            problems.append("file type differs between the listing and details")
        else:
            names[fid] = name
    note = f"the exact file listing is incomplete ({len(problems)} file(s); {problems[0]})" if problems else ""
    return names, note


def _raw_aliases(name: str) -> tuple[str, ...]:
    # Rails' raw glob can split off the final format. Manyfold's get_file then looks up
    # filename, filename + format, or id + format (just the dot and format here).
    stem, dot, ext = name.rpartition(".")
    return (stem, dot + ext) if stem and ext and "/" not in ext else ()


def _raw_name_counts(names: dict[str, str]) -> Counter[str]:
    counts = Counter(name.casefold() for name in names.values())
    counts.update(_SPECIAL_FILENAMES)  # not listed, but the raw route may match them
    return counts


async def _hash_check(model_id: str, check: _Check, counts: Counter[str]) -> None:
    filename = check.filename.casefold()
    if counts[filename] != 1 or any(counts[alias] for alias in _raw_aliases(filename)):
        check.state, check.note = "unconfirmed", "the file has an ambiguous raw filename route"
        return
    check.state, check.size, check.sha, check.note = await _hash_remote(model_id, check.filename)
    if check.state == "absent":
        check.state, check.note = "unreadable", "a registered file whose bytes returned HTTP 404"


async def _revision_checks(model_id: str, model: dict[str, Any], rev: str, wanted: dict[str, str]) -> list[_Check]:
    """The revision's three files: found by name in the model, then each read by its exact name."""
    checks = [_Check(role, expected=wanted.get(role, "")) for role, _ in _ROLES]
    try:
        parts = _model_parts(model_id, model)
    except ToolError as exc:
        for check in checks:
            check.state, check.note = "unconfirmed", str(exc)
        return checks
    candidates = []
    for fid, entry in parts.items():
        hints = list(_REVISION_HINT.finditer(entry["name"]))
        if hints and f"r{hints[-1][1][1:].upper()}-{hints[-1][2].lower()}" == rev:
            candidates.append(fid)
    one_by_one = f'Check its files one at a time: models_verify(model_id="{model_id}", file=<exact file name>).'
    if len(candidates) > _VERIFY_DETAILS:
        for check in checks:
            check.state = "unconfirmed"
            check.note = f"too many files ({len(candidates)}) look like this revision. {one_by_one}"
        return checks
    names, uncertainty = await _verification_names(model_id, parts)
    designs: dict[str, dict[str, tuple[str, str]]] = {}
    for fid, filename in names.items():
        match = REVISION.fullmatch(filename)
        if match and match["rev"] == rev:
            roles = designs.setdefault(match["stem"], {})
            role = _PARTS[match["part"]]
            if role in roles:
                raise ToolError(f"revision {rev} in model {model_id} has ambiguous duplicate file names. {one_by_one}")
            roles[role] = filename, fid
    if len(designs) > 1:
        listed = "; ".join(
            f"{stem}: " + ", ".join(name for name, _ in parts.values()) for stem, parts in sorted(designs.items())
        )
        raise ToolError(
            f"revision {rev} names files of more than one design in model {model_id} ({listed[:600]}), "
            f"so nothing was checked. {one_by_one}"
        )
    found = next(iter(designs.values()), {})
    counts = _raw_name_counts(names)
    for check in checks:
        row = found.get(check.label)
        if row:
            check.filename, check.file_id = row
        if uncertainty:
            check.state, check.note = "unconfirmed", uncertainty
        elif row:
            await _hash_check(model_id, check, counts)
        else:
            check.state = "absent"
            check.note = f"no file of revision {rev} for it in the model's file list"
    return checks


async def _file_check(model_id: str, model: dict[str, Any], file: str, wanted: str) -> _Check:
    by_id = _PUBLIC_ID.fullmatch(file) is not None
    check = _Check("file", filename=file, expected=wanted)
    try:
        parts = _model_parts(model_id, model)
    except ToolError as exc:
        check.state, check.note = "unconfirmed", str(exc)
        return check
    names, problem = await _verification_names(model_id, parts)
    if by_id and file in names:
        check.filename, check.file_id = names[file], file
    elif not by_id:
        matches = [fid for fid, name in names.items() if name == file]
        if len(matches) == 1:
            check.file_id = matches[0]
        elif matches:
            problem = "more than one attachment has that exact file name"
    if problem:
        check.state, check.note = "unconfirmed", problem
    elif check.file_id:
        await _hash_check(model_id, check, _raw_name_counts(names))
    elif by_id:
        raise ToolError(f"no file with id {file!r} in model {model_id}'s file list; models_get(model_id) lists its files")
    elif file.casefold() in _SPECIAL_FILENAMES:
        check.state, check.note = "unconfirmed", "the model's file list does not include special files"
    else:
        check.state, check.note = "absent", "not in the model"
    return check


def _check_line(check: _Check) -> str:
    name = f" {check.filename}" if check.filename else ""
    where = f"  [file {check.file_id}]" if check.file_id else ""
    if check.state == "match":
        return f"- {check.label}{name}: match, {_size(check.size)}, sha256 {check.sha}{where}"
    if check.state == "MISMATCH":
        return (
            f"- {check.label}{name}: MISMATCH: Manyfold has {_size(check.size)}, sha256 {check.sha}; "
            f"expected sha256 {check.expected}{where}"
        )
    if check.state == "read":
        return (
            f"- {check.label}{name}: readable, {_size(check.size)}, sha256 {check.sha}; "
            f"no expected sha256 given, so not compared{where}"
        )
    wanted = f"; expected sha256 {check.expected}" if check.expected else ""
    return f"- {check.label}{name}: {check.state}: {check.note}{wanted}{where}"


def _verdict(what: str, checks: list[_Check], compare_with: str) -> str:
    """VERIFIED only when every file was read and matched a given sha256; never otherwise."""
    if checks and all(check.state == "match" for check in checks):
        lines = [f"VERIFIED: {what}: every file was read back and matches its expected sha256."]
    else:
        counts = [
            f"{sum(check.state == state for check in checks)} {shown}"
            for state, shown in _SHOWN.items() if any(check.state == state for check in checks)
        ]
        lines = [f"NOT VERIFIED: {what}: {', '.join(counts)}."]
    lines += [_check_line(check) for check in checks]
    states = {check.state for check in checks}
    if "MISMATCH" in states:
        lines.append(
            "Manyfold holds different bytes than expected. This check did not write anything."
        )
    if "absent" in states:
        lines.append(
            "Manyfold adds uploaded files in background jobs, so an absent file may still be pending: check again "
            "in a few minutes with the same call (it only reads)."
        )
    if states & {"unreadable", "unconfirmed"}:
        lines.append(
            "A file that could not be read is neither confirmed nor ruled out: check again later with the same "
            "call before saving anything again."
        )
    if "read" in states:
        lines.append(f"To compare, call again with {compare_with}: the sha256 values models_save printed.")
    return "\n".join(lines)


async def models_verify(model_id: str, revision: str = "", file: str = "", expected: dict[str, str] | str | None = None) -> str:
    """Check whether a 3D model (Manyfold) holds exactly the files you expect; it only reads, so it is safe to repeat. Give the model_id and exactly one of: revision (a Sculta revision tag from models_save or models_get, checks its source, 3MF and PNG) or file (one file id or exact file name, e.g. of an older model or an attached preview). expected holds the sha256 values to compare: for a revision {"source": ..., "mesh": ..., "preview": ...} (any of them), for a file one string. Each file is read from Manyfold and reported as match, MISMATCH, readable (nothing to compare with), absent (may still be pending after a save), unreadable or unconfirmed; VERIFIED only when all match. Use it after a save reported pending or UNKNOWN, before saving again."""
    model_id = _check_id(model_id)
    revision, file = str(revision or "").strip(), str(file or "")
    if bool(revision) == bool(file):
        raise ToolError("give exactly one of revision or file: a Sculta revision tag, or one file id or file name")
    if revision:
        revision = _check_revision(revision)
        wanted = _expected_by_role(expected)
    else:
        if not _PUBLIC_ID.fullmatch(file):
            _check_filename(file)
        one = _expected_one(expected)
    model = await _existing_model(model_id)
    shown = f"of model {str(model.get('name') or '(no name)')!r} [id {model_id}]"
    if revision:
        checks = await _revision_checks(model_id, model, revision, wanted)
        what, compare_with = f"revision {revision} {shown}", (
            'expected={"source": "<sha256>", "mesh": "<sha256>", "preview": "<sha256>"}'
        )
    else:
        checks = [await _file_check(model_id, model, file, one)]
        what, compare_with = f"file {checks[0].filename} {shown}", 'expected="<sha256>"'
    for check in checks:
        if check.state == "read" and check.expected:
            check.state = "match" if check.sha == check.expected else "MISMATCH"
    return _verdict(what, checks, compare_with)


# --- inspecting and updating an existing model's cover -------------------------------

_PREVIEW_CANDIDATES = 12  # maximum PNG bodies read when looking for an existing match


def _preview_bytes(file: str) -> tuple[str, bytes]:
    """A plain workspace name of a regular PNG file (no link), and its bytes, read once and bounded."""
    name = str(file or "")
    try:
        plain = core.safe_name(name)
    except ToolError:
        plain = ""
    if not name or plain != name:
        raise ToolError(f"file must be the plain name of a PNG in the workspace, without folders, not {name[:120]!r}")
    if not name.lower().endswith(".png"):
        raise ToolError(f"file must be a .png image from the workspace, not {name!r}")
    try:
        with os.scandir(core.WORK) as entries:
            if not any(entry.name == name for entry in entries):
                raise FileNotFoundError
        handle = os.open(core.WORK / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise ToolError(f"no file named {name!r} in the workspace")
    except OSError:
        raise ToolError(f"{name!r} is not a regular file in the workspace (a link or something else)")
    try:
        if not stat.S_ISREG(os.fstat(handle).st_mode):
            raise ToolError(f"{name!r} is not a regular file in the workspace (a link or something else)")
        data = bytearray()
        while len(data) <= MAX_PREVIEW_BYTES:
            chunk = os.read(handle, min(1 << 20, MAX_PREVIEW_BYTES + 1 - len(data)))
            if not chunk:
                break
            data += chunk
    finally:
        os.close(handle)
    if len(data) > MAX_PREVIEW_BYTES:
        raise ToolError(f"{name!r} is larger than the {_size(MAX_PREVIEW_BYTES)} limit for a preview")
    if not data.startswith(_PNG_START):
        raise ToolError(f"{name!r} is not a PNG file")
    return name, bytes(data)


def _png_facts(data: bytes) -> tuple[int, int]:
    """Width and height of a complete, decodable PNG within the pixel limits."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.format != "PNG":
                raise ValueError(image.format)
            width, height = image.size
            if width < 1 or height < 1 or max(width, height) > MAX_PREVIEW_SIDE or width * height > MAX_PREVIEW_PIXELS:
                return width, height
            image.verify()
        with Image.open(io.BytesIO(data)) as image:
            image.load()  # decodes every pixel: a cut-off or corrupt image fails here
    except Exception as exc:
        raise ToolError(f"not a valid PNG image ({type(exc).__name__})")
    return width, height


async def models_preview(model_id: str, file: str | None = None) -> str:
    """Omit file to inspect the selected Manyfold cover (read-only). To see it, open the returned models_get download or view the Manyfold model page. With the exact workspace PNG name, keep identical bytes, replace a selected standalone PNG in place, or select a PNG without overwriting the original mesh, JPEG, or Sculta revision. An attached image is not necessarily selected. Inconclusive targets are refused. Writes require MANYFOLD_SAVE_ENABLED=true; blank file is invalid. Do not use while another writer is editing the model."""
    if file is None:
        return await _inspect_preview(_check_id(model_id))
    if not _save_enabled():
        _note(failure_kind="disabled")
        raise ToolError(
            "attaching files to Manyfold is switched off on this server: it needs MANYFOLD_SAVE_ENABLED=true and an "
            f"API app allowed read, write and upload; see {SETUP}. Nothing was attached."
        )
    return await _attach_preview(model_id, file)


async def _preview_model(model_id: str) -> tuple[str, str, dict[str, dict[str, Any]]]:
    model = await _existing_model(model_id)
    parts = _model_parts(model_id, model)
    # The pinned serializer omits preview_file for nil, independently of hasPart.
    cover = _bound_file_id(model_id, model["preview_file"]) if "preview_file" in model else ""
    if "preview_file" in model and cover not in parts:
        raise ToolError("the selected cover reference is unconfirmed in this model's file list")
    shown = f"model {str(model.get('name') or '(no name)')[:160]!r} [id {model_id}]"
    return shown, cover, parts


def _revision_artifact(name: str) -> bool:
    return re.fullmatch(REVISION.pattern, name.rsplit("/", 1)[-1], re.IGNORECASE) is not None


def _is_png(name: str, mime: str) -> bool:
    return name.lower().endswith(".png") and mime == "image/png"


# Manyfold v0.154.1 register_media_types.rb and FileHandlers::Three:
# these preview-frame model formats use a canonical application/* MIME type.
_NATIVE_MESH_MIME = {
    "3ds": "application/x-3ds",
    "threeds": "application/x-3ds",
    "ldr": "application/x-ldraw",
    "mpd": "application/x-ldraw",
}


def _is_switchable_non_png(name: str, media: str) -> bool:
    stem, _, ext = name.lower().rsplit("/", 1)[-1].rpartition(".")
    if ext in _NATIVE_MESH_MIME:
        return bool(stem) and media == _NATIVE_MESH_MIME[ext]
    return media.startswith("model/") or (media == "image/jpeg" and name.lower().endswith((".jpg", ".jpeg")))


async def _cover_name(model_id: str, fid: str, media: str) -> str:
    name, detail, problem = await _exact_file(model_id, fid)
    if problem or detail.get("encodingFormat") != media:
        raise ToolError("the selected cover's exact file name or type is unconfirmed")
    return name


async def _inspect_preview(model_id: str) -> str:
    shown, cover, parts = await _preview_model(model_id)
    if not cover:
        images = sum(entry["encodingFormat"].startswith("image/") for entry in parts.values())
        return (
            f"No selected cover on {shown}. There are {images} attached image file(s); attachment does not select a cover. "
            f'List attachments with models_get(model_id="{model_id}").'
        )
    media = parts[cover]["encodingFormat"]
    name = await _cover_name(model_id, cover, media)
    line = f"Selected cover on {shown}: {name!r} [file {cover}, {media[:80] or 'unknown format'}]."
    if not _is_png(name, media):
        return f"{line} Not a standalone PNG; view the selected cover (including any native render) on the Manyfold model page."
    protected = " This is a Sculta revision artifact, not replaceable here." if _revision_artifact(name) else ""
    try:
        await _check_cover_route(model_id, parts, cover, name)
    except ToolError as exc:
        return f"{line}{protected} Cannot confirm the image download ({exc}); view the cover on the Manyfold model page."
    state, size, digest, note = await _hash_remote(model_id, name, max_bytes=MAX_PREVIEW_BYTES)
    if state != "read":
        if state == "absent":
            note = "raw download returned HTTP 404"
        return f"{line} The file is registered but its image bytes are unavailable ({note}).{protected}"
    return (
        f'{line} {_size(size)}, sha256 {digest}.{protected} To inspect the image, call '
        f'models_get(model_id="{model_id}", file="{cover}") and open the returned workspace download.'
    )


async def _preview_files(model_id: str, parts: dict[str, dict[str, Any]]) -> dict[str, tuple[str, str]]:
    """Complete, model-bound names for collision checks and attachment readback."""
    if len(parts) > _EXACT_DETAILS:
        raise ToolError("too many files for a complete preview check")
    files = {}
    for fid, name, detail, problem in await _exact_files(model_id, list(parts)):
        if problem or parts[fid]["encodingFormat"] != detail.get("encodingFormat"):
            raise ToolError("the preview's file listing is incomplete")
        key = name.casefold()
        if key in files:
            raise ToolError("the preview's file listing has ambiguous names")
        files[key] = fid, name
    return files


def _check_raw_name(name: str, files: dict[str, tuple[str, str]]) -> None:
    # Manyfold's raw glob can separate .png as a format, then search by filename,
    # filename + format or id + format. Do not address a route with a second match.
    key = name.casefold()
    if key == ".png" or key[:-4] in files or ".png" in files:
        raise ToolError("the cover has an ambiguous raw filename route")


async def _check_cover_route(model_id: str, parts: dict[str, dict[str, Any]], fid: str, name: str) -> None:
    files = await _preview_files(model_id, parts)
    if files.get(name.casefold()) != (fid, name):
        raise ToolError("the selected cover's file changed; re-inspect the model")
    _check_raw_name(name, files)


@heavy_call
async def _attach_preview(model_id: str, file: str) -> str:
    try:
        model_id = _check_id(model_id)
        part, facts = await _incoming_preview(file)
        shown, cover, parts = await _preview_model(model_id)
        tracked = ""
        replace = False
        cover_name, media = "", ""
        if cover:
            media = parts[cover]["encodingFormat"]
            cover_name = await _cover_name(model_id, cover, media)
            if _is_png(cover_name, media):
                await _check_cover_route(model_id, parts, cover, cover_name)
                state, _, digest, _ = await _hash_remote(model_id, cover_name, max_bytes=MAX_PREVIEW_BYTES)
                if state == "read" and digest == part.sha:
                    return (
                        f"Already attached: {shown} has {cover_name} with these exact bytes ({facts}) as the selected cover "
                        f"[file {cover}]. Nothing was written."
                    )
                replace = not _revision_artifact(cover_name)
                if not replace and state != "read":
                    raise ToolError("the selected revision PNG is registered but its bytes are unavailable; inspect it in Manyfold")
            elif not _is_switchable_non_png(cover_name, media):
                raise ToolError("the selected cover is not a supported model, JPEG, or PNG; inspect it in Manyfold")
        if replace:
            part.filename = cover_name
        else:
            files = await _preview_files(model_id, parts)
            tracked, part.filename = await _select_preview_target(model_id, part, parts, files, cover)
        try:
            token, _ = await services.manyfold_token(SAVE_SCOPE)
        except ToolError:
            raise ToolError(f"could not authorize a preview write; see {SETUP}") from None
        upload = ""
        if not replace and not tracked:
            try:
                upload = await _upload(token, part)
            except (_Refused, ValueError):
                raise ToolError(f"could not complete the temporary preview upload; see {SETUP}") from None
        # This is not compare-and-swap; it only catches changes visible before dispatch.
        _, current, current_parts = await _preview_model(model_id)
        if cover != current or (not replace and parts != current_parts):
            raise ToolError("the preview target changed during preflight; re-inspect the model")
        if cover:
            if current_parts[cover]["encodingFormat"] != media or (
                not replace and cover_name != await _cover_name(model_id, cover, media)
            ):
                raise ToolError("the selected cover's file changed during preflight; re-inspect the model")
        if replace:
            await _check_cover_route(model_id, current_parts, cover, part.filename)
        elif files != await _preview_files(model_id, current_parts):
            raise ToolError("the preview target changed during preflight; re-inspect the model")
        if tracked:
            state, _, digest, _ = await _hash_remote(model_id, part.filename, max_bytes=MAX_PREVIEW_BYTES)
            if state != "read" or digest != part.sha:
                raise ToolError("the reused PNG candidate's bytes changed or could not be confirmed during preflight")
            _, current, latest_parts = await _preview_model(model_id)
            if current != cover or latest_parts != current_parts:
                raise ToolError("the preview target changed during preflight; re-inspect the model")
    except ToolError as exc:
        raise ToolError(f"{str(exc).rstrip('.')}. Nothing was attached.") from None

    path = f"/models/{model_id}"
    context = ""
    if replace:
        # Native v0.154.1 raw PUT replaces bytes and cannot create a new file. OAuth write
        # authorization is sufficient; never send or expose the serializer's signed URL.
        headers = _write_headers(token, Accept=API, **{"Content-Type": "image/png"})
        status, context = await _preview_write("PUT", _raw_path(model_id, part.filename), headers, part.data, 200)
        if status in (401, 403):
            raise ToolError(f"Manyfold refused to replace the cover (HTTP {status}); see {SETUP}.")
        await _require_preview_bytes(model_id, part, shown, context)
        await _require_cover(model_id, part, shown, cover, context)
        return f"Replaced {part.filename} on {shown}: selected cover read back and matches, {facts}  [file {cover}]{context}"

    headers = _write_headers(token, Accept=API, **{"Content-Type": API})
    if upload:
        payload = json.dumps({"files": [{"id": upload, "name": part.filename}]}).encode()
        status, context = await _preview_write("POST", path + "/model_files", headers, payload, 201)
        if status in (401, 403):  # OAuth rejection before import; 406 can follow import.
            raise ToolError(f"NOT ATTACHED: Manyfold refused the write (HTTP {status}). Nothing was added; see {SETUP}.")
        await _require_preview_bytes(model_id, part, shown, context, pending=status == 202)
        # Location is optional and cannot establish identity. Read the bound record instead.
        try:
            _, current, current_parts = await _preview_model(model_id)
            names = await _preview_files(model_id, current_parts)
            _check_raw_name(part.filename, names)
            tracked, exact = names.get(part.filename.casefold(), ("", ""))
            if exact != part.filename or not _is_png(exact, current_parts[tracked]["encodingFormat"]):
                raise ToolError("the exact attached PNG could not be confirmed")
            _, latest, latest_parts = await _preview_model(model_id)
            if latest_parts != current_parts:
                raise ToolError("the file listing changed during attachment readback")
        except ToolError:
            raise _preview_unknown(model_id, part, shown, "matching bytes read; attachment identity is unconfirmed" + context) from None
        if current not in (cover, tracked) or latest not in (cover, tracked):
            raise _preview_unknown(model_id, part, shown, "matching bytes read, but the selected cover changed during attachment" + context)
        current = latest
    if current != tracked:
        payload = json.dumps({"preview_file": {"@id": f"{_origin()}{path}/model_files/{tracked}"}}).encode()
        _, selection = await _preview_write("PATCH", path, headers, payload, 200)
        context += selection
        await _require_preview_bytes(model_id, part, shown, context)
        await _require_cover(model_id, part, shown, tracked, context)
    action = "Attached" if upload else "Selected"
    return f"{action} {part.filename} to {shown}: read back and matches, {facts}  [file {tracked}]; selected cover{context}"


async def _select_preview_target(
    model_id: str, part: _Part, parts: dict[str, dict[str, Any]], files: dict[str, tuple[str, str]], cover: str,
) -> tuple[str, str]:
    generated = part.filename
    _check_raw_name(generated, files)
    occupied, name = files.get(generated.casefold(), ("", ""))
    if occupied and (name != generated or not _is_png(name, parts[occupied]["encodingFormat"])):
        raise ToolError("the generated cover name collides with an unrelated file")
    candidates = [(fid, name) for fid, name in files.values() if fid != cover and parts[fid]["encodingFormat"] == "image/png"]
    if len(candidates) > _PREVIEW_CANDIDATES:
        raise ToolError("too many PNG files to find an unambiguous cover target")
    match = "", ""
    expected = part.sha
    for fid, name in candidates:
        if not _is_png(name, parts[fid]["encodingFormat"]):
            raise ToolError("a PNG candidate's exact name or type is unconfirmed")
        _check_raw_name(name, files)
        state, _, digest, _ = await _hash_remote(model_id, name, max_bytes=MAX_PREVIEW_BYTES)
        if state != "read":
            raise ToolError(f"{name!r} is registered but its bytes are unavailable; inspect it in Manyfold")
        if digest == expected:
            if match[0]:
                raise ToolError("the cover target is ambiguous: multiple matching PNG files")
            match = fid, name
        elif fid == occupied:
            raise ToolError(f"{name!r} has different bytes and is not the selected cover")
    if match[0]:
        return match
    if any(
        fid != cover and parts[fid]["encodingFormat"].startswith("image/") and not _revision_artifact(filename)
        for fid, filename in files.values()
    ):
        raise ToolError("existing images make the cover target ambiguous; inspect or select the cover in Manyfold first")
    if len(parts) >= _EXACT_DETAILS:
        raise ToolError("too many files to verify a newly attached cover")
    state, _, _, note = await _hash_remote(model_id, generated, max_bytes=MAX_PREVIEW_BYTES)
    if state != "absent":
        raise ToolError(f"the prospective cover name {generated!r} could not be confirmed free ({note or 'bytes exist'})")
    return "", generated


async def _preview_write(
    method: str, path: str, headers: dict[str, str], body: bytes, success: int,
) -> tuple[int, str]:
    try:
        status, _, _ = await _request(method, path, headers, content=body, limit=65536)
    except _NoAnswer as exc:
        return 0, f" (Manyfold gave no write response: {exc})"
    return status, "" if status == success else f" (write answered HTTP {status})"


async def _require_preview_bytes(model_id: str, part: _Part, shown: str, context: str, *, pending: bool = False) -> None:
    state, size, found, note = await _hash_remote(model_id, part.filename, max_bytes=MAX_PREVIEW_BYTES)
    if state == "read" and found == part.sha:
        return
    if state == "read":
        note = f"MISMATCH: read back {_size(size)}, sha256 {found}"
    elif state == "absent":
        note = "the bytes were not available at readback (HTTP 404)"
    raise _preview_unknown(model_id, part, shown, note + context, pending=pending and state == "absent")


async def _require_cover(model_id: str, part: _Part, shown: str, fid: str, context: str) -> None:
    try:
        _, selected, parts = await _preview_model(model_id)
        if selected == fid and parts[fid]["encodingFormat"] == "image/png":
            await _check_cover_route(model_id, parts, fid, part.filename)
            return
    except ToolError:
        pass
    raise _preview_unknown(model_id, part, shown, "matching bytes read, but the selected cover is unconfirmed" + context)


def _preview_unknown(model_id: str, part: _Part, shown: str, reason: str, *, pending: bool = False) -> ToolError:
    check = f'models_verify(model_id="{model_id}", file={json.dumps(part.filename, ensure_ascii=False)}, expected="{part.sha}")'
    return ToolError(
        f"{'PENDING' if pending else 'UNKNOWN'}: preview write attempted for {part.filename!r} in {shown}; {reason}. "
        f'Check bytes with {check} and selection with models_preview(model_id="{model_id}") (both read-only). '
        "Do not retry the write based on this response."
    )


async def _incoming_preview(file: str) -> tuple[_Part, str]:
    name, data = _preview_bytes(file)
    width, height = await asyncio.to_thread(_png_facts, data)
    if width < 1 or height < 1 or max(width, height) > MAX_PREVIEW_SIDE or width * height > MAX_PREVIEW_PIXELS:
        raise ToolError(
            f"{name!r} is {width}x{height} px, too large for a preview: at most {MAX_PREVIEW_SIDE} px a side and "
            f"{MAX_PREVIEW_PIXELS} px in all"
        )
    part = _Part("preview", f"preview-{hashlib.sha256(data).hexdigest()[:16]}.png", data)
    facts = f"{_size(len(data))}, {width}x{height} px, sha256 {part.sha}"
    return part, facts


MODEL_TOOLS = [models_search, models_get, models_save]
