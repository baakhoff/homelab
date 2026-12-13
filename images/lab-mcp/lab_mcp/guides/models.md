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
  reads: use it after a save or preview reported pending or UNKNOWN, before
  trying again.
- models_preview(model_id, file): adds one PNG from the workspace to that
  model as preview-<sha256 prefix>.png and reads it back. It never replaces
  a file, adds nothing when the same image is already there, and does not
  choose the picture Manyfold shows. Off unless MANYFOLD_SAVE_ENABLED=true.

To edit a saved design: models_get(model_id) for the newest revision's
source file id, models_get(model_id, file=<that id>) for the source, then
models_save(name, code=<the whole edited source>, model_id=<same id>).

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
