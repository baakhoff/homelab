"""models_package_save and models_package_verify against the fake Manyfold of test_models.py.

The fake follows Manyfold v0.154.1 (see test_models.py). Here it also drops a
file whose extension v0.154.1 does not index, as AddUploadedFileToModelJob
does (config/initializers/register_media_types.rb lists the indexed ones;
.json is not among them), and it can hold a file back, answer an attach with
a chosen status or break one raw path on purpose. Everything runs on loopback
and in a temporary workspace. All data is made up.

Run from images/lab-mcp:  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. uv run --no-project --python 3.13 --with-requirements requirements.txt --with pytest --with reportlab pytest -q -p no:cacheprovider tests/test_packages.py
"""

import asyncio
import base64
import io
import json
import os
import re
import threading
from http.server import ThreadingHTTPServer
from urllib.parse import quote, unquote, urlsplit

import pytest
from PIL import Image
from test_models import EXTERNAL, HOSTS, MESH, OLD, TYPES, Fake, Handler, display, kind, public_id, run, sha

from lab_mcp import core, models, packages, sculta, services

# A subset of what Manyfold v0.154.1 indexes; anything else is dropped by its import job.
INDEXED = {"txt", "md", "png", "jpg", "jpeg", "3mf", "stl", "step", "stp", "obj", "glb", "gltf", "ply", "blend", "svg"}
PACKAGE_REV = re.compile(r"p\d{8}T\d{6}Z-[0-9a-f]{8}")
CALL = re.compile(r'models_package_verify\(model_id="([^"]+)", revision="([^"]+)", manifest_sha256="([0-9a-f]{64})"\)')
STEM = "wall-bracket"
SRC = '{"recipe": [{"op": "box", "size": [40, 20, 3]}], "formats": ["step", "stl", "3mf"]}\n'  # synthetic
PARAMS = {"operation": "cad_export", "thickness_mm": 3, "formats": ["step", "stl", "3mf"]}
QA = {"watertight": True, "volume_mm3": 2400.0, "bbox_mm": [40, 20, 3], "note": "synthetic \u2013 test only"}
STL = b"synthetic binary stl".ljust(80, b" ") + (1).to_bytes(4, "little") + bytes(50)
STEP = b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"
THREE_MF = MESH + b"package"


def canonical(value) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode()


def png(width: int = 4, height: int = 3) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), (40, 90, 160)).save(out, "PNG")
    return out.getvalue()


SHOT = png()


class PackageFake(Fake):
    def __init__(self) -> None:
        super().__init__()
        self.ignored: list[str] = []
        self.held: set[str] = set()  # name endings attached only on release()
        self.waiting: list[tuple[str, dict]] = []
        self.answers: dict[str, int] = {}  # name ending -> status for an attach naming it
        self.faults: dict[str, int] = {}  # raw name ending -> status for GET and HEAD
        self.details: dict[str, int | dict] = {}  # file id -> status, or changes to its details (None drops a key)

    def attach(self, mid: str, upload: dict) -> str | None:
        name = upload["name"]
        if name.rsplit(".", 1)[-1].lower() not in INDEXED:
            self.ignored.append(name)  # AddUploadedFileToModelJob logs "Ignoring ..." and adds nothing
            return None
        if any(name.endswith(end) for end in self.held):
            self.waiting.append((mid, upload))
            return None
        return super().attach(mid, upload)

    def release(self) -> None:
        with self.lock:
            waiting, self.waiting, self.held = self.waiting, [], set()
            for mid, upload in waiting:
                Fake.attach(self, mid, upload)

    def stored(self, mid: str) -> dict[str, bytes]:
        return {f["filename"]: f["data"] for f in self.models[mid]["files"].values()}

    def uploaded(self) -> list[str]:
        """File names in the order their tus uploads were started."""
        return [
            base64.b64decode(e["headers"]["upload-metadata"].split(" ", 1)[1]).decode()
            for e in self.log if e["method"] == "POST" and e["path"] == "/upload"
        ]

    def writes(self) -> list[dict]:
        return [e for e in self.log if e["method"] not in ("GET", "HEAD")]

    def attaches(self, mid: str) -> list[list[str]]:
        """The file names of each attach request to the model, in order."""
        return [
            [f["name"] for f in json.loads(e["body"])["files"]]
            for e in self.log if e["method"] == "POST" and e["path"] == f"/models/{mid}/model_files"
        ]


class PackageHandler(Handler):
    def files(self, body: bytes) -> list[dict] | None:
        listed = super().files(body)
        fake: PackageFake = self.server.fake
        if listed and fake.answers:
            fake.attach_status = next(
                (status for end, status in fake.answers.items() if any(f["name"].endswith(end) for f in listed)), 0,
            )
        return listed

    def logged(self, fake: "PackageFake", method: str, path: str) -> None:
        scopes = fake.tokens.get(self.headers.get("Authorization", "").removeprefix("Bearer "))
        fake.log.append({"method": method, "path": path, "query": {}, "scopes": scopes, "body": b"", "headers": {}})

    def route(self, method: str) -> None:
        fake: PackageFake = self.server.fake
        path = urlsplit(self.path).path
        parts = path.strip("/").split("/")
        if method == "GET" and len(parts) == 4 and parts[0] == "models" and parts[2] == "model_files" and parts[3] in fake.details:
            with fake.lock:
                self.logged(fake, method, path)
                change, stored = fake.details[parts[3]], fake.models[parts[1]]["files"][parts[3]]
            if isinstance(change, int):
                return self.reply(change, b"<html>broken</html>", "text/html")
            mid, fid = parts[1], parts[3]
            detail = {
                "@id": f"{EXTERNAL}/models/{mid}/model_files/{fid}", "@type": "3DModel",
                "name": display(stored["filename"]), "isPartOf": {"@id": f"{EXTERNAL}/models/{mid}", "@type": "3DModel"},
                "contentUrl": f"{EXTERNAL}/models/{mid}/raw/{quote(stored['filename'], safe='/')}",
                "encodingFormat": kind(stored["filename"]), "contentSize": len(stored["data"]),
            }
            for key, value in change.items():
                if value is None:
                    detail.pop(key, None)
                else:
                    detail[key] = value
            return self.json(200, detail)
        fault = next((s for end, s in fake.faults.items() if "/raw/" in path and unquote(path).endswith(end)), None)
        if fault is None or method not in ("GET", "HEAD"):
            return super().route(method)
        with fake.lock:
            self.logged(fake, method, path)
        self.reply(fault, b"<html>broken</html>", "text/html")


@pytest.fixture
def manyfold(tmp_path, monkeypatch):
    fake = PackageFake()
    server = ThreadingHTTPServer(("127.0.0.1", 0), PackageHandler)
    server.fake = fake
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    fake.url = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setenv("MODELS_URL", fake.url)
    monkeypatch.setenv("MANYFOLD_CLIENT_ID", "i")
    monkeypatch.setenv("MANYFOLD_CLIENT_SECRET", "s")
    for name in ("MANYFOLD_SAVE_ENABLED", "MANYFOLD_PACKAGE_SAVE_ENABLED", "MANYFOLD_SCOPE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(services, "_manyfold", None)
    monkeypatch.setattr(core, "WORK", tmp_path)
    monkeypatch.setattr(models, "SAVE_WAIT_SECONDS", 3.0)
    monkeypatch.setattr(models, "SAVE_POLL_SECONDS", 0.05)
    monkeypatch.setitem(TYPES, "step", "model/step")
    HOSTS.clear()
    yield fake
    server.shutdown()
    server.server_close()
    assert set(HOSTS) <= {"127.0.0.1"}


@pytest.fixture
def packaging(monkeypatch):
    monkeypatch.setenv("MANYFOLD_SAVE_ENABLED", "true")
    monkeypatch.setenv("MANYFOLD_PACKAGE_SAVE_ENABLED", "true")


@pytest.fixture
def workspace(tmp_path):
    files = {"shot.png": SHOT, "bracket.stl": STL, "bracket.step": STEP, "bracket.3mf": THREE_MF}
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    return tmp_path


def save(**changes) -> str:
    args = {
        "name": "Wall bracket", "source": SRC, "preview": "shot.png",
        "exports": ["bracket.stl", "bracket.step", "bracket.3mf"], "params": PARAMS, "qa": QA,
    }
    args.update(changes)
    return run(lambda: packages.models_package_save(**args))


def refused(**changes) -> str:
    with pytest.raises(core.ToolError) as caught:
        save(**changes)
    return str(caught.value)


def verify(model_id: str, revision: str, manifest_sha256: str) -> str:
    return run(lambda: packages.models_package_verify(model_id, revision, manifest_sha256))


def call_in(text: str) -> tuple[str, str, str]:
    found = CALL.search(text)
    assert found, text
    return found.groups()


def content(rev: str, stem: str = STEM) -> dict[str, tuple[str, bytes]]:
    """Every content file of a package as save() makes it: name -> (role, bytes)."""
    return {
        f"{stem}.{rev}.source.txt": ("source", SRC.encode()),
        f"{stem}.{rev}.params.txt": ("params", canonical(PARAMS)),
        f"{stem}.{rev}.qa.txt": ("qa", canonical(QA)),
        f"{stem}.{rev}.preview.png": ("preview", SHOT),
        f"{stem}.{rev}.bracket.stl": ("export", STL),
        f"{stem}.{rev}.bracket.step": ("export", STEP),
        f"{stem}.{rev}.bracket.3mf": ("export", THREE_MF),
    }


def forge(fake: PackageFake, mid: str, rev: str, change=None, dump=canonical) -> str:
    """Write a package into the fake directly, as the module documents it; the manifest's sha256 back."""
    files = []
    for name, (role, data) in content(rev).items():
        fake.store(mid, name, data)
        files.append({"role": role, "name": name, "bytes": len(data), "sha256": sha(data)})
    manifest = {
        "format": "lab-mcp.package/1", "model": mid, "revision": rev, "name": "Wall bracket", "stem": STEM,
        "units": "mm", "files": files,
    }
    if change:
        change(manifest)
    body = dump(manifest)
    fake.store(mid, f"{STEM}.{rev}.manifest.txt", body)
    return sha(body)


REV = "p20261216T090000Z-0a1b2c3d"


# --- the module ----------------------------------------------------------------------


def test_the_two_tools_are_exported_for_registration():
    assert [fn.__name__ for fn in packages.PACKAGE_TOOLS] == ["models_package_save", "models_package_verify"]
    assert all(asyncio.iscoroutinefunction(fn) and fn.__doc__ for fn in packages.PACKAGE_TOOLS)
    assert "MANYFOLD_PACKAGE_SAVE_ENABLED=true" in packages.models_package_save.__doc__
    # Checks before writing cannot exclude another writer; both docstrings say so.
    assert "another writer" in packages.__doc__ and "another writer" in packages.models_package_save.__doc__
    assert [fn.__name__ for fn in models.MODEL_TOOLS] == ["models_search", "models_get", "models_save"]


# --- the switches ----------------------------------------------------------------------


@pytest.mark.parametrize("switches", [
    {},
    {"MANYFOLD_SAVE_ENABLED": "true"},
    {"MANYFOLD_PACKAGE_SAVE_ENABLED": "true"},
    {"MANYFOLD_SAVE_ENABLED": "true", "MANYFOLD_PACKAGE_SAVE_ENABLED": "yes"},
], ids=["none", "save-only", "package-only", "not-true"])
def test_saving_is_off_unless_both_switches_are_true(manyfold, workspace, monkeypatch, switches):
    for name, value in switches.items():
        monkeypatch.setenv(name, value)
    message = refused()
    assert "MANYFOLD_PACKAGE_SAVE_ENABLED=true" in message and "Nothing was saved" in message
    assert manyfold.log == [] and manyfold.token_requests == [] and manyfold.models == {}


def test_a_busy_server_saves_nothing(manyfold, workspace, packaging):
    assert sculta._HEAVY.acquire(blocking=False)
    try:
        assert "busy" in refused()
    finally:
        sculta._HEAVY.release()
    assert manyfold.log == []


# --- saving ------------------------------------------------------------------------------


def test_a_new_model_gets_one_package_whose_manifest_is_written_last(manyfold, workspace, packaging):
    out = save(tags=["bracket"])
    rev = PACKAGE_REV.search(out)[0]
    (mid,) = manyfold.models
    stored = manyfold.stored(mid)
    expected = content(rev)
    manifest_name = f"{STEM}.{rev}.manifest.txt"
    assert set(stored) == set(expected) | {manifest_name}
    assert all(stored[name] == data for name, (_, data) in expected.items())
    manifest = json.loads(stored[manifest_name])
    assert stored[manifest_name] == canonical(manifest)
    assert {key: manifest[key] for key in ("format", "model", "revision", "name", "stem", "units")} == {
        "format": "lab-mcp.package/1", "model": mid, "revision": rev, "name": "Wall bracket", "stem": STEM, "units": "mm",
    }
    assert sorted((e["role"], e["name"], e["bytes"], e["sha256"]) for e in manifest["files"]) == sorted(
        (role, name, len(data), sha(data)) for name, (role, data) in expected.items()
    )
    assert out.startswith(f"Saved package {rev} as a new model 'Wall bracket' [id {mid}].")
    assert call_in(out) == (mid, rev, sha(stored[manifest_name]))
    assert manyfold.models[mid]["tags"] == ["bracket"]
    # Only names Manyfold indexes: nothing was dropped on the way in.
    assert manyfold.ignored == [] and {name.rsplit(".", 1)[1] for name in stored} <= INDEXED
    # The manifest was uploaded last, after every content file had been read back.
    uploads = manyfold.uploaded()
    assert uploads[-1] == manifest_name and sorted(uploads[:-1]) == sorted(expected)
    started = [i for i, e in enumerate(manyfold.log) if e["method"] == "POST" and e["path"] == "/upload"][-1]
    read_before = {unquote(e["path"].split("/raw/", 1)[1]) for e in manyfold.log[:started] if e["method"] == "GET" and "/raw/" in e["path"]}
    assert read_before == set(expected)
    # Writes used the write token, reads the read token; nothing was replaced or deleted.
    assert manyfold.token_requests == ["read", "write upload"]
    assert all(e["scopes"] == {"write", "upload"} for e in manyfold.log if e["method"] in ("POST", "PATCH"))
    assert all(e["scopes"] == {"read"} for e in manyfold.log if e["method"] in ("GET", "HEAD"))
    assert not manyfold.requests("DELETE") and not manyfold.requests("PUT")
    assert len([e for e in manyfold.log if e["method"] == "POST" and e["path"] == "/models"]) == 1
    # Content files went in with the new model; the manifest alone was attached afterwards.
    attaches = [e for e in manyfold.log if e["method"] == "POST" and e["path"] == f"/models/{mid}/model_files"]
    assert [[f["name"] for f in json.loads(e["body"])["files"]] for e in attaches] == [[manifest_name]]
    assert verify(*call_in(out)).startswith(f"VERIFIED: package {rev} of model 'Wall bracket' [id {mid}]")


def test_an_existing_model_keeps_its_files_and_gains_packages_side_by_side(manyfold, workspace, packaging):
    old = [(f"bracket.{OLD}.sculta.txt", b"// synthetic\n"), ("photo.png", SHOT)]
    mid = manyfold.add_model("Wall bracket", files=old)
    before = {fid: dict(f) for fid, f in manyfold.models[mid]["files"].items()}
    first, second = save(model_id=mid), save(model_id=mid, exports=["bracket.stl"])
    assert "added to the existing model 'Wall bracket'" in first
    rev1, rev2 = PACKAGE_REV.search(first)[0], PACKAGE_REV.search(second)[0]
    assert rev1 != rev2
    files = manyfold.models[mid]["files"]
    assert all(files[fid] == f for fid, f in before.items())
    assert len(files) == len(old) + 8 + 6
    assert len(manyfold.requests("HEAD")) == 8 + 6  # every new name checked free before writing
    assert not [e for e in manyfold.log if e["method"] == "POST" and e["path"] == "/models"]
    for out in (first, second):
        assert verify(*call_in(out)).startswith("VERIFIED: ")


INPUT_CASES = {
    "json-export": ({"exports": ["notes.json"]}, {"notes.json": b"{}"}, "exports must be"),
    "blend-export": ({"exports": ["scene.blend"]}, {"scene.blend": b"BLENDER"}, "exports must be"),
    "gltf-export": ({"exports": ["scene.gltf"]}, {"scene.gltf": b"{}"}, "exports must be"),
    "not-a-3mf": ({"exports": ["fake.3mf"]}, {"fake.3mf": b"not a zip"}, "does not look like a .3mf"),
    "not-a-step": ({"exports": ["fake.step"]}, {"fake.step": b"solid x"}, "does not look like a .step"),
    "twice": ({"exports": ["bracket.stl", "bracket.stl"]}, {}, "more than once"),
    "same-name": ({"exports": ["bracket.stl", "bracket_.stl"]}, {"bracket_.stl": STL}, "same name"),
    "none": ({"exports": []}, {}, "1 to 8"),
    "too-many": ({"exports": [f"p{i}.stl" for i in range(9)]}, {f"p{i}.stl": STL for i in range(9)}, "1 to 8"),
    "folder": ({"exports": ["sub/bracket.stl"]}, {}, "plain name"),
    "missing": ({"exports": ["missing.stl"]}, {}, "no file named"),
    "empty": ({"exports": ["empty.stl"]}, {"empty.stl": b""}, "is empty"),
    "jpeg-preview": ({"preview": "shot.jpg"}, {"shot.jpg": b"\xff\xd8\xff"}, "preview"),
    "broken-preview": ({"preview": "bad.png"}, {"bad.png": b"\x89PNG\r\n\x1a\nbroken"}, "not a valid PNG"),
    "params-text": ({"params": "thickness=3"}, {}, "params must be a JSON object"),
    "params-nan": ({"params": {"x": float("nan")}}, {}, "finite"),
    "qa-large": ({"qa": {"blob": "x" * 300_000}}, {}, "qa is larger"),
    "blank-source": ({"source": "   "}, {}, "source must be"),
    "no-name": ({"name": ""}, {}, "name must be"),
    "bad-model": ({"model_id": "../x"}, {}, "model_id must be"),
    "tags-on-existing": ({"model_id": "bcdfghjklmnp", "tags": ["x"]}, {}, "tags can only"),
}


@pytest.mark.parametrize("case", INPUT_CASES, ids=list(INPUT_CASES))
def test_inputs_are_checked_before_anything_is_sent(manyfold, workspace, packaging, case):
    changes, extra, expected = INPUT_CASES[case]
    for name, data in extra.items():
        (workspace / name).write_bytes(data)
    assert expected in refused(**changes)
    assert manyfold.log == [] and manyfold.token_requests == [] and manyfold.models == {}


def test_exports_are_read_within_the_package_budget(manyfold, workspace, packaging, monkeypatch):
    room = len(SRC) + len(canonical(PARAMS)) + len(canonical(QA)) + len(STL) + 10
    monkeypatch.setattr(packages, "MAX_PACKAGE_BYTES", room)
    assert "still free in the package" in refused(exports=["bracket.stl", "bracket.step"])
    assert manyfold.log == [] and manyfold.token_requests == []


def test_a_linked_export_is_refused(manyfold, workspace, packaging):
    os.symlink(workspace / "bracket.stl", workspace / "link.stl")
    assert "regular file" in refused(exports=["link.stl"])
    assert manyfold.log == []


def test_a_model_too_large_to_verify_exactly_is_refused_before_writing(manyfold, workspace, packaging):
    mid = manyfold.add_model("Crowded", files=[(f"part-{i}.stl", STL) for i in range(45)])
    assert "more than the 50 files" in refused(model_id=mid)
    assert manyfold.uploaded() == [] and manyfold.token_requests == ["read"]


def test_a_taken_name_is_refused_before_writing(manyfold, workspace, packaging, monkeypatch):
    monkeypatch.setattr(packages, "_package_tag", lambda: REV)
    mid = manyfold.add_model("Wall bracket", files=[(f"{STEM}.{REV}.manifest.txt", b"someone else's\n")])
    assert "already has a file named" in refused(model_id=mid)
    assert manyfold.uploaded() == [] and manyfold.stored(mid) == {f"{STEM}.{REV}.manifest.txt": b"someone else's\n"}


TAKEN = {
    # Listed with its exact name, but its bytes are gone: a raw HEAD answers 404, yet the attach would replace it.
    "bytes-missing": (f"{STEM}.{REV}.qa.txt", {".qa.txt": 404}),
    "other-case": (f"{STEM.upper()}.{REV}.QA.TXT", {}),
    "compatibility-form": (f"{STEM}.{REV}.\uff51\uff41.txt", {}),  # fullwidth "qa"
    "route-alias": (f"{STEM}.{REV}.qa", {}),  # what get_file tries for .../qa.txt split as filename + format
    "route-taken-over": (f"{STEM}.{REV}.qa.txt.bak", {}),  # its own raw route could reach the new file
}


@pytest.mark.parametrize("case", TAKEN, ids=list(TAKEN))
def test_a_listed_name_a_new_file_would_replace_or_shadow_stops_the_save_before_uploading(
    manyfold, workspace, packaging, monkeypatch, case,
):
    name, faults = TAKEN[case]
    monkeypatch.setattr(packages, "_package_tag", lambda: REV)
    original = b"someone else's bytes\n"
    mid = manyfold.add_model("Wall bracket", files=[(name, original), ("photo.png", SHOT)])
    manyfold.faults.update(faults)
    message = refused(model_id=mid)
    assert message.startswith("NOT SAVED:") and "already has a file named" in message and repr(name) in message
    assert "Nothing was uploaded" in message
    assert manyfold.uploaded() == [] and manyfold.writes() == [] and manyfold.token_requests == ["read"]
    assert not manyfold.requests("HEAD")  # settled by the model-bound file list, not by raw HEAD answers
    assert manyfold.stored(mid) == {name: original, "photo.png": SHOT}


DETAILS = {
    "unavailable": 404,
    "broken": 500,
    "other-type": {"encodingFormat": "model/x-other"},
    "other-name": {"name": "Something Else"},
    "other-model": {"isPartOf": {"@id": f"{EXTERNAL}/models/bcdfghjklmnp", "@type": "3DModel"}},
    "no-model": {"isPartOf": None},
    "no-content-url": {"contentUrl": None},
    "foreign-content-url": {"contentUrl": f"{EXTERNAL}/models/bcdfghjklmnp/raw/notes.txt"},
}


@pytest.mark.parametrize("case", DETAILS, ids=list(DETAILS))
def test_incomplete_or_mismatched_file_details_stop_the_save_before_uploading(manyfold, workspace, packaging, case):
    mid = manyfold.add_model("Wall bracket", files=[("photo.png", SHOT), ("notes.txt", b"synthetic\n")])
    manyfold.details[manyfold.file_id(mid, "notes.txt")] = DETAILS[case]
    message = refused(model_id=mid)
    assert message.startswith("NOT SAVED:") and "Nothing was uploaded" in message
    assert manyfold.uploaded() == [] and manyfold.writes() == [] and manyfold.token_requests == ["read"]
    assert manyfold.stored(mid) == {"photo.png": SHOT, "notes.txt": b"synthetic\n"}


def test_two_listed_files_with_one_name_stop_the_save_before_uploading(manyfold, workspace, packaging):
    mid = manyfold.add_model("Wall bracket", files=[("notes.txt", b"one\n")])
    manyfold.models[mid]["files"][public_id()] = {"filename": "notes.txt", "data": b"two\n"}
    message = refused(model_id=mid)
    assert message.startswith("NOT SAVED:") and "more than one file" in message and "Nothing was uploaded" in message
    assert manyfold.uploaded() == [] and manyfold.writes() == []


def test_a_malformed_file_list_stops_the_save_before_uploading(manyfold, workspace, packaging, monkeypatch):
    mid = manyfold.add_model("Wall bracket", files=[("notes.txt", b"one\n")])
    monkeypatch.setattr(models, "_model_parts", lambda *_: (_ for _ in ()).throw(core.ToolError("hasPart is malformed")))
    message = refused(model_id=mid)
    assert "hasPart is malformed" in message and "Nothing was uploaded" in message
    assert manyfold.uploaded() == [] and manyfold.writes() == []


def test_a_refused_upload_adds_nothing(manyfold, workspace, packaging):
    manyfold.patch_status = 500
    message = refused()
    assert message.startswith("NOT SAVED:") and "Nothing was added" in message
    assert manyfold.models == {} and not [e for e in manyfold.log if e["path"] == "/models"]


def test_a_refused_new_model_is_not_sent_again_and_claims_nothing_beyond_the_answer(manyfold, workspace, packaging):
    manyfold.create_status = 422
    message = refused()
    assert message.startswith("NOT SAVED:") and "HTTP 422" in message and "not sent again" in message
    assert "Nothing was added" not in message and "save again" not in message.lower()
    assert [e["path"] for e in manyfold.writes() if not e["path"].startswith("/upload")] == ["/models"]
    assert not any(name.endswith(".manifest.txt") for name in manyfold.uploaded())


def test_a_refused_attach_to_an_existing_model_is_not_sent_again(manyfold, workspace, packaging):
    mid = manyfold.add_model("Wall bracket", files=[("photo.png", SHOT)])
    manyfold.attach_status = 403
    message = refused(model_id=mid)
    assert message.startswith("NOT SAVED:") and "HTTP 403" in message and "not sent again" in message
    assert "Nothing was added" not in message and "save again" not in message.lower()
    assert len(manyfold.attaches(mid)) == 1
    assert not any(name.endswith(".manifest.txt") for name in manyfold.uploaded())
    assert manyfold.stored(mid) == {"photo.png": SHOT}


def test_a_model_created_despite_an_error_answer_is_not_retried_and_no_new_save_is_advised(manyfold, workspace, packaging):
    manyfold.create_status = 500  # the fake still creates the model and queues its files, as Manyfold can
    message = refused()
    assert message.startswith("UNKNOWN:") and "not repeated" in message and "no manifest" in message
    # A search that misses the model is not taken as proof that it was not made.
    assert "does not find" in message and "save again" not in message.lower()
    rev = PACKAGE_REV.search(message)[0]
    writes = manyfold.writes()
    assert [e["path"] for e in writes if e["path"] == "/models"] == ["/models"]
    assert writes[-1]["path"] == "/models"  # nothing was written after the unclear answer
    assert not any(e["path"].endswith("/model_files") for e in writes)
    assert sorted(manyfold.uploaded()) == sorted(content(rev))  # the manifest was never uploaded
    manyfold.run_jobs()
    (mid,) = manyfold.models
    assert set(manyfold.stored(mid)) == set(content(rev))  # the model exists after all, without a manifest
    report = verify(mid, rev, "0" * 64)
    assert report.startswith("NOT VERIFIED:") and "manifest: absent" in report
    assert report.count("no manifest lists it") == len(content(rev))


def test_content_that_reads_back_different_gets_no_manifest(manyfold, workspace, packaging):
    manyfold.corrupt.add(".preview.png")
    message = refused()
    assert message.startswith("NOT SAVED:") and "MISMATCH" in message and "manifest was not uploaded" in message
    assert "save again" not in message.lower()
    assert not any(name.endswith(".manifest.txt") for name in manyfold.uploaded())
    (mid,) = manyfold.models
    assert manyfold.attaches(mid) == []  # created with its files once; nothing attached afterwards
    rev = PACKAGE_REV.search(message)[0]
    later = verify(mid, rev, "0" * 64)
    assert later.startswith("NOT VERIFIED:") and "manifest: absent" in later and "no manifest lists it" in later


def test_a_content_file_that_never_arrives_gets_no_manifest(manyfold, workspace, packaging, monkeypatch):
    monkeypatch.setattr(models, "SAVE_WAIT_SECONDS", 0.5)
    mid = manyfold.add_model("Wall bracket")
    manyfold.never.add(".bracket.step")
    message = refused(model_id=mid)
    assert message.startswith("NOT SAVED:") and "pending" in message and "6 of 7 files" in message
    assert "save again" not in message.lower() and "may still arrive" in message
    assert not any(name.endswith(".manifest.txt") for name in manyfold.uploaded())
    assert len(manyfold.attaches(mid)) == 1  # one attach, never repeated


def test_a_late_manifest_is_pending_and_verifies_once_it_arrives(manyfold, workspace, packaging, monkeypatch):
    monkeypatch.setattr(models, "SAVE_WAIT_SECONDS", 0.5)
    manyfold.held.add(".manifest.txt")
    message = refused()
    assert message.startswith("PENDING:") and "it was not sent again" in message and "save again" not in message.lower()
    mid, rev, digest = call_in(message)
    assert manyfold.attaches(mid) == [[f"{STEM}.{rev}.manifest.txt"]]  # attached once, not repeated
    assert verify(mid, rev, digest).startswith("NOT VERIFIED:")
    manyfold.release()
    assert verify(mid, rev, digest).startswith(f"VERIFIED: package {rev}")


def test_unclear_attach_answers_are_settled_by_reading_back(manyfold, workspace, packaging):
    mid = manyfold.add_model("Wall bracket")
    manyfold.answers = {"": 502}
    out = save(model_id=mid)
    assert out.startswith("Saved package") and "only reading back tells" in out
    rev = PACKAGE_REV.search(out)[0]
    # Each attach was sent once, whatever it answered.
    assert manyfold.attaches(mid) == [list(content(rev)), [f"{STEM}.{rev}.manifest.txt"]]
    assert len(manyfold.uploaded()) == len(content(rev)) + 1
    assert verify(*call_in(out)).startswith("VERIFIED: ")


def test_a_refused_manifest_points_to_a_read_only_check_not_a_new_save(manyfold, workspace, packaging):
    mid = manyfold.add_model("Wall bracket")
    manyfold.answers = {".manifest.txt": 422}
    message = refused(model_id=mid)
    assert message.startswith("NOT SAVED:") and "refused to add its manifest" in message
    assert "save again" not in message.lower()
    found, rev, digest = call_in(message)
    assert found == mid and set(manyfold.stored(mid)) == set(content(rev))
    assert manyfold.attaches(mid) == [list(content(rev)), [f"{STEM}.{rev}.manifest.txt"]]
    report = verify(mid, rev, digest)
    assert report.startswith("NOT VERIFIED:") and "manifest: absent" in report


def test_a_manifest_that_reads_back_different_is_not_retried(manyfold, workspace, packaging):
    mid = manyfold.add_model("Wall bracket")
    manyfold.corrupt.add(".manifest.txt")
    message = refused(model_id=mid)
    assert message.startswith("NOT SAVED:") and "different bytes for its manifest" in message
    assert "save again" not in message.lower()
    _, rev, digest = call_in(message)
    assert len(manyfold.attaches(mid)) == 2 and manyfold.uploaded().count(f"{STEM}.{rev}.manifest.txt") == 1
    assert "MISMATCH" in verify(mid, rev, digest)


def test_a_final_check_that_cannot_read_the_model_is_not_verified(manyfold, workspace, packaging, monkeypatch):
    real = models._existing_model

    async def failing_after_the_manifest(model_id):
        if any(e["method"] == "GET" and e["path"].endswith(".manifest.txt") for e in manyfold.log):
            raise core.ToolError("Manyfold did not answer the model: no answer in time")
        return await real(model_id)

    monkeypatch.setattr(models, "_existing_model", failing_after_the_manifest)
    message = refused()
    assert message.startswith("NOT VERIFIED:") and "could not read the model" in message
    assert "save again" not in message.lower() and "saving again" not in message.lower()
    mid, rev, digest = call_in(message)
    assert manyfold.attaches(mid) == [[f"{STEM}.{rev}.manifest.txt"]]
    monkeypatch.setattr(models, "_existing_model", real)
    assert verify(mid, rev, digest).startswith(f"VERIFIED: package {rev}")


# --- verifying -----------------------------------------------------------------------------


def test_verify_reads_only_and_needs_no_switch(manyfold, workspace, packaging, monkeypatch):
    out = save()
    for name in ("MANYFOLD_SAVE_ENABLED", "MANYFOLD_PACKAGE_SAVE_ENABLED"):
        monkeypatch.delenv(name)
    manyfold.log.clear()
    manyfold.token_requests.clear()
    services._manyfold = None
    report = verify(*call_in(out))
    assert report.startswith("VERIFIED: ") and report.count(": match, ") == 8
    assert manyfold.token_requests == ["read"]
    assert all(e["method"] in ("GET", "HEAD") and e["scopes"] == {"read"} for e in manyfold.log)


def test_a_forged_package_in_the_documented_format_verifies(manyfold):
    mid = manyfold.add_model("Wall bracket")
    assert verify(mid, REV, forge(manyfold, mid, REV)).startswith(f"VERIFIED: package {REV}")


def test_a_wrong_manifest_digest_stops_before_reading_the_files(manyfold):
    mid = manyfold.add_model("Wall bracket")
    forge(manyfold, mid, REV)
    report = verify(mid, REV, "2" * 64)
    assert report.startswith("NOT VERIFIED:") and "manifest" in report and "MISMATCH" in report
    reads = {unquote(e["path"].split("/raw/", 1)[1]) for e in manyfold.log if "/raw/" in e["path"]}
    assert reads == {f"{STEM}.{REV}.manifest.txt"}


@pytest.mark.parametrize("replacement,state", [(STL[:-1] + b"!", "MISMATCH"), (STL + b"more", "more bytes than")])
def test_a_listed_file_replaced_later_is_caught(manyfold, replacement, state):
    mid = manyfold.add_model("Wall bracket")
    digest = forge(manyfold, mid, REV)
    manyfold.store(mid, f"{STEM}.{REV}.bracket.stl", replacement)
    report = verify(mid, REV, digest)
    assert report.startswith("NOT VERIFIED:") and state in report


def test_an_unlisted_file_of_the_revision_is_not_verified(manyfold):
    mid = manyfold.add_model("Wall bracket")
    digest = forge(manyfold, mid, REV)
    manyfold.store(mid, f"{STEM}.{REV}.extra.stl", STL)
    report = verify(mid, REV, digest)
    assert report.startswith("NOT VERIFIED:") and "does not list" in report


def test_a_copy_in_another_model_is_not_verified(manyfold):
    mid = manyfold.add_model("Wall bracket")
    digest = forge(manyfold, mid, REV)
    other = manyfold.add_model("Copy", files=list(manyfold.stored(mid).items()))
    report = verify(other, REV, digest)
    assert report.startswith("NOT VERIFIED:") and f"model {mid}" in report


def test_a_missing_listed_file_is_absent(manyfold):
    mid = manyfold.add_model("Wall bracket")
    digest = forge(manyfold, mid, REV)
    fid = manyfold.file_id(mid, f"{STEM}.{REV}.qa.txt")
    del manyfold.models[mid]["files"][fid]
    report = verify(mid, REV, digest)
    assert report.startswith("NOT VERIFIED:") and f"qa {STEM}.{REV}.qa.txt: absent" in report


FORGERIES = {
    "spaced": (None, lambda m: (json.dumps(m, indent=2) + "\n").encode()),
    "other-revision": (lambda m: m.update(revision="p20261216T090001Z-0a1b2c3d"), canonical),
    "extra-key": (lambda m: m.update(note="x"), canonical),
    "other-format": (lambda m: m.update(format="lab-mcp.package/2"), canonical),
    "foreign-file": (lambda m: m["files"].append({"role": "export", "name": "photo.stl", "bytes": 1, "sha256": "3" * 64}), canonical),
    "text-export": (lambda m: m["files"][4].update(name=f"{STEM}.{REV}.bracket.txt"), canonical),
    "two-sources": (lambda m: m["files"][1].update(role="source"), canonical),
    "no-exports": (lambda m: m.update(files=m["files"][:4]), canonical),
    "bool-size": (lambda m: m["files"][0].update(bytes=True), canonical),
}


@pytest.mark.parametrize("forgery", FORGERIES, ids=list(FORGERIES))
def test_a_manifest_outside_the_format_is_not_verified(manyfold, forgery):
    change, dump = FORGERIES[forgery]
    mid = manyfold.add_model("Wall bracket")
    report = verify(mid, REV, forge(manyfold, mid, REV, change, dump))
    assert report.startswith("NOT VERIFIED:") and "not a valid package manifest" in report


def test_an_unreadable_manifest_is_neither_confirmed_nor_ruled_out(manyfold):
    mid = manyfold.add_model("Wall bracket")
    digest = forge(manyfold, mid, REV)
    manyfold.faults[".manifest.txt"] = 500
    report = verify(mid, REV, digest)
    assert report.startswith("NOT VERIFIED:") and "unreadable" in report and "HTTP 500" in report


def test_a_model_with_too_many_files_is_unconfirmed(manyfold):
    mid = manyfold.add_model("Crowded", files=[(f"part-{i}.stl", STL) for i in range(50)])
    report = verify(mid, REV, forge(manyfold, mid, REV))
    assert report.startswith("NOT VERIFIED:") and "unconfirmed" in report and "too many files" in report


def test_two_manifests_for_one_revision_are_ambiguous(manyfold):
    mid = manyfold.add_model("Wall bracket")
    digest = forge(manyfold, mid, REV)
    manyfold.store(mid, f"other.{REV}.manifest.txt", b"{}\n")
    report = verify(mid, REV, digest)
    assert report.startswith("NOT VERIFIED:") and "more than one manifest" in report


@pytest.mark.parametrize("args,expected", [
    (("bcdfghjklmnp", OLD, "0" * 64), "package revision"),
    (("bcdfghjklmnp", REV, "xyz"), "manifest_sha256"),
    (("../x", REV, "0" * 64), "model_id"),
])
def test_verify_checks_its_arguments_before_reading(manyfold, args, expected):
    with pytest.raises(core.ToolError, match=expected):
        verify(*args)
    assert manyfold.log == [] and manyfold.token_requests == []


def test_verify_accepts_a_revision_in_any_case(manyfold):
    mid = manyfold.add_model("Wall bracket")
    digest = forge(manyfold, mid, REV)
    assert verify(mid, REV.lower(), digest.upper()).startswith(f"VERIFIED: package {REV}")
