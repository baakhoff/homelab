# Packages in Manyfold

`lab_mcp/packages.py` adds a design revision to Manyfold as one **package**: the
editable source, its parameters and QA facts, a preview, the exported files, and a manifest
that pins all of them by sha256. A package counts only after reading it back confirms it.
The tool sends no delete, rename or replace request. Use one writer per model.

The same tool also **imports** an existing STL or 3MF that has no editable source: a
provenance record takes the place of the source (see [Importing](#importing-an-existing-stl-or-3mf)).

It exports `PACKAGE_TOOLS = [models_package_save, models_package_verify]`, and the image's
`tools.py` registers them right after the model tools. Both are always listed; `app.py`
logs them as private tools (sizes, the error's class, and `run` only for a save refused
as switched off), and `lab_services` and `api_find("models")` describe them.

## Switch

Saving is off by default. `models_package_save` writes only when the server has **both**:

| Variable | Value |
|---|---|
| `MANYFOLD_SAVE_ENABLED` | `true` (the existing Manyfold write switch) |
| `MANYFOLD_PACKAGE_SAVE_ENABLED` | `true` (packages only; default `false`) |

Any other value, `yes` and `1` included, leaves saving off. With saving off the tool sends no
request at all. It uses the same API app as `models_save` (scopes `read`, `write` and
`upload`, owner with the contributor role; see `clusters/lab/manyfold/README.md`).
`models_package_verify` only reads, so it needs neither switch.

## What a package holds

Every name is `<stem>.<revision>.<label>.<ext>`. The stem comes from the design's name
(`Wall bracket` becomes `wall-bracket`). The revision is new on every save, for example
`p20261216T120000Z-1a2b3c4d`: UTC time to the second, then 32 random bits. The leading `p`
keeps it apart from Sculta revisions (`r…`).

| Role | File | From |
|---|---|---|
| source | `…source.txt` | `source`: the full editable text (Sculta code, a recipe as JSON, …), at most 1 MiB |
| params | `…params.txt` | `params`: a JSON object, at most 1 MiB |
| qa | `…qa.txt` | `qa`: a JSON object (inspection results), at most 256 KiB |
| preview | `…preview.png` | `preview`: a PNG in the workspace, checked as `models_preview` does |
| export | `…<label>.<ext>` | `exports`: 1 to 8 workspace files; the label is the file's own name in lower case, with any other characters turned into `-` |
| manifest | `…manifest.txt` | written last, by the tool itself |

All content files together come to at most 64 MiB, and they are read within that budget.

**Supported exports:** `.3mf .stl .step .stp .obj .glb .ply`. Manyfold v0.154.1's
`AddUploadedFileToModelJob` silently drops an upload whose type it does not index, `.json`
included. Other types are refused before anything is sent, and so are `.gltf` and `.blend`,
which do not stand alone. Each export is also checked for its type's signature (a zip for
3MF, `ISO-10303-21;` for STEP, a size that matches the triangle count or `solid` for STL,
`glTF` for GLB, `ply` for PLY, text for OBJ). Params, QA and the manifest are JSON stored as
`.txt` for the same reason.

The same job also *replaces* a file that has the same name. Before anything is written to an
existing model, the tool checks every new name against the model's complete file list and
file details. A missing download alone does not prove that a name is free. This check is
not a lock: another writer could take a name before attachment. A model that would end up
with more than 50 files is refused, because a package there could not be checked exactly.

## Manifest (`lab-mcp.package/1`)

The manifest is canonical JSON: keys sorted, no spaces, ASCII only, finite numbers, one
trailing newline. Its exact bytes are what the sha256 covers:

```json
{"files":[{"bytes":82,"name":"wall-bracket.p20261216T120000Z-1a2b3c4d.source.txt","role":"source","sha256":"…"},…],"format":"lab-mcp.package/1","model":"<model id>","name":"Wall bracket","revision":"p20261216T120000Z-1a2b3c4d","stem":"wall-bracket","units":"mm"}
```

It lists exactly one source, params, qa and preview, and 1 to 8 exports. Every listed name
belongs to the same stem and revision. The manifest names the model it was written into, so
a copy in another model never verifies.

## Importing an existing STL or 3MF

```
models_package_save(name="Wall bracket", source="", preview="view.png", exports=["bracket.stl"],
                    provenance={"original_url": "https://…", "author": "…", "license": "…",
                                "original_sha256": "<64 hex>"})
```

`provenance` is the last, optional argument; the others keep their order and defaults. An
empty object or none at all makes a design package as before. With provenance, `source` must
be `""` and `exports` must name exactly one `.stl` or `.3mf` in the workspace. The import
uses the same switches, API app, name checks, two-step write and read-back as a design
package; it adds no write authority. It never downloads anything: the original address is
text only. Give the already-public address of the published original, without credentials:
the check below is about form only, so a plain path can still hold something private, and
nothing tells whether an address is public. Nothing in an import asserts who made the file,
under which license it may be used, or that the preview shows it.

The imported file is uploaded byte for byte, so its units stay its own: an STL has none, and
a 3MF declares its own (`millimeter` unless its `<model unit=…>` says otherwise). An import's
manifest therefore gives `"units":"as-file"`, never `mm`; nothing is converted or relabeled.

Checked before anything is sent (each refusal says `nothing was saved`):

| What | Check |
|---|---|
| `provenance` | exactly the four fields; unknown field names are counted, never echoed |
| `original_url` | a plain `http`/`https` address: host name with a dot, optional port, path. No user name or password, query (`?`), fragment (`#`), `;` parameters, IP address or non-ASCII; at most 2000 characters. A refusal never repeats the value |
| `author`, `license` | one line each, 1 to 200 characters, no control or hidden (format) characters. Kept as given, **not checked** |
| `original_sha256` | 64 hex digits, equal to the sha256 of the workspace file. The file is read once; those bytes are checked, pinned and uploaded |
| STL | a binary STL whose size is exactly 84 + 50 × its triangle count (at least one), or an ASCII STL that parses facet by facet (normal, three vertices) from `solid` to a final `endsolid` |
| 3MF | a zip that starts at byte 0 and ends with its end record. Before the zip is opened, its central directory (at most 1 MiB) is walked record by record where the end records (zip64 ones too) put it, ending exactly there with the count they give; at most 1024 parts. Then at most 512 MiB unpacked (by the sizes the zip lists); no encryption, only deflate or stored; no part name twice; every part read to its listed size and CRC; `[Content_Types].xml` and `_rels/.rels` in their OPC namespaces; exactly one 3D model relationship to a plain part name that is present; that part declared once with the 3D model content type `application/vnd.ms-package.3dmanufacturing-3dmodel+xml` (by its `Override`, else the `Default` for its extension; ASCII case ignored); that part well-formed XML whose root, within its first 64 KiB, is `<model>` of the 3MF core namespace, with one `<resources>` and then one `<build>` of that namespace directly inside (3MF Core 4.1). Any DTD is refused, so no entity is expanded. Geometry and the rest of the OPC and 3MF rules are **not checked** |
| preview | as for a design, then at least 64 px a side and neither one flat colour nor fully transparent. Whether it shows this model is **not checked** |

An import holds:

| Role | File |
|---|---|
| provenance | `…provenance.txt`, the record below, at most 16 KiB |
| params, qa, preview | as in a design package (`{}` when not given) |
| export | `…<label>.stl` or `…<label>.3mf`, the imported file; a file named `provenance.*` gets the label `export-provenance` |
| manifest | `…manifest.txt`, format `lab-mcp.package-import/1`, units `as-file`, otherwise as above |

The provenance record is canonical JSON like the manifest:

```json
{"author":"…","checked":["original_sha256"],"export":"wall-bracket.p20261216T120000Z-1a2b3c4d.bracket.stl","format":"lab-mcp.provenance/1","license":"…","original_bytes":134,"original_sha256":"…","original_url":"https://…"}
```

`checked` is always exactly `["original_sha256"]`: the record claims only that the export has
these bytes. Verifying an import also reads the record (by exact name, within its listed
size), requires exactly its listed size and sha256 before using it, and requires its fields
in the accepted form, its `export`, `original_sha256` and `original_bytes` equal to the
manifest's one export entry, and `checked` unchanged. A design manifest never lists a
provenance record, and an import manifest never lists a source. A design manifest must say
`mm` and an import manifest `as-file`. The save and verify replies end with what the record
states, that the address was never fetched, and what was not checked: author, license, the
address and what it shows, and whether the preview shows the model.

To turn imports off, turn package saving off (`MANYFOLD_PACKAGE_SAVE_ENABLED` not `true`):
it stops design packages and imports alike, and verifying keeps working.

## Saving

1. Every input is checked before anything is sent: names, types, signatures, sizes, the
   preview, and free names in an existing model.
2. The content files go up over tus and are attached in one request: `POST /models` for a new
   model, `POST /models/{id}/model_files` for an existing one. An unclear answer (5xx, no
   answer) is never retried; only reading back decides.
3. Every content file is read back. If any one is missing, different or unreadable, **no
   manifest is written** and the answer is `NOT SAVED`. The files that did arrive stay behind
   as an incomplete package that never verifies.
4. The manifest goes up last, is attached, and is read back.
5. Last comes the full read-only check, the same one `models_package_verify` runs.

| Answer | Meaning |
|---|---|
| `Saved package … as a new model / added to the existing model` | the manifest and every file it lists read back exactly; the reply ends with the verify call and the manifest's sha256 |
| `NOT SAVED:` | the package does not count; some files may still arrive. If the reply gives a verify call after a refused manifest attachment, run it before doing anything else |
| `UNKNOWN:` | creation may have succeeded without a usable model id. Check with `models_search` and `models_get`; if not found, inspect Manyfold directly before any new save |
| `PENDING:` | every content file was verified, but the manifest is not readable yet; run the printed `models_package_verify` call before saving again |
| `NOT VERIFIED:` | written, but the final check did not confirm it |

## Verifying

```
models_package_verify(model_id="…", revision="p…", manifest_sha256="<64 hex>")
```

1. Finds the single file named `<stem>.<revision>.manifest.txt` in the model's file list.
   Two manifests for one revision are ambiguous.
2. Reads it by its exact name (at most 64 KiB, no redirects), compares it with
   `manifest_sha256`, then parses it. It must be in the format above and name this model and
   revision.
3. Reads every listed file by its exact name, up to its listed size, and compares size and
   sha256.
4. Any other file in the model that carries the revision is reported as unlisted.

It answers `VERIFIED` only when all of these match. Otherwise `NOT VERIFIED`, with each file
marked `match`, `MISMATCH`, `absent` (it may still be arriving), `unreadable` or
`unconfirmed`. A wrong sha256 for the manifest stops the check before any listed file is
read.

## Tests

`tests/test_packages.py` runs against the loopback fake Manyfold of `tests/test_models.py`,
with made-up data only. `tests/test_package_import.py` runs imports and their verification
against the same fake, side by side with design packages, and
`tests/test_package_import_checks.py` checks the provenance, STL, 3MF, preview and record
rules offline, on synthetic files built in memory. That fake also drops types Manyfold does not index, can hold back an
attachment, can answer an attach with a chosen status, and can break one raw path.
`tests/test_package_wiring.py` checks the wiring: each tool listed once after the model
tools, `lab_services` and the models guide, the log lines, and, in a fresh interpreter per
case, the switch values the Deployment ships and each step of
`docs/runbooks/geometry-worker.md` sets. From `images/lab-mcp`:

```
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. uv run --offline --no-project --python 3.13 \
  --with-requirements requirements.txt --with pytest --with reportlab \
  python -B -m pytest -q -p no:cacheprovider -rs tests/test_packages.py tests/test_package_wiring.py \
  tests/test_package_import.py tests/test_package_import_checks.py
```
