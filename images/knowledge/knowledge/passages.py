"""From a source document to the passages that are indexed and returned.

Sync indexes what prepare() returns, and the API regenerates the same list
from the live document before it returns or reranks a stored passage, so
everything here is a deterministic function of the six adapter fields.
"""
from __future__ import annotations

import datetime
import re
import unicodedata
from bisect import bisect_left, bisect_right
from dataclasses import dataclass

KEYS = frozenset({"source", "id", "title", "text", "url", "updated_at"})
MAX_TEXT_BYTES = 1024 * 1024
MAX_TITLE_CHARS = 256
MAX_URL_CHARS = 1024
MAX_UPDATED_AT_CHARS = 40
MAX_PASSAGE_CHARS = 1600   # the header included: the API returns passages whole
MAX_HEADER_CHARS = 300
MAX_PASSAGES_PER_DOCUMENT = 2000
OVERLAP_CHARS = 200
SEPARATOR = " \u203a "

_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
_URL = re.compile(r"/[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*/?|/")
_HEADING = re.compile(r" {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*")
_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
# Cut points, best first: after a blank line, after a line, after a sentence
# (Latin, Cyrillic and CJK punctuation), after any whitespace.
_BOUNDARIES = tuple(re.compile(p) for p in (
    r"\n[ \t]*\n\s*",
    r"\n\s*",
    r"[.!?\u2026][\"')\]\u00bb\u201d]*\s+|[\u3002\uff01\uff1f][\"')\]\u00bb\u201d\u300d]*\s*",
    r"\s+",
))

_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
# Display timestamps, the one rule at every boundary: a date, optionally a time to the minute,
# the second or a fraction of up to 9 digits, and a zone (Z, +HH:MM or +HHMM, or the same with -).
_TIMESTAMP = re.compile(
    r"(\d{4})-(\d\d)-(\d\d)(?:[T ](\d\d):(\d\d)(?::(\d\d)(?:\.\d{1,9})?)?(?:Z|[+-](\d\d):?(\d\d))?)?", re.ASCII)
# Recognize an inline URI, not a label like "data: rows" or a URL path component.
_DATA_TOKEN = r"[A-Za-z0-9!#$%&*+.^_`|~-]+"
_DATA_CHARS = r"[^\s<>\"'()\[\]{}]"
_DATA_URI = re.compile(
    rf"(?<![\w/-])data:(?:{_DATA_TOKEN}/{_DATA_TOKEN})?(?:;{_DATA_TOKEN}={_DATA_TOKEN})*(?:;base64)?,"
    rf"(?:{_DATA_CHARS}+|\({_DATA_CHARS}*\))*", re.I,
)
# A web link keeps its scheme, host and path; credentials, query and fragment go.
_LINK = re.compile(r"((?:https?|ftp)://)(?:[^\s/?#@]*@)?([^\s?#<>()\[\]\"']*)(?:[?#][^\s<>()\[\]\"']*)?", re.I)

# Common credential formats, matched precisely so that ordinary writing about
# passwords and keys stays searchable. A heuristic, not a guarantee.
# (The GitHub fine-grained token prefix is written with "[_]" so that
# repository scans of this file do not read the pattern as a token.)
_SECRET = re.compile("|".join((
    r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----",
    r"AGE-SECRET-KEY-1[0-9A-Z]{58}",
    r"(?<![A-Z0-9])(?:AKIA|ASIA)[A-Z0-9]{16}(?![A-Z0-9])",
    r"\bgh[pousr]_[A-Za-z0-9]{36,}",
    r"\bgithub[_]pat_[A-Za-z0-9_]{60,}",
    r"\bxox[abprs]-[A-Za-z0-9-]{10,}",
    r"(?<![A-Za-z0-9])sk-(?=[A-Za-z0-9_-]*\d)[A-Za-z0-9_-]{20,}",
    r"\bAIza[0-9A-Za-z_-]{35}",
    r"\b[rs]k_live_[0-9A-Za-z]{20,}",
    r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b",
    r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
    r"(?<![^\W_])(?:[A-Za-z0-9]*[_-])?(?i:password|passwd|pwd|api[_-]?key|secret[_-]?key|client[_-]?secret"
    r"|access[_-]?token|auth[_-]?token|\u043f\u0430\u0440\u043e\u043b\u044c)[\"']?\s*[:=]\s*[\"']?"
    r"(?=[^\s\"']*\d)(?=[^\s\"']*[^\W\d_])[^\s\"']{12,}",
)))
_SECRET_TITLE = re.compile(
    r"\s*(?:passwords?|credentials|secrets|api keys|recovery codes|backup codes|2fa(?: backup)? codes"
    r"|\u043f\u0430\u0440\u043e\u043b\u0438|\u043f\u0430\u0440\u043e\u043b\u044c)\s*", re.I)


@dataclass(frozen=True)
class Prepared:
    """The passages of one document, or why it has none."""
    passages: list[str]
    reason: str | None  # None, "secret", "empty" or "too_many_passages"
    title: str = ""


class ContractError(ValueError):
    """A document does not match the adapter contract; no content in the message."""


def safe_url(url: str) -> bool:
    """A relative source path: one leading slash, no authority, traversal, query or escapes."""
    if not (len(url) <= MAX_URL_CHARS and _URL.fullmatch(url)):
        return False
    return not any(part in (".", "..") for part in url.split("/"))


def valid_timestamp(value: str) -> bool:
    """Empty, or an ISO 8601 date or timestamp naming a real moment (no 24:00, leap second or year 0).

    Adapters, the document contract and the store all apply this rule, so a dry run refuses
    exactly what a sync would. Values are checked, never rewritten.
    """
    if value == "":
        return True
    match = _TIMESTAMP.fullmatch(value) if len(value) <= MAX_UPDATED_AT_CHARS else None
    if match is None:
        return False
    year, month, day, hour, minute, second, zone_hours, zone_minutes = match.groups()
    try:
        datetime.date(int(year), int(month), int(day))
        if hour is not None:
            datetime.time(int(hour), int(minute), int(second or 0))
    except ValueError:
        return False
    return zone_hours is None or (int(zone_hours) < 24 and int(zone_minutes) < 60)


def check_document(doc: object, source: str) -> None:
    """Raise ContractError unless doc is exactly one adapter document of source."""
    if not isinstance(doc, dict) or doc.keys() != KEYS or not all(type(v) is str for v in doc.values()):
        raise ContractError("document shape")
    if doc["source"] != source or not _ID.fullmatch(doc["id"]):
        raise ContractError("document identity")
    if len(doc["title"]) > MAX_TITLE_CHARS or not (doc["url"] == "" or safe_url(doc["url"])):
        raise ContractError("document metadata")
    if not valid_timestamp(doc["updated_at"]):
        raise ContractError("document timestamp")
    try:
        size = len(doc["text"].encode("utf-8"))
        doc["title"].encode("utf-8")
    except UnicodeEncodeError:
        raise ContractError("document encoding") from None
    if size > MAX_TEXT_BYTES:
        raise ContractError("document size")


def clean(text: str) -> str:
    """Normalise text for indexing and strip what should never be indexed."""
    text = unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = _DATA_URI.sub("", _CONTROL.sub("", text))
    text = _LINK.sub(r"\1\2", _strip_images(text))
    return "\n".join(line.rstrip() for line in text.split("\n")).strip()


def _strip_images(text: str) -> str:
    """Replace each Markdown image ![alt](target) on one line by its alt text.

    The matches are those of the pattern !\\[([^\\]\\n]*)\\]\\([^)\\n]*\\), leftmost first and
    without overlap, as re.sub finds them: an image starts at "![", its alt ends at the first "]"
    after that and its target at the first ")" after the "](", both before the line ends. A
    backtracking regex rescans the rest of the line from every "![" that does not end in an
    image. Here the next newline, "]" and ")" are kept and searched for again only once passed,
    so every search starts where the last one of its kind stopped: linear work.
    """
    out, done, start = [], 0, 0
    newline = close = target = -1

    def after(char: str, position: int) -> int:
        found = text.find(char, position)
        return len(text) if found < 0 else found

    while (start := text.find("![", start)) >= 0:
        if newline < start:
            newline = after("\n", start)
        if close < start + 2:
            close = after("]", start + 2)
        if close < newline and text.startswith("(", close + 1):
            if target < close + 2:
                target = after(")", close + 2)
            if target < newline:
                out += (text[done:start], text[start + 2:close])
                done = start = target + 1
                continue
        start += 1
    out.append(text[done:])
    return "".join(out)


def _bounded_title(cleaned: str) -> str:
    return " ".join(cleaned.split())[:MAX_TITLE_CHARS].rstrip()


def clean_title(title: str) -> str:
    """Canonical title for storage and display, cleaned before bounding."""
    return _bounded_title(clean(title))


def prepare(doc: dict) -> Prepared:
    """The passages to index for one checked document (see check_document)."""
    title, text = clean(doc["title"]), clean(doc["text"])
    if _SECRET_TITLE.fullmatch(title) or _SECRET.search(title) or _SECRET.search(text):
        return Prepared([], "secret")
    title = _bounded_title(title)
    out = chunk(title, text)
    if not out:
        return Prepared([], "empty")
    if len(out) > MAX_PASSAGES_PER_DOCUMENT:
        return Prepared([], "too_many_passages")
    return Prepared(out, None, title)


def chunk(title: str, text: str) -> list[str]:
    """Split Markdown or plain text into passages of at most MAX_PASSAGE_CHARS.

    Each passage starts with its context (the title and the heading path),
    then a slice of one section's body; slices of a long section overlap.
    Empty sections give nothing, and a passage seen before is kept once.
    """
    title = " ".join(title.split())
    out: list[str] = []
    seen: set[str] = set()
    for path, body in _sections(text.replace("\r\n", "\n").replace("\r", "\n")):
        header = _header(title, path)
        prefix = header + "\n\n" if header else ""
        for piece in _split(body, MAX_PASSAGE_CHARS - len(prefix)):
            passage = prefix + piece
            if passage not in seen:
                seen.add(passage)
                out.append(passage)
    return out


def _sections(text: str) -> list[tuple[tuple[str, ...], str]]:
    """ATX headings outside code fences split the text; each body keeps its heading path."""
    out: list[tuple[tuple[str, ...], str]] = []
    path: list[tuple[int, str]] = []
    lines: list[str] = []
    fence = ""
    for line in text.split("\n"):
        if fence:
            if line.strip() and set(line.strip()) == {fence[0]} and len(line.strip()) >= len(fence):
                fence = ""
        elif match := _FENCE.match(line):
            fence = match.group(1)
        elif heading := _HEADING.fullmatch(line):
            out.append((tuple(t for _, t in path if t), "\n".join(lines)))
            lines = []
            level = len(heading.group(1))
            while path and path[-1][0] >= level:
                path.pop()
            path.append((level, " ".join((heading.group(2) or "").split())))
            continue
        lines.append(line)
    out.append((tuple(t for _, t in path if t), "\n".join(lines)))
    return out


def _header(title: str, path: tuple[str, ...]) -> str:
    if path and title and path[0].casefold() == title.casefold():
        path = path[1:]
    header = SEPARATOR.join(([title] if title else []) + list(path))
    if len(header) > MAX_HEADER_CHARS:
        header = header[:MAX_HEADER_CHARS - 1].rstrip() + "\u2026"
    return header


def _split(body: str, budget: int) -> list[str]:
    """Cut body at the best boundary in the second half of each window; nothing is dropped."""
    body = body.strip()
    if len(body) <= budget:
        return [body] if body else []
    marks = [[m.end() for m in pattern.finditer(body)] for pattern in _BOUNDARIES]
    out: list[str] = []
    start = 0
    while len(body) - start > budget:
        low, high = start + budget // 2, start + budget
        cut = next((p for p in (_last(m, low, high) for m in marks) if p), high)
        if piece := body[start:cut].strip():
            out.append(piece)
        start = next((p for p in (_first(m, cut - OVERLAP_CHARS, cut) for m in marks[2:]) if p), cut)
    if piece := body[start:].strip():
        out.append(piece)
    return out


def _last(marks: list[int], low: int, high: int) -> int | None:
    """The last mark in (low, high]."""
    i = bisect_right(marks, high) - 1
    return marks[i] if i >= 0 and marks[i] > low else None


def _first(marks: list[int], low: int, high: int) -> int | None:
    """The first mark in [low, high)."""
    i = bisect_left(marks, low)
    return marks[i] if i < len(marks) and marks[i] < high else None
