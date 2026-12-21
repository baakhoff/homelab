"""Packages in Manyfold, the 3D model library: one append-only revision that
keeps a design's editable source, its parameters and QA facts, a preview, the
exported files, and a manifest that pins all of them by sha256.

A package is written in two steps. Its content files go up first and are
read back one by one; only when every one matches what was sent is the
manifest written. The manifest names the model, the revision and each file
with its size and sha256, so its own sha256 pins the whole package. A
package without a matching manifest never counts, and models_package_verify
reports VERIFIED only after reading the manifest by its exact name, checking
it against the sha256 the save printed, and reading every file it lists.

Nothing here deletes, renames or replaces a file: each package gets new
names, <stem>.<revision>.<label>.<ext> with a revision like
p20261216T120000Z-1a2b3c4d. Every request goes through the Manyfold helpers
in models.py, to the fixed Manyfold address only. Saving is off unless the
server has MANYFOLD_PACKAGE_SAVE_ENABLED=true as well as
MANYFOLD_SAVE_ENABLED=true. See images/lab-mcp/packages.md.

Manyfold's import job replaces a file that has the same name, so before
anything is uploaded to an existing model its complete file list is read and
every file is tied, through its own details, to one exact name in this
model. A new name that matches one of them (ignoring case and Unicode form),
or that shares a raw download route with one, stops the save. A model whose
list or details are incomplete or disagree stops it too. A raw HEAD that
answers 404 is never taken as proof that a name is free, because a listed
file whose bytes are missing answers 404 as well.

An existing .stl or .3mf that has no editable source can be imported as a
package of its own format (lab-mcp.package-import/1): a provenance record
takes the place of the source, and the package holds exactly that one file
as its export. The record states the original address, author and license as
given and pins the file by sha256; only that sha256 is checked, the address is
never fetched. Callers must give the already-public address of the published
original, without credentials: a plain address is checked for form only, and
nothing asserts authorship, license or that the preview shows the model. The
file's bytes are kept as they are, so the manifest gives units "as-file" (an
STL has none, a 3MF declares its own), never mm. The checks are in
package_import.py. Everything else, from the name checks to the manifest
written last, is the same path as for a design.

Limit: no check made before writing can exclude another writer adding such
a name between the check and the attach. The 32 random bits in each revision
make that unlikely, not impossible, and verification reports what Manyfold
then holds. An answer that leaves the outcome of a write unclear is never
retried: it is settled by reading back, or reported as UNKNOWN or PENDING.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import stat
import time
import unicodedata
from collections import Counter
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit

import httpx

from . import core, models, package_import, services
from .core import ToolError
from .sculta import _note, heavy_call

FORMAT = "lab-mcp.package/1"
UNITS = "mm"
MAX_EXPORTS = 8
MAX_SOURCE_BYTES = 1 << 20
MAX_PARAMS_BYTES = 1 << 20  # the geometry protocol's params limit
MAX_QA_BYTES = 256 << 10  # the geometry protocol's report limit
MAX_PACKAGE_BYTES = 64 << 20  # all content files of one package together
MAX_MANIFEST_BYTES = 64 << 10

# Export types Manyfold v0.154.1 indexes (config/initializers/register_media_types.rb)
# and that stand alone. Its AddUploadedFileToModelJob silently drops any type it
# does not index, .json included, so params, QA and the manifest are JSON in .txt.
EXPORT_EXTENSIONS = ("3mf", "stl", "step", "stp", "obj", "glb", "ply")
_FIXED = {"source": "source.txt", "params": "params.txt", "qa": "qa.txt", "preview": "preview.png"}
_MANIFEST = "manifest.txt"
_RESERVED = {"source", "params", "qa", "preview", "manifest"}
_ROLES = ("source", "params", "qa", "preview", "export")
# An import (package_import.FORMAT): a provenance record instead of the source, and one .stl or .3mf.
_IMPORT_FIXED = {"provenance": "provenance.txt", "params": "params.txt", "qa": "qa.txt", "preview": "preview.png"}
_IMPORT_ROLES = ("provenance", "params", "qa", "preview", "export")
_IMPORT_RESERVED = _RESERVED | {"provenance"}
_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
PACKAGE_FILE = re.compile(
    rf"^(?P<stem>{_LABEL})\.(?P<rev>p\d{{8}}T\d{{6}}Z-[0-9a-f]{{8}})\.(?P<label>{_LABEL})\.(?P<ext>[a-z0-9]{{1,4}})$"
)
_TAG = re.compile(r"p(\d{8})t(\d{6})z-([0-9a-f]{8})", re.I)
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MANIFEST_KEYS = {"files", "format", "model", "name", "revision", "stem", "units"}
_FILE_KEYS = {"bytes", "name", "role", "sha256"}


def _enabled() -> bool:
    return models._save_enabled() and services.env("MANYFOLD_PACKAGE_SAVE_ENABLED").lower() == "true"


def _package_tag() -> str:
    """Unique per save: UTC time to the second, then 32 random bits; 'p' sets packages apart from Sculta revisions."""
    return f"p{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{secrets.token_hex(4)}"


def _check_package_revision(value: Any) -> str:
    text = str(value or "").strip()
    match = _TAG.fullmatch(text)
    if not match:
        raise ToolError(
            "revision must be a package revision like 'p20261216T120000Z-1a2b3c4d' (from models_package_save), "
            f"not {text[:80]!r}"
        )
    day, clock, suffix = match.groups()
    return f"p{day}T{clock}Z-{suffix.lower()}"


def _check_digest(value: Any) -> str:
    text = value.strip().lower() if isinstance(value, str) else ""
    if not _SHA256.fullmatch(text):
        raise ToolError("manifest_sha256 must be a sha256: 64 hex digits, as models_package_save printed it")
    return text


def _canonical(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n").encode()


def _verify_call(model_id: str, rev: str, digest: str) -> str:
    return f'models_package_verify(model_id="{model_id}", revision="{rev}", manifest_sha256="{digest}")'


# --- what comes in --------------------------------------------------------------------


def _check_name(name: Any) -> str:
    text = str(name or "").strip()
    if not text or len(text) > 200 or any(ord(ch) < 32 for ch in text):
        raise ToolError("name must be one line of 1 to 200 characters")
    return text


def _check_source(source: Any) -> bytes:
    if not isinstance(source, str) or not source.strip():
        raise ToolError("source must be the whole editable source as text (Sculta code, a recipe as JSON, ...)")
    try:
        data = source.encode("utf-8")
    except UnicodeEncodeError:
        raise ToolError("source is not valid text (it cannot be written as UTF-8)")
    if len(data) > MAX_SOURCE_BYTES:
        raise ToolError(f"source is larger than {models._size(MAX_SOURCE_BYTES)}")
    return data


def _metadata(value: Any, what: str, limit: int) -> bytes:
    value = {} if value is None else value
    if not isinstance(value, dict):
        raise ToolError(f'{what} must be a JSON object, e.g. {{"thickness_mm": 3}}; nothing was saved')
    try:
        data = _canonical(value)
    except (TypeError, ValueError, RecursionError):
        raise ToolError(f"{what} must hold only JSON values, with finite numbers; nothing was saved")
    if len(data) > limit:
        raise ToolError(f"{what} is larger than {models._size(limit)} as JSON; nothing was saved")
    return data


def _label(base: str) -> str:
    label = re.sub(r"[^a-z0-9]+", "-", base.lower()).strip("-")[:40].strip("-") or "export"
    return f"export-{label}" if label in _RESERVED else label


def _export_names(exports: Any) -> list[tuple[str, str, str]]:
    """(workspace name, label, extension) for each export, checked without reading anything."""
    listed = [exports] if isinstance(exports, str) else exports if isinstance(exports, list) else None
    if not listed or len(listed) > MAX_EXPORTS or not all(isinstance(name, str) for name in listed):
        raise ToolError(f"exports must list 1 to {MAX_EXPORTS} file names from the workspace; nothing was saved")
    if len(set(listed)) != len(listed):
        raise ToolError("exports names a file more than once; nothing was saved")
    named, seen = [], set()
    for name in listed:
        try:
            plain = core.safe_name(name)
        except ToolError:
            plain = ""
        if plain != name:
            raise ToolError(f"each export must be the plain name of a file in the workspace, not {name[:120]!r}; nothing was saved")
        base, dot, ext = name.rpartition(".")
        ext = ext.lower()
        if not dot or not base or ext not in EXPORT_EXTENSIONS:
            raise ToolError(
                f"exports must be {', '.join('.' + e for e in EXPORT_EXTENSIONS)} files, not {name!r}: Manyfold "
                "ignores other types, and a .gltf or .blend does not stand alone. Nothing was saved."
            )
        label = _label(base)
        if (label, ext) in seen:
            raise ToolError(f"two exports would get the same name ({label}.{ext}); rename one. Nothing was saved.")
        seen.add((label, ext))
        named.append((name, label, ext))
    return named


def _workspace_bytes(name: str, limit: int) -> bytes:
    """A regular workspace file (no link), read once and bounded."""
    try:
        with os.scandir(core.WORK) as entries:
            if not any(entry.name == name for entry in entries):
                raise FileNotFoundError
        handle = os.open(core.WORK / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise ToolError(f"no file named {name!r} in the workspace; nothing was saved")
    except OSError:
        raise ToolError(f"{name!r} is not a regular file in the workspace (a link or something else); nothing was saved")
    try:
        if not stat.S_ISREG(os.fstat(handle).st_mode):
            raise ToolError(f"{name!r} is not a regular file in the workspace (a link or something else); nothing was saved")
        data = bytearray()
        while len(data) <= limit:
            chunk = os.read(handle, min(1 << 20, limit + 1 - len(data)))
            if not chunk:
                break
            data += chunk
    finally:
        os.close(handle)
    if len(data) > limit:
        raise ToolError(f"{name!r} is larger than the {models._size(limit)} still free in the package; nothing was saved")
    if not data:
        raise ToolError(f"{name!r} is empty; nothing was saved")
    return bytes(data)


def _looks_like(ext: str, data: bytes) -> bool:
    head = data[:4096]
    if ext == "3mf":
        return data.startswith(b"PK\x03\x04")  # a zip
    if ext == "glb":
        return data.startswith(b"glTF")
    if ext in ("step", "stp"):
        return head.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"ISO-10303-21;")
    if ext == "ply":
        return data.startswith((b"ply\n", b"ply\r\n"))
    if ext == "stl":
        if len(data) >= 84 and 84 + 50 * int.from_bytes(data[80:84], "little") == len(data):
            return True  # binary: the triangle count matches the size
        return head.lstrip()[:5].lower() == b"solid"
    return b"\0" not in head  # obj is text


def _exports(named: list[tuple[str, str, str]], budget: int) -> list[tuple[str, str, bytes]]:
    """Each export's bytes; all of them together at most `budget`, so memory stays bounded."""
    found = []
    for name, label, ext in named:
        if budget < 1:
            raise ToolError(f"the package is larger than {models._size(MAX_PACKAGE_BYTES)}; nothing was saved")
        data = _workspace_bytes(name, budget)
        if not _looks_like(ext, data):
            raise ToolError(f"{name!r} does not look like a .{ext} file; nothing was saved")
        budget -= len(data)
        found.append((label, ext, data))
    return found


# --- names in a model ----------------------------------------------------------------


def _fold(name: str) -> str:
    """A name as a lookup that ignores case and Unicode form would see it."""
    return unicodedata.normalize("NFKC", name).casefold()


def _route_keys(name: str) -> set[str]:
    """The stored names a raw read of `name` may return: itself, or what Manyfold's get_file
    tries when the route splits off the last extension as a format (models._raw_aliases)."""
    folded = _fold(name)
    return {folded, *models._raw_aliases(folded)}


def _clash(name: str, others: Iterable[str]) -> str:
    """The first other name that `name` would replace, or whose raw route and `name`'s could reach each other."""
    folded, keys = _fold(name), _route_keys(name)
    return next((other for other in others if _fold(other) in keys or folded in _route_keys(other)), "")


async def _exact_names(model_id: str, listed: dict[str, dict[str, Any]]) -> tuple[dict[str, str], str]:
    """Every listed file's exact name, from its own details bound to this model; or why not all of them.

    A file counts only when its details name the same file id in this model, belong to this model
    (isPartOf), give a raw address inside it, and agree with the file list on name and type.
    """
    if len(listed) > models._EXACT_DETAILS:
        return {}, f"too many files for a complete exact-name check (limit {models._EXACT_DETAILS})"
    model_path = f"/models/{model_id}"
    names, problems = {}, []
    for fid, name, detail, problem in await models._exact_files(model_id, list(listed)):
        part_of = detail.get("isPartOf")
        if problem:
            problems.append(f"file {fid}: {problem}")
        elif detail.get("encodingFormat") != listed[fid]["encodingFormat"]:
            problems.append(f"file {fid}: its type differs between the file list and its details")
        elif detail.get("name") != listed[fid]["name"]:
            problems.append(f"file {fid}: its name differs between the file list and its details")
        elif not isinstance(part_of, dict) or models._resource_path(part_of.get("@id")) != model_path:
            problems.append(f"file {fid}: its details do not name this model as its own")
        else:
            names[fid] = name
    if problems:
        return names, f"the exact file listing is incomplete or inconsistent ({len(problems)} file(s); {problems[0]})"
    twice = sorted(name for name, count in Counter(names.values()).items() if count > 1)
    if twice:
        return names, f"more than one file is named {twice[0]!r}"
    return names, ""


# --- writing -------------------------------------------------------------------------


async def _check_existing(model_id: str, parts: list[models._Part], manifest_name: str) -> str:
    """Before any upload: the whole model is tied to exact names, and no new name is taken.

    Every listed file must have one exact, model-bound name (see _exact_names). A new name must not
    equal any of them or Manyfold's special files when case and Unicode form are ignored, since
    the attach would replace that file, nor share a raw download route with one. The raw HEAD
    check of models._check_target runs afterwards as a second layer only. None of this can exclude
    another writer between this check and the attach.
    """
    stop = "Nothing was uploaded."
    try:
        model = await models._existing_model(model_id)
        listed = models._model_parts(model_id, model)
    except ToolError as exc:
        raise ToolError(f"NOT SAVED: {exc}. {stop}")
    new_names = [part.filename for part in parts] + [manifest_name]
    count = len(listed) + len(new_names)
    if count > models._EXACT_DETAILS:
        raise ToolError(
            f"NOT SAVED: model {model_id} has {len(listed)} files; with this package's {len(new_names)} it would hold "
            f"{count}, more than the {models._EXACT_DETAILS} files a package can be verified against exactly. {stop} "
            "Save the package as a new model (without model_id) instead."
        )
    names, problem = await _exact_names(model_id, listed)
    if problem:
        raise ToolError(
            f"NOT SAVED: model {model_id}: {problem}, so it cannot be ruled out that a new file would replace one of "
            f"its files. {stop}"
        )
    existing = [*names.values(), *sorted(models._SPECIAL_FILENAMES)]
    for name in new_names:
        taken = _clash(name, existing)
        if taken:
            raise ToolError(
                f"NOT SAVED: model {model_id} already has a file named {taken!r}, and the package's {name!r} would "
                f"replace it or share its download route (names are compared ignoring case and Unicode form). {stop}"
            )
    try:
        await models._check_target(model_id, [*parts, models._Part("manifest", manifest_name, b"")])
    except ToolError as exc:
        raise ToolError(f"NOT SAVED: {exc}. {stop}")
    return str(model.get("name") or "")


async def _attach(token: str, model_id: str, files: list[dict[str, str]]) -> tuple[int, bytes, str]:
    headers = models._write_headers(token, Accept=models.API, **{"Content-Type": models.API})
    try:
        status, _, body = await models._request(
            "POST", f"/models/{model_id}/model_files", headers, content=json.dumps({"files": files}).encode(), limit=65536,
        )
    except models._NoAnswer as exc:
        return 0, b"", f"Manyfold gave no answer when the files were attached ({exc}); only reading back tells whether they were added."
    if status in (201, 202) or 400 <= status < 500:
        return status, body, ""
    return status, body, f"Manyfold answered HTTP {status} when the files were attached; only reading back tells whether they were added."


async def _create(token: str, name: str, files: list[dict[str, str]], tags: list[str], rev: str, stem: str) -> str:
    headers = models._write_headers(token, Accept=models.API, **{"Content-Type": models.API})
    body_json = {"name": name, "files": files, **({"keywords": tags} if tags else {})}
    unclear = ""
    try:
        status, answer, body = await models._request("POST", "/models", headers, content=json.dumps(body_json).encode(), limit=65536)
    except models._NoAnswer as exc:
        status, answer, body = 0, httpx.Headers(), b""
        unclear = f"gave no answer ({exc})"
    if 400 <= status < 500:
        errors = models._errors_of(body)
        raise ToolError(
            f"NOT SAVED: Manyfold refused to create the model (HTTP {status}{': ' + errors if errors else ''}). "
            f"The request was not sent again and no manifest was written, so package {rev} never counts. The API "
            f"app's owner needs the contributor role and the app needs the write scope; see {models.SETUP}."
        )
    location = urlsplit(answer.get("location", "")).path.rstrip("/")
    model_id = models._id_from(location, "/models/") if status == 201 and location.count("/") == 2 else ""
    if not model_id:
        unclear = unclear or (f"answered HTTP {status}" if status != 201 else "did not say which model it made")
        raise ToolError(
            f"UNKNOWN: Manyfold {unclear} when asked to create the model {name!r}. It may have created the model "
            f"anyway, with the content files of package {rev} (named {stem}.{rev}.*), so the request was not "
            f"repeated, and no manifest was written: package {rev} never counts. If models_search does not find the "
            "model, that does not prove it was not created, so do not start a new save on that basis. Look with "
            f"models_search(query={name!r}); if the model is there, models_get with its id lists its files, and "
            "models_package_save with that model_id adds a complete package under new names. If it is not there, "
            "the owner has to look in Manyfold before anything new is saved."
        )
    return model_id


def _manifest(model_id: str, rev: str, name: str, stem: str, parts: list[models._Part], fmt: str = FORMAT) -> bytes:
    files = [{"role": part.role, "name": part.filename, "bytes": len(part.data), "sha256": part.sha} for part in parts]
    units = package_import.UNITS if fmt == package_import.FORMAT else UNITS  # an import keeps the file's own units
    return _canonical({
        "format": fmt, "model": model_id, "revision": rev, "name": name, "stem": stem, "units": units, "files": files,
    })


async def models_package_save(
    name: str,
    source: str,
    preview: str,
    exports: list[str] | str,
    params: dict[str, Any] | None = None,
    qa: dict[str, Any] | None = None,
    model_id: str = "",
    tags: list[str] | str | None = None,
    provenance: dict[str, Any] | None = None,
) -> str:
    """Save a design into the 3D model library (Manyfold) as one package under new unique names: the editable source (text: Sculta code, a geometry recipe as JSON, ...), params and qa (JSON objects, e.g. the parameters used and inspection results), preview (a workspace PNG) and exports (1 to 8 workspace files: .3mf .stl .step .stp .obj .glb .ply), plus a manifest that pins every file by sha256. Without model_id it makes a new model called `name`; with model_id it adds the package to that model, after checking that none of its files would be replaced. Every file is read back before the manifest is written, and the package counts only once the manifest and every file it lists read back exactly. No check before writing can exclude another writer adding the same names at the same moment. A write whose outcome is unclear is never repeated. To import an existing .stl or .3mf that has no editable source, give source="" and provenance={"original_url", "author", "license", "original_sha256"} with exactly one file in exports: the file must be a complete STL or 3MF whose sha256 is original_sha256, and the preview a real picture of at least 64 px a side. The package then keeps a provenance record instead of the source; it says that only the sha256 was checked, the address is never fetched, and author and license are recorded as given. original_url must be the already-public address of the published original, without credentials; nothing asserts authorship, license or that the preview shows the model. The file is kept byte for byte, so the manifest gives units "as-file", never mm. Off unless the server has MANYFOLD_PACKAGE_SAVE_ENABLED=true and MANYFOLD_SAVE_ENABLED=true."""
    if not _enabled():
        _note(failure_kind="disabled")
        raise ToolError(
            "saving packages to Manyfold is switched off on this server: it needs MANYFOLD_PACKAGE_SAVE_ENABLED=true "
            "and MANYFOLD_SAVE_ENABLED=true, and an API app allowed read, write and upload; see "
            f"{models.SETUP}. Nothing was saved."
        )
    if provenance is None or provenance == {}:
        return await _save_package(name, source, preview, exports, params, qa, model_id, tags)
    return await _save_import(name, source, preview, exports, params, qa, model_id, tags, provenance)


@heavy_call
async def _save_package(
    name: str, source: str, preview: str, exports: list[str] | str, params: Any, qa: Any, model_id: str, tags: Any,
) -> str:
    name = _check_name(name)
    source_data = _check_source(source)
    params_data = _metadata(params, "params", MAX_PARAMS_BYTES)
    qa_data = _metadata(qa, "qa", MAX_QA_BYTES)
    model_id = models._check_id(model_id) if str(model_id or "").strip() else ""
    tag_list = models._tag_list(tags)
    if model_id and tag_list:
        raise ToolError("tags can only be given for a new model (without model_id); nothing was saved")
    shots = _exports(_export_names(exports), MAX_PACKAGE_BYTES - len(source_data) - len(params_data) - len(qa_data))
    try:
        shown_preview, _ = await models._incoming_preview(preview)
    except ToolError as exc:
        raise ToolError(f"preview: {exc}; nothing was saved")

    rev, stem = _package_tag(), models._stem(name)
    prefix = f"{stem}.{rev}."
    parts = [
        models._Part("source", prefix + _FIXED["source"], source_data),
        models._Part("params", prefix + _FIXED["params"], params_data),
        models._Part("qa", prefix + _FIXED["qa"], qa_data),
        models._Part("preview", prefix + _FIXED["preview"], shown_preview.data),
        *(models._Part("export", f"{prefix}{label}.{ext}", data) for label, ext, data in shots),
    ]
    if sum(len(part.data) for part in parts) > MAX_PACKAGE_BYTES:
        raise ToolError(f"the package is larger than {models._size(MAX_PACKAGE_BYTES)}; nothing was saved")
    return await _write(name, model_id, tag_list, rev, stem, parts, FORMAT)


def _import_name(exports: Any) -> tuple[str, str, str]:
    """(workspace name, label, extension) of the one .stl or .3mf an import takes, checked without reading it."""
    listed = [exports] if isinstance(exports, str) else exports if isinstance(exports, list) else None
    if not listed or len(listed) != 1 or not isinstance(listed[0], str):
        raise ToolError(
            "with provenance, exports must name exactly one file from the workspace: the .stl or .3mf being "
            "imported; nothing was saved"
        )
    name = listed[0]
    try:
        plain = core.safe_name(name)
    except ToolError:
        plain = ""
    if plain != name:
        raise ToolError(f"the export must be the plain name of a file in the workspace, not {name[:120]!r}; nothing was saved")
    base, dot, ext = name.rpartition(".")
    ext = ext.lower()
    if not dot or not base or ext not in package_import.EXTENSIONS:
        raise ToolError(f"an import takes exactly one .stl or .3mf file, not {name!r}; nothing was saved")
    label = _label(base)
    return name, f"export-{label}" if label in _IMPORT_RESERVED else label, ext


@heavy_call
async def _save_import(
    name: str, source: Any, preview: str, exports: Any, params: Any, qa: Any, model_id: str, tags: Any, provenance: Any,
) -> str:
    """An existing .stl or .3mf as a package with a provenance record instead of editable source."""
    name = _check_name(name)
    if source != "":
        raise ToolError(
            "give either source (a design package) or provenance (an existing .stl or .3mf imported without "
            "editable source), not both: with provenance, source must be empty; nothing was saved"
        )
    given = package_import.check_provenance(provenance)
    params_data = _metadata(params, "params", MAX_PARAMS_BYTES)
    qa_data = _metadata(qa, "qa", MAX_QA_BYTES)
    model_id = models._check_id(model_id) if str(model_id or "").strip() else ""
    tag_list = models._tag_list(tags)
    if model_id and tag_list:
        raise ToolError("tags can only be given for a new model (without model_id); nothing was saved")
    file, label, ext = _import_name(exports)
    budget = MAX_PACKAGE_BYTES - len(params_data) - len(qa_data) - package_import.MAX_RECORD_BYTES
    data = _workspace_bytes(file, budget)  # read once: these very bytes are checked, pinned and uploaded
    digest = hashlib.sha256(data).hexdigest()
    if digest != given["original_sha256"]:
        raise ToolError(
            f"provenance original_sha256 does not match {file!r} (its sha256 is {digest}); nothing was saved"
        )
    try:
        described = await asyncio.to_thread(package_import.check_model, ext, data)
    except ToolError as exc:
        raise ToolError(f"{file!r} is {exc}; nothing was saved")
    try:
        shown_preview, _ = await models._incoming_preview(preview)
        await asyncio.to_thread(package_import.check_preview, shown_preview.data)
    except ToolError as exc:
        raise ToolError(f"preview: {exc}; nothing was saved")

    rev, stem = _package_tag(), models._stem(name)
    prefix = f"{stem}.{rev}."
    export_name = f"{prefix}{label}.{ext}"
    parts = [
        models._Part("provenance", prefix + _IMPORT_FIXED["provenance"], package_import.record(given, export_name, data)),
        models._Part("params", prefix + _IMPORT_FIXED["params"], params_data),
        models._Part("qa", prefix + _IMPORT_FIXED["qa"], qa_data),
        models._Part("preview", prefix + _IMPORT_FIXED["preview"], shown_preview.data),
        models._Part("export", export_name, data),
    ]
    if sum(len(part.data) for part in parts) > MAX_PACKAGE_BYTES:
        raise ToolError(f"the package is larger than {models._size(MAX_PACKAGE_BYTES)}; nothing was saved")
    imported = (
        f"It holds an existing .{ext} file imported with provenance instead of editable source ({described}). "
        f'Its manifest gives units "{package_import.UNITS}": the file\'s own, never converted or relabeled.'
    )
    return await _write(name, model_id, tag_list, rev, stem, parts, package_import.FORMAT, imported)


async def _write(
    name: str, model_id: str, tag_list: list[str], rev: str, stem: str, parts: list[models._Part], fmt: str,
    imported: str = "",
) -> str:
    """Upload, attach and read back the content files; then the manifest, last; then check the whole package."""
    manifest_name = f"{stem}.{rev}.{_MANIFEST}"
    await services._manyfold_headers()  # reading back must work before anything is written
    shown_name = name
    if model_id:
        shown_name = await _check_existing(model_id, parts, manifest_name) or name
    try:
        token, _ = await services.manyfold_token(models.SAVE_SCOPE)
    except ToolError as exc:
        raise ToolError(f"{exc} Nothing was saved.")
    try:
        uploads = [await models._upload(token, part) for part in parts]
    except models._Refused as exc:
        raise ToolError(
            f"NOT SAVED: {exc}. Nothing was added to Manyfold: uploads are not part of any model until they are "
            f"attached. The API app's owner needs the contributor role and the app needs the upload scope; see {models.SETUP}."
        )
    files = [{"id": url, "name": part.filename} for url, part in zip(uploads, parts)]
    new = not model_id
    notes = []
    if new:
        model_id = await _create(token, name, files, tag_list, rev, stem)
    else:
        status, body, note = await _attach(token, model_id, files)
        if 400 <= status < 500:
            errors = models._errors_of(body)
            raise ToolError(
                f"NOT SAVED: Manyfold refused to add the files of package {rev} to model {model_id} (HTTP {status}"
                f"{': ' + errors if errors else ''}). The request was not sent again and no manifest was written, so "
                f"package {rev} never counts. The API app's owner needs permission to edit that model and the app "
                f"needs the write scope; see {models.SETUP}."
            )
        notes += [note] if note else []
    shown = f"{shown_name!r} [id {model_id}]"

    await models._verify(model_id, parts)
    verified = sum(part.state == "verified" for part in parts)
    if verified < len(parts):
        late = any(part.state not in ("verified", "MISMATCH") for part in parts)
        raise ToolError("\n".join([
            f"NOT SAVED: package {rev} was sent to {'a new' if new else 'the existing'} model {shown}, but only "
            f"{verified} of {len(parts)} files were verified by reading them back, so its manifest was not uploaded "
            "and the package never counts:",
            *notes,
            *(models._part_line(part) for part in parts),
            "This save sent no delete or replace request, and nothing was sent again. "
            + ("Manyfold adds files in background jobs, so a pending file may still arrive. " if late else "")
            + f"Files of package {rev} stay in the model without a manifest, and models_package_verify never reports "
            f'them as verified. models_get(model_id="{model_id}") shows what the model holds; a new save would be a '
            "separate package under new names, not a repeat or completion of this one.",
        ]))

    manifest = models._Part("manifest", manifest_name, _manifest(model_id, rev, name, stem, parts, fmt))
    call = _verify_call(model_id, rev, manifest.sha)
    try:
        upload = await models._upload(token, manifest)
    except models._Refused as exc:
        raise ToolError(
            f"NOT SAVED: package {rev} in model {shown}: every content file was verified, but {exc}, so the manifest "
            "was never attached and the package never counts. This save sent no delete or replace request. "
            f'models_get(model_id="{model_id}") shows what the model holds.'
        )
    status, body, note = await _attach(token, model_id, [{"id": upload, "name": manifest.filename}])
    if 400 <= status < 500:
        errors = models._errors_of(body)
        raise ToolError(
            f"NOT SAVED: package {rev} in model {shown}: every content file was verified, but Manyfold refused to add "
            f"its manifest (HTTP {status}{': ' + errors if errors else ''}). It was not sent again. Unless Manyfold "
            "added it anyway, the package does not count; before anything else, this call settles it by reading "
            f"only: {call}"
        )
    notes += [note] if note else []
    await models._verify(model_id, [manifest])
    if manifest.state == "MISMATCH":
        raise ToolError("\n".join([
            f"NOT SAVED: package {rev} in model {shown}: Manyfold holds different bytes for its manifest than were "
            "sent, so the package does not count. The manifest was not sent again, and this save sent no delete or "
            f"replace request. Read-only check: {call}",
            *notes, models._part_line(manifest),
        ]))
    if manifest.state != "verified":
        last = f" (last check: {manifest.note})" if manifest.note else ""
        raise ToolError("\n".join([
            f"PENDING: package {rev} in model {shown}: every content file was verified by reading it back, but its "
            f"manifest {manifest.filename} was not readable yet{last}. Manyfold adds files in background jobs, so it "
            "may still arrive; it was not sent again. Check in a few minutes with this call (it only reads and is "
            f"safe to repeat): {call}. A new save would be a separate package under new names, not a completion of "
            "this one.",
            *notes,
        ]))

    try:
        model = await models._existing_model(model_id)
    except ToolError as exc:
        raise ToolError(
            f"NOT VERIFIED: package {rev} was written to model {shown} and its manifest read back, but the final "
            f"read-only check could not read the model ({exc}), so it does not count yet. This save sent no delete "
            f"or replace request, and nothing was sent again. Check with this call, which only reads: {call}"
        )
    checks, found = await _package_checks(model_id, model, rev, manifest.sha)
    ok, report = _report(f"package {rev} of model {shown}", checks, call)
    if not ok:
        raise ToolError(
            f"NOT VERIFIED: package {rev} was written to model {shown}, but the final read-only check did not confirm "
            f"it, so it does not count yet. This save sent no delete or replace request, and nothing was sent "
            f"again.\n{report}"
        )
    source_ref = checks[1].file_id or checks[1].filename
    lines = [f"Saved package {rev} {'as a new model' if new else 'added to the existing model'} {shown}."]
    lines += [imported] if imported else []
    link = str(model.get("@id") or "")
    if link:
        lines.append(f"Link: {link}")
    lines += notes
    lines.append("The manifest and every file it lists were read back from Manyfold and match:")
    lines += [models._check_line(check) for check in checks]
    if found:
        lines.append(package_import.summary(found))
    lines.append(f"Manifest sha256 {manifest.sha}. Check the package again at any time (it only reads): {call}")
    if found:
        export = next(check for check in checks if check.label == "export")
        lines.append(
            f'models_get(model_id="{model_id}", file="{export.file_id or export.filename}") gives the imported file; '
            f'it has no editable source. models_package_save with model_id="{model_id}" adds the next package. The '
            "preview is attached, not selected as the cover; models_preview selects one."
        )
        return "\n".join(lines)
    lines.append(
        f'To edit: models_get(model_id="{model_id}", file="{source_ref}") gives the exact source; models_package_save '
        f'with model_id="{model_id}" adds the next package. The preview is attached, not selected as the cover; '
        "models_preview selects one."
    )
    return "\n".join(lines)


# --- verifying, by reading only ----------------------------------------------------------


def _parse_manifest(data: bytes, model_id: str, rev: str, stem: str) -> tuple[list[dict[str, Any]], str]:
    """The manifest's file entries, or why it is not a manifest of this model and revision."""
    try:
        found = json.loads(data.decode("utf-8"))
        canonical = _canonical(found)
    except (UnicodeDecodeError, TypeError, ValueError, RecursionError):
        return [], "it is not JSON with finite numbers"
    if not isinstance(found, dict) or set(found) != _MANIFEST_KEYS:
        return [], "it does not have exactly the manifest's fields"
    if canonical != data:
        return [], "it is not in the manifest's canonical form"
    if (found["format"], found["units"]) not in ((FORMAT, UNITS), (package_import.FORMAT, package_import.UNITS)):
        return [], (
            f"its format is not {FORMAT} in {UNITS} or {package_import.FORMAT} in units {package_import.UNITS!r}"
        )
    imported = found["format"] == package_import.FORMAT
    fixed = _IMPORT_FIXED if imported else _FIXED
    known_roles = _IMPORT_ROLES if imported else _ROLES
    reserved = _IMPORT_RESERVED if imported else _RESERVED
    extensions = package_import.EXTENSIONS if imported else EXPORT_EXTENSIONS
    most = 1 if imported else MAX_EXPORTS
    if found["model"] != model_id:
        named = found["model"] if isinstance(found["model"], str) and models._ID.fullmatch(found["model"]) else "?"
        return [], f"it names model {named}"
    if found["revision"] != rev or found["stem"] != stem or not isinstance(found["name"], str):
        return [], "it names another revision or design"
    entries = found["files"]
    if not isinstance(entries, list) or not all(isinstance(e, dict) and set(e) == _FILE_KEYS for e in entries):
        return [], "its file list is malformed"
    roles: Counter[str] = Counter()
    total, seen = 0, set()
    for entry in entries:
        role, name, size, digest = entry["role"], entry["name"], entry["bytes"], entry["sha256"]
        match = PACKAGE_FILE.fullmatch(name) if isinstance(name, str) else None
        if (
            role not in known_roles or not match or match["stem"] != stem or match["rev"] != rev
            or type(size) is not int or size < 1 or not isinstance(digest, str) or not _SHA256.fullmatch(digest)
        ):
            return [], "a file entry is malformed or names a file outside this package"
        suffix = f"{match['label']}.{match['ext']}"
        if role == "export":
            if match["label"] in reserved or match["ext"] not in extensions:
                return [], f"export {name} is not of a supported type"
        elif suffix != fixed[role]:
            return [], f"the {role} entry names {name}"
        if role == "provenance" and size > package_import.MAX_RECORD_BYTES:
            return [], f"its provenance record is listed as larger than {models._size(package_import.MAX_RECORD_BYTES)}"
        if name.casefold() in seen:
            return [], "it lists a file twice"
        seen.add(name.casefold())
        roles[role] += 1
        total += size
    if any(roles[role] != 1 for role in fixed) or not 1 <= roles["export"] <= most or total > MAX_PACKAGE_BYTES:
        if imported:
            return [], "it does not list one provenance record, params, qa, preview and one .stl or .3mf export"
        return [], f"it does not list one source, params, qa and preview and 1 to {MAX_EXPORTS} exports"
    return entries, ""


async def _read_manifest(model_id: str, check: models._Check, counts: Counter[str]) -> bytes:
    """The manifest's bytes, read once by exact name; sets the check's state."""
    return await _read_exact(
        model_id, check, counts, MAX_MANIFEST_BYTES, f"larger than the {models._size(MAX_MANIFEST_BYTES)} a manifest may be",
    )


async def _read_exact(model_id: str, check: models._Check, counts: Counter[str], limit: int, too_big: str) -> bytes:
    """A small file's bytes, at most `limit`, read once by exact name; sets the check's state."""
    name = check.filename.casefold()
    if counts[name] != 1 or any(counts[alias] for alias in models._raw_aliases(name)):
        check.state, check.note = "unconfirmed", "the file has an ambiguous raw filename route"
        return b""
    try:
        headers = {**await services._manyfold_headers(), "Accept": "*/*"}
        status, _, data = await models._request("GET", models._raw_path(model_id, check.filename), headers, limit=limit)
    except models._NoAnswer as exc:
        check.state, check.note = "unreadable", f"reading it got no answer ({exc})"
        return b""
    except ToolError:
        check.state, check.note = "unreadable", "read authorization was unavailable"
        return b""
    if status != 200:
        check.state = "unreadable"
        check.note = "a registered file whose bytes returned HTTP 404" if status == 404 else f"reading it answered HTTP {status}"
        return b""
    if len(data) > limit:
        check.state, check.note = "unreadable", too_big
        return b""
    check.size, check.sha = len(data), hashlib.sha256(data).hexdigest()
    check.state = "match" if check.sha == check.expected else "MISMATCH"
    return data


async def _hash_listed(model_id: str, check: models._Check, counts: Counter[str], size: int) -> None:
    name = check.filename.casefold()
    if counts[name] != 1 or any(counts[alias] for alias in models._raw_aliases(name)):
        check.state, check.note = "unconfirmed", "the file has an ambiguous raw filename route"
        return
    state, got, digest, note = await models._hash_remote(model_id, check.filename, max_bytes=size)
    if state == "read":
        check.size, check.sha = got, digest
        check.state = "match" if digest == check.expected and got == size else "MISMATCH"
    elif state == "absent":
        check.state, check.note = "unreadable", "a registered file whose bytes returned HTTP 404"
    elif note.startswith("larger than"):
        check.state, check.note = "unreadable", f"Manyfold has more bytes than the {size} the manifest lists, so it was not read"
    else:
        check.state, check.note = state, note


async def _package_checks(
    model_id: str, model: dict[str, Any], rev: str, digest: str,
) -> tuple[list[models._Check], dict[str, Any] | None]:
    """The manifest first, by exact name and sha256; then each file it lists; then anything else of the revision.

    For an import, also its provenance record as read back, once it matches and is tied to the export.
    """
    manifest = models._Check("manifest", expected=digest)
    try:
        listed = models._model_parts(model_id, model)
    except ToolError as exc:
        manifest.state, manifest.note = "unconfirmed", str(exc)
        return [manifest], None
    names, uncertainty = await models._verification_names(model_id, listed)
    if uncertainty:
        manifest.state, manifest.note = "unconfirmed", uncertainty
        return [manifest], None
    tagged = {fid: name for fid, name in names.items() if rev.casefold() in name.casefold()}
    manifests = sorted(
        (name, fid, match["stem"]) for fid, name in tagged.items()
        if (match := PACKAGE_FILE.fullmatch(name)) and match["rev"] == rev and f"{match['label']}.{match['ext']}" == _MANIFEST
    )

    def leftovers(known: set[str], note: str) -> list[models._Check]:
        return [
            models._Check("unlisted", filename=name, file_id=fid, state="unconfirmed", note=note)
            for fid, name in sorted(tagged.items(), key=lambda item: item[1]) if name not in known
        ]

    if not manifests:
        manifest.state, manifest.note = "absent", f"no manifest of package {rev} in the model's file list"
        return [manifest, *leftovers(set(), "a file of this package revision, but no manifest lists it")], None
    if len(manifests) > 1:
        manifest.state = "unconfirmed"
        manifest.note = f"more than one manifest names package {rev}: {', '.join(name for name, _, _ in manifests)[:400]}"
        return [manifest], None
    manifest.filename, manifest.file_id, stem = manifests[0]
    counts = models._raw_name_counts(names)
    data = await _read_manifest(model_id, manifest, counts)
    if manifest.state != "match":
        return [manifest], None
    entries, problem = _parse_manifest(data, model_id, rev, stem)
    if problem:
        manifest.state = "unconfirmed"
        manifest.note = f"its bytes match, but it is not a valid package manifest for this model and revision: {problem}"
        return [manifest], None
    by_name = {name: fid for fid, name in tagged.items()}
    checks, found = [manifest], None
    for entry in entries:
        check = models._Check(entry["role"], filename=entry["name"], expected=entry["sha256"])
        check.file_id = by_name.get(entry["name"], "")
        if not check.file_id:
            check.state, check.note = "absent", "the manifest lists it, but the model's file list does not"
        elif entry["role"] == "provenance":
            found = await _check_record(model_id, check, counts, entry, entries)
        else:
            await _hash_listed(model_id, check, counts, entry["bytes"])
        checks.append(check)
    known = {entry["name"] for entry in entries} | {manifest.filename}
    return checks + leftovers(known, "a file of this package revision that the manifest does not list"), found


async def _check_record(
    model_id: str, check: models._Check, counts: Counter[str], entry: dict[str, Any], entries: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """An import's provenance record: read by exact name within its listed size, then tied to the one export."""
    size = entry["bytes"]
    data = await _read_exact(
        model_id, check, counts, size, f"Manyfold has more bytes than the {size} the manifest lists, so it was not read",
    )
    if check.state == "match" and check.size != size:
        check.state = "MISMATCH"  # the listed size counts as much as the sha256, as for every other listed file
    if check.state != "match":
        return None
    export = next(e for e in entries if e["role"] == "export")
    found, problem = package_import.parse_record(data, export)
    if problem:
        check.state = "unconfirmed"
        check.note = f"its bytes match, but it is not a valid provenance record for this package: {problem}"
    return found


def _report(what: str, checks: list[models._Check], call: str) -> tuple[bool, str]:
    """VERIFIED only when the manifest and every file it lists match, and nothing else carries the revision."""
    ok = bool(checks) and all(check.state == "match" for check in checks)
    if ok:
        lines = [f"VERIFIED: {what}: the manifest and every file it lists were read back and match."]
    else:
        counts = [
            f"{sum(check.state == state for check in checks)} {shown}"
            for state, shown in models._SHOWN.items() if any(check.state == state for check in checks)
        ]
        lines = [f"NOT VERIFIED: {what}: {', '.join(counts)}."]
    lines += [models._check_line(check) for check in checks]
    states = {check.state for check in checks}
    if "MISMATCH" in states:
        lines.append("Manyfold holds different bytes than expected, so this package does not count. This check wrote nothing.")
    if "absent" in states:
        lines.append(
            "Manyfold adds uploaded files in background jobs, so an absent file may still be pending: check again in a "
            f"few minutes with {call} (it only reads). A package whose save reported NOT SAVED never gets its "
            "manifest; a new save writes a complete one under new names."
        )
    if states & {"unreadable", "unconfirmed"}:
        lines.append(
            "A file that could not be read or tied to exactly one name is neither confirmed nor ruled out: check again "
            f"later with {call} before saving anything again."
        )
    return ok, "\n".join(lines)


async def models_package_verify(model_id: str, revision: str, manifest_sha256: str) -> str:
    """Check a package saved by models_package_save; it only reads, so it is safe to repeat. Give the model_id, the package revision (like p20261216T120000Z-1a2b3c4d) and the manifest_sha256 the save printed. The manifest is read by its exact name, must match that sha256 and name this very model and revision; then every file it lists is read and compared. Reported as VERIFIED only when all match and no other file carries the revision; otherwise NOT VERIFIED with each file as match, MISMATCH, absent (may still be pending), unreadable or unconfirmed. For an import (provenance instead of source), the provenance record must also be tied to its one .stl or .3mf by sha256 and size; the report repeats what the record states and what was not checked. Use it after a save reported PENDING, NOT SAVED or NOT VERIFIED: a new save is always a separate package, never a completion of an earlier one."""
    model_id = models._check_id(model_id)
    rev = _check_package_revision(revision)
    digest = _check_digest(manifest_sha256)
    model = await models._existing_model(model_id)
    checks, found = await _package_checks(model_id, model, rev, digest)
    what = f"package {rev} of model {str(model.get('name') or '(no name)')!r} [id {model_id}]"
    ok, report = _report(what, checks, _verify_call(model_id, rev, digest))
    return f"{report}\n{package_import.summary(found)}" if ok and found else report


PACKAGE_TOOLS = [models_package_save, models_package_verify]
