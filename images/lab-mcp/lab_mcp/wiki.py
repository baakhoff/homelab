"""Narrow Outline operations that return document metadata, not bodies."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BeforeValidator

from . import core, services
from .core import ToolError

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_DOC_PATH = re.compile(r"/doc/[A-Za-z0-9_~-]+")
_MAX_OFFSET = 5000
_BAD_REPLY = "Outline returned an invalid or incomplete response."
_CONFIRM = "archive with descendants"
_CONFIRM_ERROR = f'confirm must be false for a dry run or exactly "{_CONFIRM}"'
_ARCHIVE_WARNING = "Outline archives the whole subtree, including hidden or concurrently added descendants."
_RESTORE = "To undo, open the document in Outline’s Archived view and choose Restore."
_ARCHIVED_AT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z")
_ARCHIVES_IN_FLIGHT: set[str] = set()


def _is_uuid(value: Any) -> bool:
    return isinstance(value, str) and _UUID.fullmatch(value) is not None


def _require_id(id: str) -> None:
    if not _is_uuid(id):
        raise ToolError("id must be one canonical lowercase document UUID; use the id from notes_search")


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields: dict[str, Any] = {}
    for name, value in pairs:
        if name in fields:
            raise ValueError("duplicate Outline response field")
        fields[name] = value
    return fields


async def _outline(path: str, body: dict[str, Any]) -> dict[str, Any]:
    service = services.get("notes")
    try:
        async with asyncio.timeout(15):
            reply = await core.send("POST", service.url + path, json_body=body, timeout=15, save_binary=False,
                                    headers={**service.headers(), "Accept": "application/json"})
    except (ToolError, TimeoutError):
        raise ToolError("Outline did not complete the request; check availability.") from None
    if reply.status != 200:
        raise ToolError(f"Outline returned HTTP {reply.status}; no complete response.")
    raw = reply.text or ""
    if len(raw.encode()) > core.MAX_TEXT_BYTES or "\ufffd" in raw:
        raise ToolError(_BAD_REPLY)
    try:
        answer = json.loads(raw, object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise ToolError(_BAD_REPLY) from None
    if not isinstance(answer, dict) or "data" not in answer:
        raise ToolError(_BAD_REPLY)
    return answer


def _total(reply: dict[str, Any], limit: int, offset: int, count: int) -> int | None:
    meta = reply.get("pagination")
    if not isinstance(meta, dict):
        return None
    got_limit, got_offset, total = (meta.get(name) for name in ("limit", "offset", "total"))
    if (type(got_limit) is not int or got_limit != limit or type(got_offset) is not int or got_offset != offset
            or type(total) is not int or not 0 <= total < 2**53):
        return None
    if (count and total < offset + count) or (count < limit and total > offset + count):
        return None
    return total


def _link(value: Any) -> str:
    if isinstance(value, str) and len(value) <= 190 and _DOC_PATH.fullmatch(value):
        url = services.env("NOTES_PUBLIC_URL").rstrip("/") + value
        if len(url) <= 190:
            return url
    return "(link unavailable)"


def _short_title(title: str) -> str:
    # Work on a prefix so a pathological title cannot turn into a huge escape string.
    prefix = title[:128]
    quoted = json.dumps(prefix)
    if len(title) <= 128 and len(quoted) <= 128:
        return quoted
    while len(quoted) > 116:
        prefix = prefix[:-max(1, (len(quoted) - 116) // 6)]
        quoted = json.dumps(prefix)
    return quoted + " [truncated]"


async def notes_backlinks(id: str, limit: int = 10, offset: int = 0) -> str:
    """List visible wiki documents linking to one document UUID; page with the suggested offset."""
    _require_id(id)
    if type(limit) is not int or not 1 <= limit <= 25:
        raise ToolError("limit must be an integer from 1 to 25")
    if type(offset) is not int or not 0 <= offset <= _MAX_OFFSET:
        raise ToolError(f"offset must be an integer from 0 to {_MAX_OFFSET}")
    reply = await _outline("/documents.list", {"backlinkDocumentId": id, "limit": limit, "offset": offset})
    documents = reply["data"]
    if not isinstance(documents, list) or len(documents) > limit:
        raise ToolError(_BAD_REPLY)

    seen: set[str] = set()
    lines = []
    for doc in documents:
        if not isinstance(doc, dict) or not _is_uuid(doc.get("id")) or not isinstance(doc.get("title"), str):
            raise ToolError(_BAD_REPLY)
        doc_id = doc["id"]
        if doc_id in seen:
            raise ToolError(_BAD_REPLY)
        seen.add(doc_id)
        lines.append(f"{_short_title(doc['title'])}  [id {doc_id}]  {_link(doc.get('url'))}")

    count = len(lines)
    next_offset = offset + count
    total = _total(reply, limit, offset, count)
    if total is None:
        lines.insert(0, f"{count} backlink(s) returned at offset {offset}; pagination unverified.")
    elif total == 0:
        return "No visible backlinks."
    else:
        lines.insert(0, f"{count} backlink(s) returned at offset {offset} (Outline total: {total}).")
        if next_offset >= total:
            lines.append("End of results.")
            return "\n".join(lines)
    # Outline may send nextPath even on the last page. Never follow it or use its offset.
    if count:
        if next_offset <= _MAX_OFFSET:
            lines.append(f"{'Check for more' if total is None else 'Next page'}: offset={next_offset}.")
        else:
            lines.append(f"Cannot page beyond the {_MAX_OFFSET} offset cap.")
    return "\n".join(lines)


def _validate_confirm(value: Any) -> Any:
    # A bare Literal[False, ...] can treat JSON numeric zero as false in the SDK.
    if value is False or (type(value) is str and value == _CONFIRM):
        return value
    raise ValueError(_CONFIRM_ERROR)


ArchiveConfirmation = Annotated[Literal[False, "archive with descendants"], BeforeValidator(_validate_confirm)]


def _archive_metadata(reply: dict[str, Any], id: str) -> tuple[str, datetime | None]:
    doc = reply.get("data")
    if (not isinstance(doc, dict) or doc.get("id") != id or not isinstance(doc.get("title"), str)
            or doc.get("deletedAt") is not None or "archivedAt" not in doc):
        raise ToolError("Outline did not return the requested document and its archive state")
    title = doc["title"]
    if len(title) > 1200 or len(quoted := json.dumps(title)) > 1200:
        raise ToolError("Outline document title is too long to show exactly")
    value = doc["archivedAt"]
    if value is None:
        return quoted, None
    if isinstance(value, str) and _ARCHIVED_AT.fullmatch(value):
        try:
            return quoted, datetime.fromisoformat(value)
        except ValueError:
            pass
    raise ToolError("Outline returned an invalid archive timestamp")


async def _require_no_visible_children(id: str) -> None:
    message = "could not verify that Outline reports no visible children; nothing was written"
    try:
        reply = await _outline("/documents.list", {
            "parentDocumentId": id, "limit": 1, "offset": 0,
            "statusFilter": ["published", "draft", "archived"],
        })
    except ToolError:
        raise ToolError(message) from None
    rows = reply["data"]
    if (isinstance(rows, list) and len(rows) == 1
            and isinstance(rows[0], dict) and _is_uuid(rows[0].get("id"))):
        raise ToolError("Outline reports a visible child; archive refused and nothing was written")
    if rows != [] or _total(reply, 1, 0, 0) != 0:
        raise ToolError(message)


async def notes_archive(id: str, confirm: ArchiveConfirmation = False) -> str:
    """Preview one UUID, or archive it with confirm="archive with descendants".

    Visible children block the write; hidden or concurrently added descendants can still
    be archived by Outline. To undo, use Restore in Outline’s Archived view.
    """
    _require_id(id)
    try:
        _validate_confirm(confirm)
    except ValueError:
        raise ToolError(_CONFIRM_ERROR) from None
    if confirm is False:
        return await _archive(id, confirmed=False)
    # No await between checking and reserving the ID in this server process.
    if id in _ARCHIVES_IN_FLIGHT:
        raise ToolError(f"Archive already in progress for [id {id}]; no second request was sent.")
    _ARCHIVES_IN_FLIGHT.add(id)
    try:
        return await _archive(id, confirmed=True)
    finally:
        _ARCHIVES_IN_FLIGHT.remove(id)


async def _archive(id: str, *, confirmed: bool) -> str:
    body = {"id": id}
    try:
        title, before = _archive_metadata(await _outline("/documents.info", body), id)
    except ToolError as exc:
        raise ToolError(f"Could not verify the archive target; nothing was written. {exc}") from None

    if before is not None:
        return f"Already archived: {title} [id {id}]. Nothing was written. {_RESTORE}"
    if not confirmed:
        return (f"Dry run: would target {title} [id {id}]. Nothing was written. {_ARCHIVE_WARNING} "
                f'To attempt the archive, use confirm="{_CONFIRM}" with this id. {_RESTORE}')

    await _require_no_visible_children(id)
    try:
        _, acknowledged = _archive_metadata(await _outline("/documents.archive", body), id)
    except ToolError:
        acknowledged = None

    uncertain = f"Archive outcome unconfirmed for [id {id}]; do not retry blindly."
    try:
        current_title, archived = _archive_metadata(await _outline("/documents.info", body), id)
    except ToolError:
        raise ToolError(f"{uncertain} Outline readback could not verify the target; check Outline directly.") from None
    if archived is None:
        raise ToolError(f"{uncertain} The target was not archived at readback; check Outline directly.")
    if acknowledged is None:
        raise ToolError(f"{uncertain} The target is archived at readback, but this request was not acknowledged. {_RESTORE}")
    if acknowledged != archived:
        raise ToolError(f"{uncertain} Readback showed a different archive time. {_RESTORE}")
    return f"Verified archived: {current_title} [id {id}]. {_ARCHIVE_WARNING} {_RESTORE}"
