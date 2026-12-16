# models: Manyfold, the 3D model library

Prefer the typed tools; api_call on this service is for reads they do not
cover.

- models_search(query, tags, collection, page): by words in the name, tags
  (all must match) and a collection's name or id. One page per call; the
  answer gives the call for the next page.
- models_get(model_id): a model's link, tags, collections, Sculta revisions
  (newest first) and files with their real file names, sizes and ids, 50
  files per page.
- models_get(model_id, file=<file id or file name>): copies that file into
  the workspace for download, with its sha256. A Sculta source
  (.sculta.txt) is also shown in full, exactly as stored.
- models_save(name, code, model_id=""): saves Sculta source (mm) as one
  revision: <name>.<revision>.sculta.txt, .3mf and .png, under names no
  other save uses. Without model_id it makes a new model; with model_id it
  adds the files to exactly that model and replaces nothing. It reports a
  save only when every file read back from Manyfold matches; otherwise it
  says which files are pending or differ, and how to check. Never repeat a
  save that was reported UNKNOWN or pending before checking with
  models_search and models_get. It is off unless the server has
  MANYFOLD_SAVE_ENABLED=true.
- models_verify(model_id, revision=... or file=..., expected=...): reads a
  revision's source, 3MF and PNG, or one file, back from Manyfold and
  compares each sha256 with expected; VERIFIED only when all match. It only
  reads: use it to check the bytes after a save or preview reported PENDING
  or UNKNOWN. For a preview, also check selection separately. Even one
  file needs a complete listing (up to 50 attachments) and an unambiguous
  download route.
- models_preview(model_id): inspect the selected cover, even with writes
  off. Use the returned models_get call to download and view a PNG when
  available; view native renders on the Manyfold model page.
- models_preview(model_id, file): give the exact workspace PNG filename,
  not a path or blank (up to 16 MiB and 4096 px a side). If safe, it adds
  and selects a missing cover as preview-<first 16 hex digits of sha256>.png,
  selects an exact matching attachment without re-uploading, or replaces the
  selected standalone PNG under its existing filename and ID. Identical
  selected bytes need no write. Meshes, native renders and Sculta revision
  files are not replacement targets. Switching from a mesh, JPEG or revision
  PNG preserves that file; a search for a reusable PNG checks at most 12
  other PNGs and requires a unique match for reuse. Full-list checks stop at 50 file details
  per listing, including any new attachment. Writes require
  MANYFOLD_SAVE_ENABLED=true and are not retried by the tool.

For a cover write to be verified, both the PNG bytes and its selection must
be read back. PENDING or UNKNOWN is not proof that nothing changed: a failed
selection can leave an attachment. Use the reported models_verify call for
the bytes and models_preview(model_id) for selection, without writing.
Do not retry blindly or write while someone else is editing the model.

To edit a saved design: models_get(model_id) for the newest revision's
source file id, models_get(model_id, file=<that id>) for the source, then
models_save(name, code=<the whole edited source>, model_id=<same id>).

## Packages

- models_package_save(name, source, preview, exports, params={}, qa={},
  model_id="", tags=[]): saves one design as a package under new names
  <stem>.<revision>.<label>.<ext>, the revision being p<UTC time>-<8 hex>:
  source (the full editable text, Sculta code or a recipe as JSON, up to
  1 MiB), params and qa (JSON objects), preview (a workspace PNG) and
  exports (1 to 8 workspace files: .3mf .stl .step .stp .obj .glb .ply),
  64 MiB together, then a manifest that pins each file by sha256. Without
  model_id it makes a new model; with model_id it adds the package and
  replaces nothing. It counts only once the manifest and every file it
  lists read back exactly. It is off unless the server has both
  MANYFOLD_PACKAGE_SAVE_ENABLED=true and MANYFOLD_SAVE_ENABLED=true.
- models_package_verify(model_id, revision, manifest_sha256): reads the
  package's manifest by its exact name, checks its sha256, then reads every
  file it lists; VERIFIED only when all match. It only reads.

Example: models_package_save(name="Wall bracket", source="box(40, 20, 10)",
preview="bracket.png", exports=["bracket.3mf", "bracket.step"],
params={"width": 40}) and, with what it printed,
models_package_verify(model_id="12", revision="p20261216T120000Z-1a2b3c4d",
manifest_sha256="<64 hex>").

## Writes that may have happened

No tool here can stop someone else from writing to the same model at the
same time: a check before a write and the read-back after it do not make
the change atomic, so do not save while the model is being edited.

An unclear answer to a write (no answer, a 5xx, PENDING, UNKNOWN, NOT
VERIFIED) is never retried by the tools, and should not be retried by
hand: the write may have happened. Check first with the read-only call the
answer prints (models_verify, models_package_verify, models_preview
without file). A models_search that does not find a model just saved is
not proof that it is absent: it may not be listed yet. Search again later
by its exact name, and read any model found with models_get, before saving
a second copy.

## api_call (GET only)

The service is read only: api_call refuses POST, PUT, PATCH and DELETE.
It signs in with the `read` scope. MANYFOLD_SCOPE, set in older setups,
can only narrow that to `public`; write, upload and delete in it are
ignored. Only models_save and models_preview ask for `write upload`, each
call with a token of its own. Answers are JSON-LD; lists page with ?page=
and say the last page in view.last.

- GET /models?page=1                 add q=words, tag[]=name, collection=ID or creator=ID to narrow
- GET /models/{id}                   one model; its files are in hasPart
- GET /models/{id}/model_files/{file_id}        one file's details; contentUrl ends in its file name
- GET /creators      GET /creators/{id}
- GET /collections   GET /collections/{id}

A file's `name` is a display name (my-part.stl shows as "My Part"); the
file name is the end of its contentUrl.

The warehouse also has every model and file: see warehouse_tables("manyfold").
