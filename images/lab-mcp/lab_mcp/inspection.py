"""files_inspect: the size and SHA-256 of a workspace file, and a full read of
a ZIP archive's members. Nothing is extracted or written."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import stat
import threading
import unicodedata
import zipfile
import zlib
from typing import BinaryIO

from . import core
from .core import ToolError

CHUNK = 1 << 20
# Budgets for one call, well inside the pod's 1 GiB memory limit: the file is
# streamed in CHUNK pieces, so memory is bounded by the central directory and
# the member list, and work by the input and unpacked sizes.
MAX_INPUT_BYTES = 1 << 30
MAX_DIRECTORY_BYTES = 4 << 20
MAX_MEMBERS = 10_000
MAX_UNPACKED_BYTES = 1 << 30
MAX_NAME_CHARS = 1024
MAX_PAGE = 200
PAGE_CHARS = core.DEFAULT_CHARS
_HEX64 = re.compile(r"[0-9a-f]{64}")
_ZIP_SUFFIXES = (".zip", ".3mf")
_ZIP_MAGIC = (b"PK\x03\x04", b"PK\x05\x06")
_ENCRYPTED = 0x01 | 0x40  # traditional and strong encryption flag bits
_DRIVE = re.compile(r"[A-Za-z]:")
_BUSY = threading.Lock()


def _expected(sha256: str | None) -> str | None:
    """The expected SHA-256 in lower case, or None when none was given."""
    if sha256 is None:
        return None
    given = sha256.strip().lower() if isinstance(sha256, str) else ""
    if not _HEX64.fullmatch(given):
        raise ToolError("sha256 must be 64 hexadecimal characters, the whole SHA-256 and nothing else; "
                        "leave it out to only calculate the checksum")
    return given


def _quoted(name: str) -> str:
    shown = repr(name)
    return shown if len(shown) <= 160 else shown[:157] + "..."


def _exact_name(name: str) -> str:
    """The name, if it is exactly a name a workspace file can have. Other
    workspace tools clean names up; a name they would change is refused here
    rather than quietly checked as another file."""
    if not isinstance(name, str) or core.safe_name(name) != name:
        raise ToolError(f"use the exact name of a workspace file, as files_list shows it; {_quoted(name)} is not one")
    return name


def _open(name: str) -> int:
    """A read-only descriptor of the regular workspace file `name`, never
    following a symbolic link and never blocking on a pipe."""
    path = core.WORK / name
    try:
        found = os.lstat(path)
        listed = name in os.listdir(core.WORK)
    except FileNotFoundError:
        listed = False
    except OSError as exc:
        raise ToolError(f"could not look at {_quoted(name)} in the workspace ({exc.strerror})") from None
    if not listed:
        raise ToolError(f"no file named {_quoted(name)} in the workspace; files_list shows the exact names")
    if stat.S_ISLNK(found.st_mode):
        raise ToolError(f"{_quoted(name)} is a symbolic link; it is not followed or read")
    if not stat.S_ISREG(found.st_mode):
        raise ToolError(f"{_quoted(name)} is not a regular file; it was not read")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as exc:
        raise ToolError(f"could not open {_quoted(name)} ({exc.strerror}); it was not read") from None
    opened = os.fstat(fd)
    if not stat.S_ISREG(opened.st_mode) or (opened.st_dev, opened.st_ino) != (found.st_dev, found.st_ino):
        os.close(fd)
        raise ToolError(f"{_quoted(name)} was replaced while it was being opened; it was not read")
    return fd


def _hash(handle: BinaryIO) -> tuple[int, str, bytes]:
    """Size, SHA-256 and first four bytes, read in chunks."""
    digest = hashlib.sha256()
    size = 0
    head = b""
    while chunk := handle.read(CHUNK):
        digest.update(chunk)
        if len(head) < 4:
            head = (head + chunk)[:4]
        size += len(chunk)
    return size, digest.hexdigest(), head


class _Failed(Exception):
    """The archive is damaged, partial or unsafe."""


class _Unverified(Exception):
    """The archive could not be checked: encrypted, unsupported or over a limit."""


class _Bounded:
    """The archive file for the zipfile module, refusing any single read over
    MAX_DIRECTORY_BYTES. The only read that large would be the central
    directory, which the module loads whole before anything can be checked."""

    def __init__(self, handle: BinaryIO, size: int):
        self._handle = handle
        self._size = size

    def read(self, n: int | None = -1) -> bytes:
        left = max(0, self._size - self._handle.tell())
        n = left if n is None or n < 0 else min(n, left)
        if n > MAX_DIRECTORY_BYTES:
            raise _Unverified(f"the archive's central directory is larger than the limit of {MAX_DIRECTORY_BYTES} bytes")
        return self._handle.read(n)

    def seek(self, offset: int, whence: int = 0) -> int:
        return self._handle.seek(offset, whence)

    def tell(self) -> int:
        return self._handle.tell()

    def seekable(self) -> bool:
        return True


def _clean(text: str, limit: int = 200) -> str:
    """Text from the archive or the zipfile module, safe to show on one line."""
    shown = "".join("?" if unicodedata.category(char)[0] == "C" or char in "\u2028\u2029" else char for char in text)
    return shown if len(shown) <= limit else shown[: limit - 3] + "..."


def _member(index: int, info: zipfile.ZipInfo) -> str:
    return f"member {index} ({_clean(json.dumps(info.filename, ensure_ascii=False), 120)})"


def _name_problem(name: str) -> str | None:
    """Why a member name is unsafe to show or ambiguous as a path, if it is."""
    if not name:
        return "it is empty"
    if len(name) > MAX_NAME_CHARS:
        return f"it is longer than {MAX_NAME_CHARS} characters"
    if any(unicodedata.category(char)[0] == "C" or char in "\u2028\u2029" for char in name):
        return "it holds a control or invisible character"
    if "\\" in name:
        return "it holds a backslash"
    if name.startswith("/") or _DRIVE.match(name):
        return "it is an absolute path"
    parts = name.split("/")
    if parts[-1] == "":
        parts.pop()
    if any(part in ("", ".", "..") for part in parts):
        return "it has an empty, . or .. path part"
    return None


def _check(infos: list[zipfile.ZipInfo], size: int) -> None:
    """Refuse, before any member is read, what is unsafe or ambiguous, then
    what this check does not handle or would take too much work."""
    if len(infos) > MAX_MEMBERS:
        raise _Unverified(f"the archive has {len(infos)} members; the limit is {MAX_MEMBERS}")
    seen: dict[str, int] = {}
    for index, info in enumerate(infos, 1):
        for name in {info.orig_filename, info.filename}:
            problem = _name_problem(name)
            if problem:
                raise _Failed(f"member {index} has an unsafe name: {problem}")
        key = unicodedata.normalize("NFC", info.filename.rstrip("/")).casefold()
        if key in seen:
            raise _Failed(f"members {seen[key]} and {index} have the same name, apart from case, Unicode form "
                          f"or a trailing slash: {_member(index, info)}")
        seen[key] = index
    if sum(info.compress_size for info in infos) > size:
        raise _Failed("its members claim more compressed data than the archive holds (overlapping or false entries)")
    for index, info in enumerate(infos, 1):
        if info.flag_bits & _ENCRYPTED:
            raise _Unverified(f"{_member(index, info)} is encrypted")
        if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise _Unverified(f"{_member(index, info)} uses compression method {info.compress_type}; "
                              "only stored and deflate members are checked")
    unpacked = sum(info.file_size for info in infos)
    if unpacked > MAX_UNPACKED_BYTES:
        raise _Unverified(f"its members would unpack to {unpacked} bytes; the limit is {MAX_UNPACKED_BYTES}")


def _members(handle: BinaryIO, size: int) -> list[tuple[str, int, str]]:
    """Every member's name, size and SHA-256, each read in full so that
    the zipfile module compares it with its recorded CRC-32."""
    handle.seek(0)
    rows: list[tuple[str, int, str]] = []
    try:
        with zipfile.ZipFile(_Bounded(handle, size)) as archive:
            infos = archive.infolist()
            _check(infos, size)
            for index, info in enumerate(infos, 1):
                digest = hashlib.sha256()
                got = 0
                with archive.open(info) as member:
                    while chunk := member.read(CHUNK):
                        digest.update(chunk)
                        got += len(chunk)
                if got != info.file_size:
                    raise _Failed(f"{_member(index, info)} gave {got} bytes, not the recorded {info.file_size}")
                rows.append((info.filename, got, digest.hexdigest()))
    except (_Failed, _Unverified, OSError):
        raise
    except zipfile.BadZipFile as exc:
        raise _Failed(_clean(str(exc))) from None
    except EOFError:
        raise _Failed("the archive ends in the middle of a member (truncated or partial)") from None
    except zlib.error:
        raise _Failed("a member's compressed data is damaged") from None
    except Exception as exc:
        raise _Failed(f"it could not be read as a ZIP archive ({type(exc).__name__}: {_clean(str(exc))})") from None
    return rows


def _unchanged(name: str, handle: BinaryIO, before: os.stat_result, read: int) -> None:
    """Refuse a result for a file that was written to while it was read."""
    now = os.fstat(handle.fileno())
    if read != before.st_size or (now.st_size, now.st_mtime_ns) != (before.st_size, before.st_mtime_ns):
        raise ToolError(f"{name} changed while it was being checked (it may still be downloading or being "
                        "written), so nothing is reported; try again when it is complete")


def _inspect(name: str, expected: str | None, start: int, limit: int) -> str:
    with os.fdopen(_open(name), "rb") as handle:
        before = os.fstat(handle.fileno())
        if before.st_size > MAX_INPUT_BYTES:
            raise ToolError(f"{name} is {before.st_size} bytes, over the inspection limit of {MAX_INPUT_BYTES} bytes; "
                            "nothing was checked")
        size, calculated, head = _hash(handle)
        _unchanged(name, handle, before, size)
        if expected is not None and calculated != expected:
            raise ToolError(f"{name}: SHA-256 MISMATCH, the check failed. Calculated: {calculated}. Expected: {expected}. "
                            "The file is not the expected one (incomplete or different); its contents were not checked.")
        compared = "it matches the expected SHA-256" if expected else "no expected SHA-256 was given"
        rows = None
        if name.lower().endswith(_ZIP_SUFFIXES) or head in _ZIP_MAGIC:
            problem: _Failed | _Unverified | None = None
            try:
                rows = _members(handle, size)
            except (_Failed, _Unverified) as exc:
                problem = exc
            _unchanged(name, handle, before, size)
            if isinstance(problem, _Failed):
                raise ToolError(f"{name}: ZIP check FAILED: {problem}. SHA-256 (calculated from all {size} bytes): "
                                f"{calculated}; {compared}. Do not treat the file as complete or usable.")
            if isinstance(problem, _Unverified):
                raise ToolError(f"{name}: ZIP check UNVERIFIED: {problem}, so the archive's contents were not verified. "
                                f"SHA-256 (calculated from all {size} bytes): {calculated}; {compared}.")
    lines = [
        f"{name}: {size} bytes",
        f"SHA-256 (calculated): {calculated}",
        "Comparison: matches the expected SHA-256." if expected else "Comparison: none; no expected SHA-256 was given.",
    ]
    if rows is None:
        lines.append("ZIP check: not done; by its name and first bytes the file is not a ZIP archive, "
                     "so its contents were not verified.")
        return "\n".join(lines)
    if not rows:
        verdict = "ZIP check: passed; the archive's records are intact and it has 0 members, so there was nothing to read."
    else:
        count = "its only member was" if len(rows) == 1 else f"all {len(rows)} members were"
        verdict = f"ZIP check: passed; {count} read in full and matched the recorded size and CRC-32."
    lines.append(verdict + " Nothing was extracted. Member SHA-256 values are calculated, not compared with anything.")
    if name.lower().endswith(".3mf"):
        lines.append("This checks the ZIP container of the 3MF file, not whether the 3MF model inside is valid.")
    return "\n".join(lines + _page(rows, start, limit))


def _page(rows: list[tuple[str, int, str]], start: int, limit: int) -> list[str]:
    """Up to `limit` member lines from `start`, within PAGE_CHARS, and how to ask for more."""
    total = len(rows)
    if total == 0:
        return ["Members: none; the archive is empty."]
    if start >= total:
        return [f"Members: none listed; start={start} is past the last member ({total}). "
                "Call again with start=0 for the first page."]
    shown: list[str] = []
    used = 0
    for index in range(start, min(total, start + limit)):
        member, got, digest = rows[index]
        line = f"{index + 1}. {json.dumps(member, ensure_ascii=False)} {got} bytes {digest}"
        if shown and used + len(line) > PAGE_CHARS:
            break
        shown.append(line)
        used += len(line) + 1
    end = start + len(shown)
    page = [f"Members {start + 1}-{end} of {total} (name, size, SHA-256 of the unpacked member):", *shown]
    if end < total:
        page.append(f"[{total - end} more members; call again with start={end} to list them. "
                    f"The ZIP check above covers all {total}.]")
    return page


def _paging(start: int, limit: int) -> None:
    if isinstance(start, bool) or not isinstance(start, int) or start < 0:
        raise ToolError("start must be a whole number, 0 or more: the member to list from (0 is the first)")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_PAGE:
        raise ToolError(f"limit must be a whole number from 1 to {MAX_PAGE}: how many members to list")


def _one_at_a_time(name: str, expected: str | None, start: int, limit: int) -> str:
    """Run one inspection; refuse a second while the first is still reading,
    even when its caller has gone, instead of queueing reads without bound."""
    if not _BUSY.acquire(blocking=False):
        raise ToolError("files_inspect is busy checking another file; try again when it finishes")
    try:
        return _inspect(name, expected, start, limit)
    except OSError as exc:
        raise ToolError(f"could not read {name} ({exc.strerror or exc}), so nothing is reported; "
                        "try again, and if it keeps failing the storage may have a problem") from None
    finally:
        _BUSY.release()


async def files_inspect(name: str, sha256: str | None = None, start: int = 0, limit: int = 50) -> str:
    """Check a workspace file: its size and SHA-256, and for a ZIP or 3MF archive a full read of every member.

    name is the exact name from files_list. sha256 is the checksum the file should have (64 hexadecimal
    characters), when its source publishes one; leave it out to only calculate it. A different checksum
    is an error. start and limit pick which members of an archive to list (start=0 is the first, limit up
    to 200); every member is checked whichever page is listed.

    An archive passes only if every member reads in full and matches its recorded size and CRC-32.
    A damaged, partial or unsafe archive is an error marked FAILED; an encrypted one, one using another
    compression method, or one over a limit is marked UNVERIFIED. Nothing is extracted, written or run.
    Files up to 1 GiB, one check at a time.
    """
    expected = _expected(sha256)
    _paging(start, limit)
    name = _exact_name(name)
    return await asyncio.to_thread(_one_at_a_time, name, expected, start, limit)
