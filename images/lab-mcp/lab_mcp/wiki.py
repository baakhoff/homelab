"""Narrow Outline operations that return document metadata, not bodies."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from . import core, services
from .core import ToolError

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_DOC_PATH = re.compile(r"/doc/[A-Za-z0-9_-]+")
_MAX_OFFSET = 5000
_BAD_REPLY = "Outline returned an invalid or incomplete response."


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
