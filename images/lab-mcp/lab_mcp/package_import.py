"""Checks for importing an existing STL or 3MF into Manyfold as a package with
provenance instead of editable source (models_package_save with provenance).

Everything here is offline and reads only bytes it is given: the provenance a
caller states, the model file, the preview, and the provenance record a
package keeps. The original address is text only; nothing here, and nothing
in an import, ever requests it.

What is checked, and what is not:
- original_sha256 must equal the sha256 of the very bytes that are uploaded.
  That ties the record to the file; it does not show where the file came from.
- The address must be a plain http(s) address without user info, query,
  fragment or ';' parameters, since those can carry tokens. A plain path can
  still hold something private, and nothing here can tell whether an address
  is public: callers must give the already-public address of the published
  original, without credentials. It is never fetched.
- The author and the license are kept as given, one line each. They are not
  checked against anything, and the record says so (checked lists only
  original_sha256). Nothing here asserts who made the file, under which
  license it may be used, or that the preview shows it.
- An STL must be complete: a binary STL whose size matches its triangle count,
  or an ASCII STL that parses facet by facet to its endsolid line.
- A 3MF must be a complete zip that starts at its first byte and ends with its
  end record. Its central directory is walked record by record, within
  MAX_3MF_DIRECTORY bytes and MAX_3MF_PARTS entries, before the zip is opened.
  Every part must unpack to its listed size and CRC; there must be OPC
  content types and one 3D model relationship to a part that is present,
  declared with the 3D model content type (by Override, else by Default for
  its extension); and that part must be well-formed XML rooted in <model> of
  the 3MF core namespace, with one <resources> and then one <build> directly
  inside (3MF Core 4.1). XML with a DTD is refused, so no entity is ever
  expanded. Geometry and the rest of the OPC and 3MF rules are not checked.
- The file's bytes are never changed, so neither are its units: an STL has
  none, a 3MF declares its own (millimeter unless it says otherwise). An
  import's manifest therefore gives its units as "as-file", never mm.
- A preview must be at least 64 px a side and neither one flat colour nor fully
  transparent. Whether it shows this model is not checked.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import struct
import unicodedata
import zipfile
import zlib
from typing import Any

import pyexpat
from PIL import Image

from .core import ToolError

FORMAT = "lab-mcp.package-import/1"  # the manifest format of an import
UNITS = "as-file"  # an import's manifest units: the file's own, never converted or relabeled (a design says mm)
RECORD_FORMAT = "lab-mcp.provenance/1"
EXTENSIONS = ("stl", "3mf")
MAX_RECORD_BYTES = 16 << 10
MAX_URL = 2000
MAX_TEXT = 200
MIN_PREVIEW_SIDE = 64
MAX_3MF_PARTS = 1024
MAX_3MF_DIRECTORY = 1 << 20  # the zip's central directory, walked before the zip is opened
MAX_3MF_UNPACKED = 512 << 20  # all parts of one 3MF together, unpacked
MAX_OPC_XML = 1 << 20  # [Content_Types].xml and _rels/.rels
MAX_XML_HEAD = 64 << 10  # the 3D model's root element must start within this

FIELDS = ("original_url", "author", "license", "original_sha256")
_RECORD_KEYS = {"format", *FIELDS, "original_bytes", "export", "checked"}
_CHECKED = ["original_sha256"]
_SHA256 = re.compile(r"[0-9a-f]{64}")

# --- the provenance a caller gives -----------------------------------------------------

_SAFE_PATH = r"(?:[A-Za-z0-9\-._~!$&'()*+,=:@/]|%[0-9A-Fa-f]{2})*"
_URL = re.compile(rf"(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*)://(?P<host>[^/:]*)(?::(?P<port>[0-9]{{1,5}}))?(?P<path>/{_SAFE_PATH})?")
_HOST_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_HIDDEN = {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"}


def check_url(value: Any) -> str:
    """A plain http(s) address, kept exactly as given; never echoed when refused, never fetched."""
    refused = ToolError(
        "provenance original_url must be the plain http(s) address of the published original: a host name, an "
        "optional port and a path, without user name or password, query (?), fragment (#) or ';' parameters, at "
        f"most {MAX_URL} characters. It is only recorded, never fetched; nothing was saved"
    )
    if not isinstance(value, str) or not 0 < len(value) <= MAX_URL:
        raise refused
    match = _URL.fullmatch(value)
    if not match or match["scheme"].lower() not in ("http", "https"):
        raise refused
    host, port = match["host"], match["port"]
    labels = host.split(".")
    if (
        len(host) > 253 or len(labels) < 2 or not all(_HOST_LABEL.fullmatch(label) for label in labels)
        or labels[-1].isdigit() or (port is not None and not 0 < int(port) <= 65535)
    ):
        raise refused
    return value


def check_text(value: Any, what: str) -> str:
    """One line of visible text (author or license), stripped, as given."""
    text = value.strip() if isinstance(value, str) else ""
    if not text or len(text) > MAX_TEXT or any(unicodedata.category(ch) in _HIDDEN for ch in text):
        raise ToolError(
            f"provenance {what} must be one line of 1 to {MAX_TEXT} characters, without control or hidden "
            "characters; it is recorded as given, not checked; nothing was saved"
        )
    return text


def _check_sha(value: Any) -> str:
    text = value.strip().lower() if isinstance(value, str) else ""
    if not _SHA256.fullmatch(text):
        raise ToolError(
            "provenance original_sha256 must be a sha256: the 64 hex digits of the original file; nothing was saved"
        )
    return text


def check_provenance(value: Any) -> dict[str, str]:
    """The four provenance fields, each checked; unknown field names are counted, never echoed."""
    if not isinstance(value, dict):
        raise ToolError(
            "provenance must be a JSON object with original_url, author, license and original_sha256; "
            "nothing was saved"
        )
    missing = [key for key in FIELDS if key not in value]
    other = sum(key not in FIELDS for key in value)
    if missing or other:
        said = [f"missing: {', '.join(missing)}"] if missing else []
        said += [f"{other} other field{'s' if other > 1 else ''}"] if other else []
        raise ToolError(
            f"provenance must have exactly the fields {', '.join(FIELDS)} ({'; '.join(said)}); nothing was saved"
        )
    return {
        "original_url": check_url(value["original_url"]),
        "author": check_text(value["author"], "author"),
        "license": check_text(value["license"], "license"),
        "original_sha256": _check_sha(value["original_sha256"]),
    }


# --- the model file ----------------------------------------------------------------------

_NUM = rb"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
_STL_HEAD = re.compile(rb"[ \t\r\n]*solid(?=[ \t\r\n])[^\r\n]*", re.I)
_STL_FACET = re.compile(
    rb"[ \t\r\n]+facet[ \t\r\n]+normal(?:[ \t\r\n]+" + _NUM + rb"){3}[ \t\r\n]+outer[ \t\r\n]+loop"
    rb"(?:[ \t\r\n]+vertex(?:[ \t\r\n]+" + _NUM + rb"){3}){3}[ \t\r\n]+endloop[ \t\r\n]+endfacet(?=[ \t\r\n])",
    re.I,
)
_STL_END = re.compile(rb"[ \t\r\n]+endsolid(?:[ \t][^\r\n]*)?[ \t\r\n]*", re.I)
_NOT_TEXT = re.compile(rb"[^\t\n\r\x20-\x7e]")


def _check_stl(data: bytes) -> str:
    if len(data) >= 84:
        count = int.from_bytes(data[80:84], "little")
        if 84 + 50 * count == len(data):
            if count < 1:
                raise ToolError("not a complete STL: a binary STL without triangles")
            return f"binary STL, {count} triangle{'s' if count > 1 else ''}"
    incomplete = (
        "not a complete STL: neither a binary STL whose size matches its triangle count nor an ASCII STL "
        "of whole facets from 'solid' to 'endsolid'"
    )
    if not data or _NOT_TEXT.search(data):
        raise ToolError(incomplete)
    head = _STL_HEAD.match(data)
    if not head:
        raise ToolError(incomplete)
    at, facets = head.end(), 0
    while facet := _STL_FACET.match(data, at):
        at, facets = facet.end(), facets + 1
    end = _STL_END.match(data, at)
    if not end or end.end() != len(data):
        raise ToolError(incomplete)
    if not facets:
        raise ToolError("not a complete STL: an ASCII STL without facets")
    return f"ASCII STL, {facets} facet{'s' if facets > 1 else ''}"


_OPC_TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
_CONTENT_TYPES = f"{_OPC_TYPES} Types"
_DEFAULT = f"{_OPC_TYPES} Default"
_OVERRIDE = f"{_OPC_TYPES} Override"
_RELATIONSHIPS = "http://schemas.openxmlformats.org/package/2006/relationships Relationships"
_RELATIONSHIP = "http://schemas.openxmlformats.org/package/2006/relationships Relationship"
_MODEL_RELATION = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"
_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
_MODEL_ROOT = f"{_CORE} model"
_MODEL_CHILDREN = (f"{_CORE} resources", f"{_CORE} build")  # required, in this order (3MF Core 4.1)
MODEL_CONTENT_TYPE = "application/vnd.ms-package.3dmanufacturing-3dmodel+xml"  # 3MF Core appendix C.1
_PART_NAME = re.compile(r"(?:[A-Za-z0-9\-._~]+/)*[A-Za-z0-9\-._~]+")


class _Stop(Exception):
    """Raised from an XML handler: the parse ends here."""


class _Xml:
    """A streaming, namespace-aware expat parse that refuses any DTD and notes the root, relationships and,
    when asked, the root's direct children with one of the `children` names (at most `keep` of them)."""

    def __init__(self, head_limit: int | None = None, children: tuple[str, ...] = (), keep: int | None = None) -> None:
        self.parser = pyexpat.ParserCreate(namespace_separator=" ")
        self.parser.SetParamEntityParsing(pyexpat.XML_PARAM_ENTITY_PARSING_NEVER)
        self.parser.StartDoctypeDeclHandler = self._doctype
        self.parser.EntityDeclHandler = self._doctype
        self.parser.StartElementHandler = self._element
        self.root = ""
        self.relations: list[tuple[str, str]] = []  # (type, target) of each Relationship element
        self.wanted = children
        self.keep = keep
        self.children: list[tuple[str, dict[str, str]]] = []  # (name, attributes), in document order
        self.depth = 0
        self.head_limit = head_limit
        self.seen = 0
        self.problem = ""

    def _doctype(self, *args: Any) -> None:
        raise _Stop("has a DTD (<!DOCTYPE>), which is not accepted")

    def _element(self, name: str, attrs: dict[str, str]) -> None:
        if not self.root:
            self.root = name
            if self.wanted:
                self.depth = 1  # every element is counted from here on, to tell the root's direct children
                self.parser.StartElementHandler = self._child
                self.parser.EndElementHandler = self._end
            elif name != _RELATIONSHIPS:
                self.parser.StartElementHandler = None  # the rest is only checked to be well-formed, at C speed
        elif name == _RELATIONSHIP:
            self.relations.append((attrs.get("Type", ""), attrs.get("Target", "")))

    def _child(self, name: str, attrs: dict[str, str]) -> None:
        if self.depth == 1 and name in self.wanted and (self.keep is None or len(self.children) < self.keep):
            self.children.append((name, attrs))
        self.depth += 1

    def _end(self, name: str) -> None:
        self.depth -= 1

    def feed(self, chunk: bytes, final: bool = False) -> None:
        if self.problem:
            return
        try:
            if self.head_limit is not None and not self.root:
                room = self.head_limit - self.seen
                self.parser.Parse(chunk[:room], False)
                self.seen += min(len(chunk), room)
                if not self.root and self.seen >= self.head_limit:
                    raise _Stop(f"does not start its root element within its first {self.head_limit} bytes")
                rest = chunk[room:]
                if rest:
                    self.parser.Parse(rest, False)
            else:
                self.parser.Parse(chunk, False)
            if final:
                self.parser.Parse(b"", True)
        except _Stop as stop:
            self.problem = str(stop)
        except pyexpat.ExpatError as exc:
            self.problem = f"is not well-formed XML ({pyexpat.ErrorString(exc.code)})"


# What zipfile raises for a damaged or unsupported archive (struct.error for short headers).
_ZIP_ERRORS = (
    zipfile.BadZipFile, zlib.error, struct.error, EOFError, ValueError, NotImplementedError, RuntimeError, OSError,
)


def _end_record(data: bytes) -> int:
    """Where the zip's end-of-central-directory record is, when it ends, with its comment, exactly at the last byte."""
    at = data.rfind(b"PK\x05\x06", max(0, len(data) - 22 - 0xFFFF))
    if at < 0 or at + 22 > len(data):
        return -1
    return at if at + 22 + struct.unpack_from("<H", data, at + 20)[0] == len(data) else -1


_ZIP_END = struct.Struct("<4sHHHHIIH")  # disk, directory's disk, entries here, entries, size, offset, comment length
_ZIP64_LOCATOR = struct.Struct("<4sIQI")  # disk of the zip64 end record, its offset, number of disks
_ZIP64_END = struct.Struct("<4sQHHIIQQQQ")  # then any extensible data, up to the locator


def _directory_problem(data: bytes, end: int) -> str:
    """Why the central directory is not exactly where the end records put it, or exceeds its limits; "" when fine.

    It is walked record by record over the archive's own bytes before zipfile builds anything from it, so the
    count and size the end records declare are not trusted, and at most MAX_3MF_PARTS records are looked at.
    The zip64 end records are found where zipfile looks for them."""
    damaged = "its zip directory is damaged"
    _, disk, start_disk, here, total, size, offset, _ = _ZIP_END.unpack_from(data, end)
    locator = end - _ZIP64_LOCATOR.size
    if locator >= 0 and data.startswith(b"PK\x06\x07", locator):
        _, z_disk, z_at, disks = _ZIP64_LOCATOR.unpack_from(data, locator)
        if z_disk or disks > 1 or z_at + _ZIP64_END.size > locator or not data.startswith(b"PK\x06\x06", z_at):
            return damaged
        _, z_size, _, _, disk, start_disk, here, total, size, offset = _ZIP64_END.unpack_from(data, z_at)
        if z_at + 12 + z_size != locator:
            return damaged
        end = z_at
    if disk or start_disk or here != total or offset + size != end:
        return damaged
    if size > MAX_3MF_DIRECTORY:
        return f"its central directory is larger than {MAX_3MF_DIRECTORY} bytes"
    count = 0
    while offset < end:
        if count == MAX_3MF_PARTS:
            return f"it has more than {MAX_3MF_PARTS} parts"
        if offset + 46 > end or not data.startswith(b"PK\x01\x02", offset):
            return damaged
        name, extra, comment = struct.unpack_from("<HHH", data, offset + 28)
        offset, count = offset + 46 + name + extra + comment, count + 1
    return damaged if offset != end or count != total else ""


def _ascii_fold(text: str) -> str | None:
    """OPC compares part names, extensions and content types ignoring ASCII case only: None for anything not ASCII."""
    return text.lower() if isinstance(text, str) and text.isascii() else None


def _check_3mf(data: bytes) -> str:
    def refuse(why: str) -> ToolError:
        return ToolError(f"not a complete 3MF: {why}")

    if not data.startswith(b"PK\x03\x04"):
        raise refuse("not a zip archive starting at its first byte")
    end = _end_record(data)
    if end < 0:
        raise refuse("the archive does not end with its end record (it is cut off, or there are bytes after it)")
    if problem := _directory_problem(data, end):
        raise refuse(problem)
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except _ZIP_ERRORS:
        raise refuse("its zip directory is damaged")
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_3MF_PARTS:
            raise refuse(f"it has more than {MAX_3MF_PARTS} parts")
        if sum(info.file_size for info in infos) > MAX_3MF_UNPACKED:
            raise refuse(f"it unpacks to more than {MAX_3MF_UNPACKED} bytes")
        by_name: dict[str, zipfile.ZipInfo] = {}
        for info in infos:
            if info.flag_bits & 0x1:
                raise refuse("a part is encrypted")
            if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise refuse("a part uses a compression other than deflate or none")
            key = info.filename.casefold()
            if key in by_name:
                raise refuse("the archive holds a part twice (part names are compared ignoring case)")
            by_name[key] = info
        types = by_name.get("[content_types].xml")
        rels = by_name.get("_rels/.rels")
        if types is None:
            raise refuse("it has no content types part ([Content_Types].xml)")
        if rels is None:
            raise refuse("it has no package relationships part (_rels/.rels)")
        if max(types.file_size, rels.file_size) > MAX_OPC_XML:
            raise refuse(f"its content types or relationships part is larger than {MAX_OPC_XML} bytes")

        def read(info: zipfile.ZipInfo, xml: _Xml | None) -> None:
            """Every byte of a part, so its CRC and size are checked; XML is judged only after that."""
            got = 0
            try:
                with archive.open(info) as part:
                    while chunk := part.read(1 << 16):
                        got += len(chunk)
                        if got > info.file_size:
                            break
                        if xml:
                            xml.feed(chunk)
            except _ZIP_ERRORS:
                raise refuse(f"its part {info.filename!r} is damaged")
            if got != info.file_size:
                raise refuse(f"its part {info.filename!r} is damaged (it does not unpack to its listed size)")
            if xml:
                xml.feed(b"", final=True)

        parsed = {}
        for info in infos:
            key = info.filename.casefold()
            xml = (
                _Xml(children=(_DEFAULT, _OVERRIDE)) if key == "[content_types].xml"
                else _Xml() if key == "_rels/.rels" else None
            )
            read(info, xml)
            if xml:
                parsed[key] = xml
        for key, what, root in (
            ("[content_types].xml", "content types", _CONTENT_TYPES), ("_rels/.rels", "relationships", _RELATIONSHIPS),
        ):
            xml = parsed[key]
            if xml.problem:
                raise refuse(f"its {what} part {xml.problem}")
            if xml.root != root:
                raise refuse(f"its {what} part is not an OPC {what} list")
        targets = [target for kind, target in parsed["_rels/.rels"].relations if kind == _MODEL_RELATION]
        if len(targets) != 1:
            raise refuse("its relationships do not name exactly one 3D model part")
        target = targets[0][1:] if targets[0].startswith("/") else targets[0]
        if not _PART_NAME.fullmatch(target) or any(step in (".", "..") for step in target.split("/")):
            raise refuse("its 3D model relationship target is not a plain part name inside the archive")
        model = by_name.get(target.casefold())
        if model is None:
            raise refuse(f"the 3D model part its relationships name ({target}) is not in the archive")
        # Its content type: an Override for the part, or else the Default for its extension (OPC).
        part = _ascii_fold("/" + model.filename)
        segment = model.filename.rsplit("/", 1)[-1]
        extension = _ascii_fold(segment.rpartition(".")[2]) if "." in segment else None
        declared = parsed["[content_types].xml"].children
        overrides = [
            attrs.get("ContentType", "") for kind, attrs in declared
            if kind == _OVERRIDE and part and _ascii_fold(attrs.get("PartName", "")) == part
        ]
        defaults = [
            attrs.get("ContentType", "") for kind, attrs in declared
            if kind == _DEFAULT and extension and _ascii_fold(attrs.get("Extension", "")) == extension
        ]
        if len(overrides) > 1 or len(defaults) > 1:
            raise refuse("its content types declare the type of its 3D model part more than once")
        given = overrides or defaults
        if not given or _ascii_fold(given[0]) != MODEL_CONTENT_TYPE:
            raise refuse(f"its 3D model part is not declared with the 3D model content type ({MODEL_CONTENT_TYPE})")
        xml = _Xml(head_limit=MAX_XML_HEAD, children=_MODEL_CHILDREN, keep=len(_MODEL_CHILDREN) + 1)
        read(model, xml)
        if xml.problem:
            raise refuse(f"its 3D model part {xml.problem}")
        if xml.root != _MODEL_ROOT:
            raise refuse("its 3D model part is not a 3MF model (the root element is not <model> of the 3MF core namespace)")
        if [name for name, _ in xml.children] != list(_MODEL_CHILDREN):
            raise refuse(
                "its 3D model part does not have one <resources> and then one <build> directly inside <model> "
                "(3MF core namespace), as 3MF Core 4.1 requires"
            )
        return f"3MF, {len(infos)} parts, 3D model part {model.filename}"


def check_model(ext: str, data: bytes) -> str:
    """A short description of a complete STL or 3MF, or ToolError('not a complete ...: why')."""
    if ext == "stl":
        return _check_stl(data)
    if ext == "3mf":
        return _check_3mf(data)
    raise ToolError("an import takes exactly one .stl or .3mf file")


# --- the preview ---------------------------------------------------------------------------


def check_preview(data: bytes) -> None:
    """A real picture, not a placeholder: at least 64 px a side, neither one flat colour nor fully transparent.

    The PNG was already checked to be complete and within the size limits (models._incoming_preview).
    Whether it shows the imported model is not checked.
    """
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            width, height = image.size
            if min(width, height) < MIN_PREVIEW_SIDE:
                raise ToolError(f"it is {width}x{height} px; a preview must be at least {MIN_PREVIEW_SIDE} px a side")
            if image.mode in ("I", "I;16", "I;16B", "I;16L", "I;16N", "F"):
                low, high = image.getextrema()
                flat, clear = low == high, False
            else:
                bands = image.convert("RGBA").getextrema()
                flat = all(low == high for low, high in bands)
                clear = bands[3][1] == 0
    except ToolError:
        raise
    except Exception as exc:
        raise ToolError(f"its pixels could not be checked ({type(exc).__name__})")
    if clear:
        raise ToolError("it is fully transparent, not a picture of the model")
    if flat:
        raise ToolError("it is one flat colour, not a picture of the model")


# --- the record a package keeps -----------------------------------------------------------


def _canonical(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n").encode()


def record(given: dict[str, str], export: str, data: bytes) -> bytes:
    """The provenance record: what was given, tied by sha256 and size to the export's name and bytes."""
    if hashlib.sha256(data).hexdigest() != given["original_sha256"]:
        raise ToolError("provenance original_sha256 does not match the file; nothing was saved")
    found = {
        "format": RECORD_FORMAT, **{key: given[key] for key in FIELDS},
        "original_bytes": len(data), "export": export, "checked": list(_CHECKED),
    }
    body = _canonical(found)
    if len(body) > MAX_RECORD_BYTES:
        raise ToolError(f"the provenance record would be larger than {MAX_RECORD_BYTES} bytes; nothing was saved")
    return body


def parse_record(data: bytes, export: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """The record, or why it is not this package's record for `export` (its manifest entry)."""
    try:
        found = json.loads(data.decode("utf-8"))
        canonical = _canonical(found)
    except (UnicodeDecodeError, TypeError, ValueError, RecursionError):
        return None, "it is not JSON with finite numbers"
    if not isinstance(found, dict) or set(found) != _RECORD_KEYS:
        return None, "it does not have exactly the record's fields"
    if canonical != data:
        return None, "it is not in the record's canonical form"
    if found["format"] != RECORD_FORMAT:
        return None, f"its format is not {RECORD_FORMAT}"
    try:
        check_url(found["original_url"])
        texts_ok = all(check_text(found[key], key) == found[key] for key in ("author", "license"))
    except ToolError:
        return None, "its address, author or license is not in the accepted form"
    if not texts_ok:
        return None, "its author or license is not in the accepted form"
    if found["checked"] != _CHECKED:
        return None, "it claims checks other than original_sha256"
    if found["export"] != export.get("name") or found["original_sha256"] != export.get("sha256"):
        return None, "it names another file or sha256 than the package's export"
    if type(found["original_bytes"]) is not int or found["original_bytes"] != export.get("bytes"):
        return None, "its size differs from the package's export"
    return found, ""


def summary(found: dict[str, Any]) -> str:
    """One line on what the record says, what was checked and what was not."""
    return (
        f"Provenance, recorded as given (the address is never fetched): original_url {found['original_url']!r}, "
        f"author {found['author']!r}, license {found['license']!r}. Checked: the export {found['export']} has "
        f"original_sha256 {found['original_sha256']} ({found['original_bytes']} bytes). Not checked: the author, "
        "the license, the address or what it shows, and whether the preview shows this model."
    )
