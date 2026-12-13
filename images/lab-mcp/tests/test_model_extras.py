"""models_verify and models_preview against the fake Manyfold of test_models.py.

The fake follows Manyfold v0.154.1 (see test_models.py); here it can also
break one path on purpose (an error status or a cut-off answer), so that
unreadable files are told apart from absent ones. Everything runs on
loopback and in a temporary workspace. All data is made up.

Run from images/lab-mcp:  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. uv run --no-project --python 3.13 --with-requirements requirements.txt --with pytest --with reportlab pytest -q -p no:cacheprovider tests/test_model_extras.py
"""

import io
import json
import os
import sys
import threading
from collections.abc import Callable
from http.server import ThreadingHTTPServer
from typing import cast
from urllib.parse import unquote, urlsplit

import pytest
from PIL import Image
from test_models import (  # noqa: F401  (sculta and saving are fixtures)
    API, EXTERNAL, HOSTS, MESH, NEWER, OLD, PNG, REV, SOURCE, TYPES, Fake, Handler, outputs, run, saving, sculta, sha,
)

from lab_mcp import core, models, services

WRITES = ("POST", "PUT", "PATCH", "DELETE")


class CoverFake(Fake):
    def __init__(self):
        super().__init__()
        self.faults: dict[str, int | str] = {}
        self.model_answers: dict[str, Callable[[dict], object]] = {}
        self.after_attach_status = 0
        self.after_attach_location: str | None = None
        self.covers: dict[str, str] = {}
        self.cover_after_attach: str | None = None
        self.cover_after_put: str | None = None
        self.bad_replacement = False
        self.replace_status = 200
        self.refuse_selection = False
        self.selection_status = 200
        self.bytes_after_selection: bytes | None = None
        self.raw_filename_aliases = False


class Server(ThreadingHTTPServer):
    daemon_threads = True
    fake: CoverFake

    def handle_error(self, request, client_address) -> None:
        if not isinstance(sys.exc_info()[1], ConnectionError):  # a client that hung up is expected here
            super().handle_error(request, client_address)


class Faulty(Handler):
    """The fake Manyfold, plus one broken answer per path suffix in fake.faults:
    an HTTP status, or "short" for an answer cut off before its declared length."""

    @property
    def fake(self) -> CoverFake:
        return cast(Server, self.server).fake

    def json(self, status, data, headers=None):
        path = urlsplit(self.path).path
        fake = self.fake
        if self.command == "GET" and status == 200 and "hasPart" in data:
            mid = path.split("/")[-1]
            if fid := fake.covers.get(mid):
                data["preview_file"] = {"@id": f"{EXTERNAL}/models/{mid}/model_files/{fid}", "@type": "3DModel"}
        change = fake.model_answers.get(path)
        if self.command == "GET" and status == 200 and change is not None:
            change(data)
        return super().json(status, data, headers)

    def reply(self, status, body=b"", kind="application/vnd.manyfold.v0+json", headers=None):
        fake = self.fake
        if self.command == "POST" and self.path.endswith("/model_files") and status == 201:
            if fake.cover_after_attach is not None:
                fake.covers[self.path.split("/")[2]] = fake.cover_after_attach
            status = fake.after_attach_status or status
            if fake.after_attach_location is not None:
                headers = {"Location": fake.after_attach_location}
        return super().reply(status, body, kind, headers)

    def handle_one(self, fake: Fake, method):
        assert isinstance(fake, CoverFake)
        path = urlsplit(self.path).path
        parts = path.strip("/").split("/")
        if parts[0] != "models" or len(parts) < 2 or parts[1] not in fake.models:
            return super().handle_one(fake, method)
        mid = parts[1]
        scopes = fake.tokens.get(self.headers.get("Authorization", "").removeprefix("Bearer "))
        if fake.raw_filename_aliases and method == "GET" and len(parts) >= 4 and parts[2] == "raw":
            assert scopes == {"read"}
            name = unquote(path.split("/raw/", 1)[1])
            stem, dot, ext = name.rpartition(".")
            candidates = {name, stem, dot + ext} if stem and ext and "/" not in ext else {name}
            fake.log.append({"method": method, "path": path, "scopes": scopes})
            # Pinned Manyfold searches these names in one query, without preferring the exact one.
            for stored in fake.models[mid]["files"].values():
                if stored["filename"] in candidates:
                    return self.reply(200, stored["data"], "application/octet-stream")
            return self.reply(404)
        if method == "PUT" and len(parts) >= 4 and parts[2] == "raw":
            body = self.rfile.read(int(self.headers["Content-Length"]))
            fake.log.append({"method": method, "path": path, "scopes": scopes, "body": body})
            assert scopes == {"write", "upload"}
            assert self.headers["Content-Type"] == "image/png" and not urlsplit(self.path).query
            name = unquote(path.split("/raw/", 1)[-1])
            for stored in fake.models[mid]["files"].values():
                if stored["filename"] == name and name.lower().endswith(".png"):
                    stored["data"] = body if not fake.bad_replacement else body[:-1] + b"?"
                    fake.faults.pop(f"/raw/{name}", None)
                    if fake.cover_after_put is not None:
                        fake.covers[mid] = fake.cover_after_put
                    return self.reply(fake.replace_status)
            return self.reply(404)
        if method == "PATCH" and len(parts) == 2:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            fake.log.append({"method": method, "path": path, "scopes": scopes, "body": body})
            assert scopes == {"write", "upload"}
            assert self.headers["Content-Type"] == API and self.headers["Accept"] == API
            payload = json.loads(body)
            dest = payload["preview_file"]["@id"]
            assert payload == {"preview_file": {"@id": dest}}
            ref = urlsplit(dest).path
            fid = ref.rsplit("/", 1)[-1]
            assert ref == f"/models/{mid}/model_files/{fid}" and fid in fake.models[mid]["files"]
            if not fake.refuse_selection:
                fake.covers[mid] = fid
                if fake.bytes_after_selection is not None:
                    fake.models[mid]["files"][fid]["data"] = fake.bytes_after_selection
            return self.reply(fake.selection_status)
        return super().handle_one(fake, method)

    def route(self, method: str) -> None:
        fake = self.fake
        path = urlsplit(self.path).path
        fault = next((f for end, f in fake.faults.items() if unquote(path).endswith(end)), None)
        if fault is None or method not in ("GET", "HEAD"):
            return super().route(method)
        with fake.lock:
            scopes = fake.tokens.get(self.headers.get("Authorization", "").removeprefix("Bearer "))
            fake.log.append({"method": method, "path": path, "query": {}, "scopes": scopes, "body": b"", "headers": {}})
        if fault == "short":
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", "4096")
            self.end_headers()
            self.wfile.write(b"\x89PNG partial")
            self.close_connection = True
            return
        self.reply(fault, b"<html>broken</html>", "text/html")


@pytest.fixture
def manyfold(tmp_path, monkeypatch):
    fake = CoverFake()
    server = Server(("127.0.0.1", 0), Faulty)
    server.fake = fake
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    fake.url = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setenv("MODELS_URL", fake.url)
    monkeypatch.setenv("MANYFOLD_CLIENT_ID", "i")
    monkeypatch.setenv("MANYFOLD_CLIENT_SECRET", "s")
    monkeypatch.delenv("MANYFOLD_SAVE_ENABLED", raising=False)
    monkeypatch.delenv("MANYFOLD_SCOPE", raising=False)
    monkeypatch.setattr(services, "_manyfold", None)
    monkeypatch.setattr(core, "WORK", tmp_path)
    monkeypatch.setattr(models, "SAVE_WAIT_SECONDS", 3.0, raising=False)
    monkeypatch.setattr(models, "SAVE_POLL_SECONDS", 0.05, raising=False)
    HOSTS.clear()
    yield fake
    server.shutdown()
    server.server_close()
    assert set(HOSTS) <= {"127.0.0.1"}


def read_only(fake: Fake) -> bool:
    """Every request was a read with the read token, and no write token was asked for."""
    return (
        all(e["method"] in ("GET", "HEAD") and e["scopes"] == {"read"} for e in fake.log)
        and not any(e["path"].startswith("/upload") for e in fake.log)
        and set(fake.token_requests) <= {"read"}
    )


SRC = b"# synthetic bracket, test only\nbody = box(40, 20, 3)\n"


def revision_files(stem: str = "bracket", rev: str = NEWER, parts=("sculta.txt", "3mf", "png")):
    data = {"sculta.txt": SRC, "3mf": MESH + b"rev", "png": PNG + b"rev"}
    return [(f"{stem}.{rev}.{part}", data[part]) for part in parts]


def hashes(files) -> dict[str, str]:
    roles = {"sculta.txt": "source", "3mf": "mesh", "png": "preview"}
    return {roles[name.split(".", 2)[2]]: sha(data) for name, data in files}


# --- models_verify ------------------------------------------------------------------


def test_verify_confirms_a_saved_revision_by_reading_only(manyfold, tmp_path):
    files = revision_files()
    mid = manyfold.add_model("Bracket", files=[("bracket.stl", b"solid old\n"), *files])
    text = run(lambda: models.models_verify(mid, revision=NEWER, expected=hashes(files)))
    assert text.startswith(f"VERIFIED: revision {NEWER} of model 'Bracket' [id {mid}]")
    for name, data in files:
        assert f"{name}: match, " in text and sha(data) in text
        assert f"[file {manyfold.file_id(mid, name)}]" in text
    assert read_only(manyfold)
    assert list(tmp_path.iterdir()) == []  # nothing copied into the workspace
    assert manyfold.names(mid) == sorted(["bracket.stl", *(name for name, _ in files)])


def test_verify_without_expected_hashes_reads_and_hashes_but_does_not_verify(manyfold):
    files = revision_files()
    mid = manyfold.add_model("Bracket", files=files)
    text = run(lambda: models.models_verify(mid, revision=NEWER))
    assert text.startswith("NOT VERIFIED") and "3 no expected sha256" in text.splitlines()[0]
    for name, data in files:
        assert f"{name}: readable, {len(data)} bytes, sha256 {sha(data)}; no expected sha256 given" in text
    assert "VERIFIED:" not in text.replace("NOT VERIFIED:", "")
    assert "expected=" in text  # says how to compare next time
    assert read_only(manyfold)


def test_verify_with_some_hashes_only_compares_those(manyfold):
    files = revision_files()
    mid = manyfold.add_model("Bracket", files=files)
    text = run(lambda: models.models_verify(mid, revision=NEWER, expected={"source": sha(SRC)}))
    first = text.splitlines()[0]
    assert first.startswith("NOT VERIFIED") and "1 match" in first and "2 no expected sha256" in first
    assert f"{files[0][0]}: match" in text and f"{files[1][0]}: readable" in text


def test_verify_names_a_mismatch_with_both_hashes(manyfold):
    files = revision_files()
    mid = manyfold.add_model("Bracket", files=files)
    wanted = {**hashes(files), "mesh": sha(b"what was sent")}
    text = run(lambda: models.models_verify(mid, revision=NEWER, expected=wanted))
    assert text.startswith("NOT VERIFIED") and "1 MISMATCH" in text.splitlines()[0]
    mesh_name, mesh_data = files[1]
    assert (f"{mesh_name}: MISMATCH: Manyfold has {len(mesh_data)} bytes, sha256 {sha(mesh_data)}; "
            f"expected sha256 {sha(b'what was sent')}") in text
    assert f"{files[0][0]}: match" in text and f"{files[2][0]}: match" in text
    assert read_only(manyfold)


def test_verify_reports_files_that_have_not_arrived_as_absent(manyfold):
    files = revision_files()
    mid = manyfold.add_model("Bracket", files=files[:2])  # the preview's import job has not run
    text = run(lambda: models.models_verify(mid, revision=NEWER, expected=hashes(files)))
    first = text.splitlines()[0]
    assert first.startswith("NOT VERIFIED") and "2 match" in first and "1 absent" in first
    assert f"- preview: absent: no file of revision {NEWER} for it in the model's file list" in text
    assert "again in a few minutes" in text and "only reads" in text
    assert read_only(manyfold)


def test_verify_of_a_revision_with_no_files_yet_says_all_are_absent(manyfold):
    mid = manyfold.add_model("Bracket", files=revision_files(rev=OLD))
    text = run(lambda: models.models_verify(mid, revision=NEWER))
    assert text.startswith("NOT VERIFIED") and "3 absent" in text.splitlines()[0]
    for role in ("source", "mesh", "preview"):
        assert f"- {role}: absent: no file of revision {NEWER} for it in the model's file list" in text
    assert not manyfold.requests("GET", f"/models/{mid}/raw/")


@pytest.mark.parametrize("fault, note", [
    (500, "reading it answered HTTP 500"),
    (403, "reading it answered HTTP 403"),
    (302, "reading it answered a redirect, which is not followed"),
    ("short", "the answer was cut off"),
])
def test_an_unreadable_file_is_unreadable_not_absent_or_verified(manyfold, fault, note):
    files = revision_files()
    mid = manyfold.add_model("Bracket", files=files)
    manyfold.faults = {f"/raw/{files[1][0]}": fault}
    text = run(lambda: models.models_verify(mid, revision=NEWER, expected=hashes(files)))
    first = text.splitlines()[0]
    assert first.startswith("NOT VERIFIED") and "2 match" in first and "1 unreadable" in first
    assert f"- mesh {files[1][0]}: unreadable: {note}" in text and sha(files[1][1]) in text
    assert "absent" not in text
    assert read_only(manyfold)


def test_a_file_over_the_size_limit_is_not_hashed(manyfold, monkeypatch, tmp_path):
    files = revision_files()
    mid = manyfold.add_model("Bracket", files=files)
    monkeypatch.setattr(core, "MAX_FILE_BYTES", len(files[0][1]) - 1)
    text = run(lambda: models.models_verify(mid, revision=NEWER, expected=hashes(files)))
    assert text.startswith("NOT VERIFIED") and "unreadable: larger than the" in text
    assert list(tmp_path.iterdir()) == []


def test_failed_file_details_do_not_let_a_guessed_name_resolve_a_revision(manyfold):
    files = revision_files()
    mid = manyfold.add_model("Bracket", files=files)
    manyfold.faults = {f"/model_files/{manyfold.file_id(mid, files[2][0])}": 500}
    manyfold.models[mid]["files"].pop(manyfold.file_id(mid, files[0][0]))  # and the source never arrived
    text = run(lambda: models.models_verify(mid, revision=NEWER, expected=hashes(files)))
    first = text.splitlines()[0]
    assert first.startswith("NOT VERIFIED") and "3 unconfirmed" in first
    assert f"- mesh {files[1][0]}: unconfirmed" in text and "- preview: unconfirmed" in text
    assert "absent" not in text and "Save again only" not in text
    assert not manyfold.requests("GET", f"/models/{mid}/raw/")


@pytest.mark.parametrize("broken", [None, {}, [None], [{"name": "Other", "encodingFormat": "image/png"}]])
def test_missing_or_malformed_revision_listing_cannot_prove_absence(manyfold, broken):
    mid = manyfold.add_model("Bracket")
    path = f"/models/{mid}"
    manyfold.model_answers[path] = (
        (lambda data: data.pop("hasPart")) if broken is None else lambda data: data.update(hasPart=broken)
    )
    text = run(lambda: models.models_verify(mid, revision=NEWER))
    assert text.startswith("NOT VERIFIED") and "3 unconfirmed" in text
    assert "absent" not in text and "Save again only" not in text
    assert read_only(manyfold) and len(manyfold.log) == 1


def test_matching_revision_files_do_not_prove_uniqueness_with_an_unresolved_candidate(manyfold):
    files = revision_files()
    competing = revision_files("competing", parts=("png",))[0]
    mid = manyfold.add_model("Bracket", files=[*files, competing])
    manyfold.faults = {f"/model_files/{manyfold.file_id(mid, competing[0])}": 403}
    text = run(lambda: models.models_verify(mid, revision=NEWER, expected=hashes(files)))
    assert text.startswith("NOT VERIFIED") and "3 unconfirmed" in text
    assert "absent" not in text and "Save again only" not in text
    assert read_only(manyfold) and not manyfold.requests("GET", f"/models/{mid}/raw/")


def test_listed_file_with_raw_404_is_unreadable_for_each_verify_selector(manyfold):
    files = revision_files()
    mid = manyfold.add_model("Bracket", files=files)
    name, data = files[2]
    manyfold.faults = {f"/raw/{name}": 404}
    for selector in (
        {"revision": NEWER, "expected": hashes(files)},
        {"file": manyfold.file_id(mid, name), "expected": sha(data)},
        {"file": name, "expected": sha(data)},
    ):
        text = run(lambda: models.models_verify(mid, **selector))
        assert text.startswith("NOT VERIFIED") and f"{name}: unreadable" in text
        assert "registered" in text and "absent" not in text
    assert read_only(manyfold)


def test_when_no_file_name_can_be_read_the_revision_is_unconfirmed_not_absent(manyfold):
    files = revision_files()
    mid = manyfold.add_model("Bracket", files=files)
    manyfold.faults = {f"/model_files/{manyfold.file_id(mid, name)}": 500 for name, _ in files}
    text = run(lambda: models.models_verify(mid, revision=NEWER, expected=hashes(files)))
    first = text.splitlines()[0]
    assert first.startswith("NOT VERIFIED") and "3 unconfirmed" in first
    assert "- source: unconfirmed: " in text and "details unavailable (HTTP 500)" in text
    assert "absent" not in text and "VERIFIED:" not in text.replace("NOT VERIFIED:", "")
    assert not manyfold.requests("GET", f"/models/{mid}/raw/")


def test_a_revision_tag_in_two_designs_is_ambiguous_and_nothing_is_read(manyfold):
    mid = manyfold.add_model("Shelf", files=[*revision_files("left"), *revision_files("right")])
    with pytest.raises(core.ToolError, match="more than one design") as caught:
        run(lambda: models.models_verify(mid, revision=NEWER))
    assert "left" in str(caught.value) and "right" in str(caught.value) and "file=" in str(caught.value)
    assert not manyfold.requests("GET", f"/models/{mid}/raw/")


def test_too_many_files_like_the_revision_are_refused_without_guessing(manyfold):
    extra = [(f"copy-{i}.{NEWER}.stl", b"solid") for i in range(models._VERIFY_DETAILS)]
    mid = manyfold.add_model("Bracket", files=[*revision_files(), *extra])
    text = run(lambda: models.models_verify(mid, revision=NEWER))
    assert text.startswith("NOT VERIFIED") and "3 unconfirmed" in text and "too many files" in text
    assert "file=" in text
    assert not manyfold.requests("GET", f"/models/{mid}/model_files/")
    assert not manyfold.requests("GET", f"/models/{mid}/raw/")


def test_verify_of_a_model_that_is_not_there_says_so(manyfold):
    with pytest.raises(core.ToolError, match="no model"):
        run(lambda: models.models_verify("bcdfghjklmnp", revision=NEWER))
    assert read_only(manyfold)


GOOD = "a" * 64


@pytest.mark.parametrize("arguments, message", [
    ({}, "exactly one of revision or file"),
    ({"revision": NEWER, "file": "bracket.stl"}, "exactly one of revision or file"),
    ({"revision": "r2026-12-11"}, "revision must be a Sculta revision tag"),
    ({"revision": f"bracket.{NEWER}"}, "revision must be a Sculta revision tag"),
    ({"revision": NEWER, "expected": GOOD}, "for a revision, expected"),
    ({"revision": NEWER, "expected": {"thumbnail": GOOD}}, "source, mesh or preview"),
    ({"revision": NEWER, "expected": {"source": "abc"}}, "sha256"),
    ({"revision": NEWER, "expected": {"source": "g" * 64}}, "sha256"),
    ({"file": "bracket.stl", "expected": {"source": GOOD}}, "for one file, expected"),
    ({"file": "bracket.stl", "expected": "z" * 64}, "sha256"),
    ({"file": "../secret.stl"}, "file must be"),
    ({"file": "a/../b.stl"}, "file must be"),
])
def test_verify_refuses_unclear_input_before_any_request(manyfold, arguments, message):
    mid = manyfold.add_model("Bracket", files=revision_files())
    with pytest.raises(core.ToolError, match=message):
        run(lambda: models.models_verify(mid, **arguments))
    assert manyfold.log == [] and manyfold.token_requests == []


@pytest.mark.parametrize("bad", ["http://elsewhere.example.test/models/abc", "../admin", "a b", ""])
def test_verify_needs_a_plain_model_id(manyfold, bad):
    with pytest.raises(core.ToolError, match="model_id"):
        run(lambda: models.models_verify(bad, revision=NEWER))
    assert manyfold.log == [] and manyfold.token_requests == []


def test_a_revision_tag_is_read_in_any_letter_case_and_hashes_too(manyfold):
    files = revision_files()
    mid = manyfold.add_model("Bracket", files=files)
    wanted = {role.upper(): value.upper() for role, value in hashes(files).items()}
    text = run(lambda: models.models_verify(mid, revision=NEWER.lower(), expected=wanted))
    assert text.startswith(f"VERIFIED: revision {NEWER} ")


def test_verify_one_file_of_an_older_model_by_name_or_id(manyfold, tmp_path):
    data = b"solid synthetic\n"
    mid = manyfold.add_model("Old part", files=[("sub dir/My Part #1.stl", data), ("other.stl", b"x")])
    fid = manyfold.file_id(mid, "sub dir/My Part #1.stl")
    by_name = run(lambda: models.models_verify(mid, file="sub dir/My Part #1.stl", expected=sha(data)))
    assert by_name.startswith(f"VERIFIED: file sub dir/My Part #1.stl of model 'Old part' [id {mid}]")
    assert f"- file sub dir/My Part #1.stl: match, {len(data)} bytes, sha256 {sha(data)}" in by_name
    by_id = run(lambda: models.models_verify(mid, file=fid, expected=sha(data)))
    assert by_id.startswith("VERIFIED: file sub dir/My Part #1.stl") and f"[file {fid}]" in by_id
    raws = [e["path"] for e in manyfold.requests("GET", f"/models/{mid}/raw/")]
    assert raws == [f"/models/{mid}/raw/sub%20dir/My%20Part%20%231.stl"] * 2
    unchecked = run(lambda: models.models_verify(mid, file="other.stl"))
    assert unchecked.startswith("NOT VERIFIED") and "no expected sha256 given" in unchecked
    assert 'expected="<sha256>"' in unchecked
    assert read_only(manyfold) and list(tmp_path.iterdir()) == []


def test_verify_one_file_that_is_not_there_is_absent(manyfold):
    mid = manyfold.add_model("Old part", files=[("other.stl", b"x")])
    text = run(lambda: models.models_verify(mid, file="preview-0123456789abcdef.png", expected=GOOD))
    assert text.startswith("NOT VERIFIED") and "1 absent" in text.splitlines()[0]
    assert f"- file preview-0123456789abcdef.png: absent: not in the model; expected sha256 {GOOD}" in text
    with pytest.raises(core.ToolError, match="no file with id"):
        run(lambda: models.models_verify(mid, file="bcdfghjklmnp"))
    assert read_only(manyfold)


@pytest.mark.parametrize("selector", ["id", "filename"])
@pytest.mark.parametrize("other, target", [
    ("panel.png", "panel.png.png"),
    (".stl", "parts/panel.v2.stl"),
    ("datapackage.json", "datapackage.json.txt"),
])
def test_verify_rejects_a_registered_file_with_an_ambiguous_raw_route(manyfold, selector, other, target):
    other_bytes, target_bytes = b"not the selected file", b"selected file bytes"
    mid = manyfold.add_model("Panel", files=[(other, other_bytes), (target, target_bytes)])
    fid = manyfold.file_id(mid, target)
    manyfold.raw_filename_aliases = True
    if other == "datapackage.json":
        # Manyfold's model serializer omits this special file from hasPart.
        manyfold.model_answers[f"/models/{mid}"] = lambda data: data["hasPart"].pop(0)
    text = run(lambda: models.models_verify(mid, file=fid if selector == "id" else target, expected=sha(other_bytes)))
    assert text.startswith("NOT VERIFIED") and f"{target}: unconfirmed: " in text
    assert "ambiguous raw filename route" in text and f"[file {fid}]" in text
    assert not manyfold.requests("GET", f"/models/{mid}/raw/") and read_only(manyfold)


def test_verify_does_not_credit_an_alias_for_an_absent_exact_name(manyfold):
    mid = manyfold.add_model("Panel", files=[("panel.png", PNG)])
    manyfold.raw_filename_aliases = True
    text = run(lambda: models.models_verify(mid, file="panel.png.png", expected=sha(PNG)))
    assert text.startswith("NOT VERIFIED") and "file panel.png.png: absent" in text
    assert read_only(manyfold) and not manyfold.requests("GET", f"/models/{mid}/raw/")


def test_verify_hashes_a_unique_multi_dot_name_literally(manyfold):
    target = "dir/Panel.v2.stl"
    mid = manyfold.add_model("Panel", files=[("dir/Panel.stl", b"other"), (target, MESH)])
    manyfold.raw_filename_aliases = True
    text = run(lambda: models.models_verify(mid, file=target, expected=sha(MESH)))
    assert text.startswith("VERIFIED:") and f"{target}: match" in text
    text = run(lambda: models.models_verify(mid, file=target + " ", expected=sha(MESH)))
    assert text.startswith("NOT VERIFIED") and f"{target} : absent" in text
    assert read_only(manyfold) and len(manyfold.requests("GET", f"/models/{mid}/raw/")) == 1


def test_verify_checks_real_revision_names_once_and_skips_only_the_ambiguous_route(manyfold):
    files = revision_files()
    target = files[0][0]
    alias = target.removesuffix(".txt")
    mid = manyfold.add_model("Panel", files=[(alias, b"wrong source"), *files])
    manyfold.raw_filename_aliases = True
    manyfold.model_answers[f"/models/{mid}"] = lambda data: data["hasPart"][0].update(name="Unrelated label")
    text = run(lambda: models.models_verify(mid, revision=NEWER, expected={**hashes(files), "source": sha(b"wrong source")}))
    assert text.startswith("NOT VERIFIED") and "2 match" in text and "1 unconfirmed" in text
    assert f"source {target}: unconfirmed: " in text and "ambiguous raw filename route" in text
    assert len(manyfold.requests("GET", f"/models/{mid}/model_files/")) == len(files) + 1
    assert not manyfold.requests("GET", f"/models/{mid}/raw/{target}") and read_only(manyfold)


@pytest.mark.parametrize("selector", ["id", "filename", "revision"])
@pytest.mark.parametrize("fault", ["over budget", "unreadable", "mismatched"])
def test_verify_needs_complete_bounded_exact_names_before_hashing(manyfold, monkeypatch, selector, fault):
    files = revision_files()
    mid = manyfold.add_model("Panel", files=[("other.stl", MESH), *files])
    path = f"/models/{mid}/model_files/{manyfold.file_id(mid, 'other.stl')}"
    if fault == "over budget":
        monkeypatch.setattr(models, "_EXACT_DETAILS", len(files))
    elif fault == "unreadable":
        manyfold.faults[path] = 500
    else:
        manyfold.model_answers[path] = lambda data: data.update(encodingFormat="image/png")
    name, data = files[0]
    args = (
        {"revision": NEWER, "expected": hashes(files)} if selector == "revision"
        else {"file": manyfold.file_id(mid, name) if selector == "id" else name, "expected": sha(data)}
    )
    text = run(lambda: models.models_verify(mid, **args))
    assert text.startswith("NOT VERIFIED") and "unconfirmed" in text
    assert "absent" not in text and not manyfold.requests("GET", f"/models/{mid}/raw/")
    assert len(manyfold.requests("GET", f"/models/{mid}/model_files/")) == (0 if fault == "over budget" else 4)
    assert read_only(manyfold)


def test_models_verify_is_exported_for_registration_but_the_three_tools_stay_as_they_are():
    import asyncio
    import inspect

    assert asyncio.iscoroutinefunction(models.models_verify)
    assert list(inspect.signature(models.models_verify).parameters) == ["model_id", "revision", "file", "expected"]
    assert len(inspect.getdoc(models.models_verify)) < 1200 and "only reads" in models.models_verify.__doc__
    assert [fn.__name__ for fn in models.MODEL_TOOLS] == ["models_search", "models_get", "models_save"]


# --- what an uncertain save says to do next ---------------------------------------------


def test_a_pending_save_names_the_exact_read_only_check(manyfold, sculta, saving, monkeypatch):
    monkeypatch.setattr(models, "SAVE_WAIT_SECONDS", 0.4)
    mid = manyfold.add_model("Bracket")
    manyfold.never = {".png"}
    with pytest.raises(core.ToolError) as caught:
        run(lambda: models.models_save(name="Bracket", code=SOURCE, model_id=mid))
    message = str(caught.value)
    rev = REV.search(message).group()
    mesh, preview = outputs()
    wanted = {"source": sha(SOURCE.encode()), "mesh": sha(mesh), "preview": sha(preview)}
    call = (f'models_verify(model_id="{mid}", revision="{rev}", expected={{"source": "{wanted["source"]}", '
            f'"mesh": "{wanted["mesh"]}", "preview": "{wanted["preview"]}"}})')
    assert call in message and "before saving again" in message
    posts = len(manyfold.requests("POST"))
    manyfold.token_requests.clear()

    late = run(lambda: models.models_verify(mid, revision=rev, expected=wanted))
    assert late.startswith("NOT VERIFIED") and "2 match, 1 absent" in late
    manyfold.store(mid, f"bracket.{rev}.png", preview)  # the import job finally ran
    done = run(lambda: models.models_verify(mid, revision=rev, expected=wanted))
    assert done.startswith(f"VERIFIED: revision {rev} of model 'Bracket' [id {mid}]")
    assert len(manyfold.requests("POST")) == posts and set(manyfold.token_requests) <= {"read"}


def test_an_unknown_new_model_says_how_to_check_it_once_found(manyfold, sculta, saving):
    manyfold.create_status = 500
    with pytest.raises(core.ToolError) as caught:
        run(lambda: models.models_save(name="Bracket", code=SOURCE))
    message = str(caught.value)
    rev = REV.search(message).group()
    assert message.startswith("UNKNOWN") and "models_search" in message
    assert f'models_verify(model_id=<its id>, revision="{rev}")' in message


# --- models_preview -------------------------------------------------------------------


def png(size=(4, 3), color=(200, 30, 30), mode="RGB") -> bytes:
    buffer = io.BytesIO()
    Image.new(mode, size, color if mode != "1" else 1).save(buffer, "PNG")
    return buffer.getvalue()


SHOT = png()
SHOT_NAME = f"preview-{sha(SHOT)[:16]}.png"


def put(tmp_path, name: str, data: bytes = SHOT):
    (tmp_path / name).write_bytes(data)
    return name


def writes(fake: Fake) -> list[dict]:
    return [e for e in fake.log if e["method"] in WRITES]


def test_preview_attaches_one_png_under_a_content_name_and_reads_it_back(manyfold, saving, tmp_path):
    files = revision_files()
    mid = manyfold.add_model("Bracket", files=files)
    put(tmp_path, "shot.png")
    text = run(lambda: models.models_preview(mid, "shot.png"))
    fid = manyfold.file_id(mid, SHOT_NAME)
    assert text.startswith(f"Attached {SHOT_NAME} to model 'Bracket' [id {mid}]: read back and matches")
    assert f"{len(SHOT)} bytes, 4x3 px, sha256 {sha(SHOT)}  [file {fid}]" in text
    assert manyfold.names(mid) == sorted([*(name for name, _ in files), SHOT_NAME])
    assert manyfold.models[mid]["files"][fid]["data"] == SHOT
    assert all(manyfold.models[mid]["files"][manyfold.file_id(mid, n)]["data"] == d for n, d in files)
    assert [(e["method"], e["path"].split("/upload/")[0]) for e in writes(manyfold)] == [
        ("POST", "/upload"), ("PATCH", ""), ("POST", f"/models/{mid}/model_files"), ("PATCH", f"/models/{mid}"),
    ]
    assert "selected cover" in text and manyfold.covers[mid] == fid
    assert manyfold.token_requests.count("write upload") == 1
    assert all(e["scopes"] == {"read"} for e in manyfold.log if e["method"] in ("GET", "HEAD"))
    assert len(manyfold.models) == 1 and sorted(p.name for p in tmp_path.iterdir()) == ["shot.png"]
    assert (tmp_path / "shot.png").read_bytes() == SHOT
    again = run(lambda: models.models_verify(mid, file=SHOT_NAME, expected=sha(SHOT)))
    assert again.startswith(f"VERIFIED: file {SHOT_NAME} ")


def test_the_same_png_again_attaches_nothing(manyfold, saving, tmp_path):
    mid = manyfold.add_model("Bracket", files=revision_files())
    put(tmp_path, "shot.png")
    put(tmp_path, "copy of shot.png")
    run(lambda: models.models_preview(mid, "shot.png"))
    before, tokens = len(writes(manyfold)), list(manyfold.token_requests)
    text = run(lambda: models.models_preview(mid, "copy of shot.png"))
    assert text.startswith(f"Already attached: model 'Bracket' [id {mid}] has {SHOT_NAME} with these exact bytes")
    assert "Nothing was written" in text and sha(SHOT) in text
    assert len(writes(manyfold)) == before and manyfold.token_requests == tokens
    assert manyfold.names(mid).count(SHOT_NAME) == 1


def test_inspection_without_file_reports_only_selected_png_and_how_to_view_it(manyfold, tmp_path):
    old = png(color=(1, 2, 3))
    mid = manyfold.add_model("Bracket", files=[("cover.png", old), (SHOT_NAME, SHOT), ("mesh.stl", b"solid")])
    fid = manyfold.covers[mid] = manyfold.file_id(mid, "cover.png")
    text = run(lambda: models.models_preview(mid))
    assert "Selected cover" in text and "cover.png" in text and sha(old) in text and sha(SHOT) not in text
    assert f'models_get(model_id="{mid}", file="{fid}")' in text
    assert read_only(manyfold) and list(tmp_path.iterdir()) == []
    run(lambda: models.models_get(mid, file=fid))
    saved, = tmp_path.iterdir()
    assert saved.read_bytes() == old


def test_no_selected_cover_is_not_the_same_as_no_attached_images(manyfold):
    mid = manyfold.add_model("Bracket", files=[("unselected.png", SHOT)])
    text = run(lambda: models.models_preview(mid))
    assert "No selected cover" in text and "1 attached image" in text
    assert read_only(manyfold)


@pytest.mark.parametrize("unavailable", [False, True])
def test_replaces_the_selected_png_in_place_even_when_its_bytes_are_unavailable(
    manyfold, saving, tmp_path, unavailable,
):
    selected = "existing/Front Cover.png"
    old = png(color=(1, 2, 3))
    other = [(SHOT_NAME, b"unrelated"), ("model.stl", b"solid"), *revision_files()]
    mid = manyfold.add_model("Bracket", files=[(selected, old), *other])
    fid = manyfold.covers[mid] = manyfold.file_id(mid, selected)
    if unavailable:
        manyfold.faults = {f"/raw/{selected}": 404}
        info = run(lambda: models.models_preview(mid))
        assert "unavailable" in info and "HTTP 404" in info and selected in info and fid in info
        assert "not in the model" not in info
    put(tmp_path, "shot.png")
    text = run(lambda: models.models_preview(mid, "shot.png"))
    assert "Replaced" in text and "selected cover" in text and "read back and matches" in text
    assert selected in text and sha(SHOT) in text and fid in text and SHOT_NAME not in text
    assert [(e["method"], unquote(e["path"])) for e in writes(manyfold)] == [("PUT", f"/models/{mid}/raw/{selected}")]
    assert manyfold.names(mid) == sorted([selected, *(name for name, _ in other)])
    assert manyfold.covers[mid] == fid and manyfold.models[mid]["files"][fid]["data"] == SHOT
    assert all(manyfold.models[mid]["files"][manyfold.file_id(mid, n)]["data"] == d for n, d in other)
    assert len(manyfold.requests("GET", f"/models/{mid}/raw/existing/Front%20Cover.png")) == (3 if unavailable else 2)
    repeat = run(lambda: models.models_preview(mid, "shot.png"))
    assert "Already attached" in repeat and "Nothing was written" in repeat
    assert len(writes(manyfold)) == 1 and manyfold.token_requests.count("write upload") == 1


@pytest.mark.parametrize("selected, original", [
    ("mesh.3mf", MESH), ("original.jpg", b"synthetic JPEG"), (f"bracket.{NEWER}.png", png(color=(1, 2, 3))),
    ("parts/gear.3DS", b"synthetic 3DS"), ("gear.threeds", b"synthetic 3DS"),
    ("gear.ldr", b"synthetic LDraw"), ("gear.mpd", b"synthetic LDraw"),
])
def test_switches_cover_without_writing_the_selected_original(manyfold, saving, tmp_path, monkeypatch, selected, original):
    for ext, media in {
        "3ds": "application/x-3ds", "threeds": "application/x-3ds",
        "ldr": "application/x-ldraw", "mpd": "application/x-ldraw", "jpg": "image/jpeg",
    }.items():
        monkeypatch.setitem(TYPES, ext, media)
    other = ("design.sculta.txt", SOURCE.encode())
    mid = manyfold.add_model("Bracket", files=[(selected, original), other])
    fid = manyfold.covers[mid] = manyfold.file_id(mid, selected)
    text = run(lambda: models.models_preview(mid))
    assert selected in text and fid in text
    assert ("revision artifact" if selected.endswith(".png") else "Manyfold model page") in text
    assert read_only(manyfold)
    text = run(lambda: models.models_preview(mid, put(tmp_path, "shot.png")))
    target = manyfold.file_id(mid, SHOT_NAME)
    assert "selected cover" in text and "read back and matches" in text and target in text
    assert manyfold.covers[mid] == target != fid
    assert manyfold.models[mid]["files"][fid] == {"filename": selected, "data": original}
    assert manyfold.models[mid]["files"][manyfold.file_id(mid, other[0])]["data"] == other[1]
    assert [e["method"] for e in writes(manyfold)] == ["POST", "PATCH", "POST", "PATCH"]
    assert "Nothing was written" in run(lambda: models.models_preview(mid, "shot.png"))
    assert len(writes(manyfold)) == 4


@pytest.mark.parametrize("selected, media, detail, reason", [
    ("original.3ds", "application/pdf", None, "not a supported model"),
    ("original.3ds", "model/stl", None, "not a supported model"),
    ("original.bin", "application/x-3ds", None, "not a supported model"),
    ("3ds", "application/x-3ds", None, "not a supported model"),
    (".3ds", "application/x-3ds", None, "not a supported model"),
    ("original.gif", "image/gif", None, "not a supported model"),
    ("original.3ds", "application/x-3ds", "image/png", "exact file name or type is unconfirmed"),
])
def test_cover_switch_refuses_unsupported_or_mismatched_metadata(
    manyfold, saving, tmp_path, monkeypatch, selected, media, detail, reason,
):
    monkeypatch.setitem(TYPES, selected.rsplit(".", 1)[-1], media)
    original = b"original bytes"
    mid = manyfold.add_model("Bracket", files=[(selected, original)])
    fid = manyfold.covers[mid] = manyfold.file_id(mid, selected)
    if detail is not None:
        manyfold.model_answers[f"/models/{mid}/model_files/{fid}"] = lambda data: data.update(encodingFormat=detail)
    with pytest.raises(core.ToolError, match=reason):
        run(lambda: models.models_preview(mid, put(tmp_path, "shot.png")))
    assert read_only(manyfold) and manyfold.covers[mid] == fid
    assert manyfold.models[mid]["files"] == {fid: {"filename": selected, "data": original}}


@pytest.mark.parametrize("selected, unrelated", [("cover.jpg.png", "cover.jpg"), ("folder/a.png", ".png")])
def test_selected_raw_route_filename_alias_never_reads_or_writes_the_wrong_file(
    manyfold, saving, tmp_path, selected, unrelated,
):
    old = png(color=(1, 2, 3))
    mid = manyfold.add_model("Bracket", files=[(selected, old), (unrelated, b"unrelated")])
    fid = manyfold.covers[mid] = manyfold.file_id(mid, selected)
    info = run(lambda: models.models_preview(mid))
    assert selected in info and fid in info and "ambiguous" in info and "models_get" not in info
    with pytest.raises(core.ToolError, match="ambiguous raw filename"):
        run(lambda: models.models_preview(mid, put(tmp_path, "shot.png")))
    assert read_only(manyfold) and not manyfold.requests("GET", f"/models/{mid}/raw/")
    assert manyfold.models[mid]["files"][fid]["data"] == old
    assert manyfold.models[mid]["files"][manyfold.file_id(mid, unrelated)]["data"] == b"unrelated"


def test_prospective_cover_raw_alias_is_not_evidence_for_an_absent_attachment(manyfold, saving, tmp_path):
    alias = SHOT_NAME.removesuffix(".png")
    mid = manyfold.add_model("Bracket", files=[(alias, b"unrelated")])
    with pytest.raises(core.ToolError, match="ambiguous raw filename"):
        run(lambda: models.models_preview(mid, put(tmp_path, "shot.png")))
    assert read_only(manyfold) and not manyfold.requests("GET", f"/models/{mid}/raw/")


def test_identical_selected_sculta_revision_png_needs_no_change(manyfold, saving, tmp_path):
    selected = f"bracket.{NEWER}.png"
    mid = manyfold.add_model("Bracket", files=[(selected, SHOT), ("unrelated.png", png(color=(1, 2, 3)))])
    fid = manyfold.covers[mid] = manyfold.file_id(mid, selected)
    text = run(lambda: models.models_preview(mid, put(tmp_path, "shot.png")))
    assert fid in text and "Nothing was written" in text
    assert manyfold.covers[mid] == fid and read_only(manyfold)


@pytest.mark.parametrize("has_mesh", [False, True])
@pytest.mark.parametrize("candidate", ["existing/Front Picture.png", f"bracket.{NEWER}.png"])
def test_reuses_only_the_attachment_whose_bytes_match(manyfold, saving, tmp_path, has_mesh, candidate):
    other = png(color=(1, 2, 3))
    mid = manyfold.add_model("Bracket", files=[(candidate, SHOT), ("different.png", other), ("mesh.3mf", MESH)])
    if has_mesh:
        manyfold.covers[mid] = manyfold.file_id(mid, "mesh.3mf")
    fid = manyfold.file_id(mid, candidate)
    original = {key: value.copy() for key, value in manyfold.models[mid]["files"].items()}
    text = run(lambda: models.models_preview(mid, put(tmp_path, "shot.png")))
    assert text.startswith(f"Selected {candidate}") and fid in text and "read back and matches" in text
    assert manyfold.covers[mid] == fid and manyfold.models[mid]["files"] == original
    assert [(e["method"], e["path"]) for e in writes(manyfold)] == [("PATCH", f"/models/{mid}")]
    assert "Nothing was written" in run(lambda: models.models_preview(mid, "shot.png"))
    assert len(writes(manyfold)) == 1


def test_duplicate_matching_revisions_are_ambiguous(manyfold, saving, tmp_path):
    mid = manyfold.add_model("Bracket", files=[(f"bracket.{rev}.png", SHOT) for rev in (NEWER, OLD)])
    with pytest.raises(core.ToolError, match="ambiguous.*matching"):
        run(lambda: models.models_preview(mid, put(tmp_path, "shot.png")))
    assert mid not in manyfold.covers and read_only(manyfold)


@pytest.mark.parametrize("selected", [True, False])
def test_unreadable_revision_cannot_rule_out_a_duplicate(manyfold, saving, tmp_path, selected):
    candidate = f"bracket.{NEWER}.png"
    mid = manyfold.add_model("Bracket", files=[(candidate, SHOT)])
    if selected:
        manyfold.covers[mid] = manyfold.file_id(mid, candidate)
    manyfold.faults = {f"/raw/{candidate}": 404}
    with pytest.raises(core.ToolError, match="registered.*unavailable"):
        run(lambda: models.models_preview(mid, put(tmp_path, "shot.png")))
    assert read_only(manyfold) and manyfold.names(mid) == [candidate]


@pytest.mark.parametrize("change", ["cleared", "at attach", "during file readback"])
def test_switch_does_not_override_a_selection_changed_during_attachment(manyfold, saving, tmp_path, change):
    mid = manyfold.add_model("Bracket", files=[("previous.3mf", MESH), ("other.3mf", b"unrelated")])
    fid = manyfold.covers[mid] = manyfold.file_id(mid, "previous.3mf")
    changed = "" if change == "cleared" else manyfold.file_id(mid, "other.3mf")
    if change == "during file readback":
        def change_after_attach(data):
            if manyfold.requests("POST", f"/models/{mid}/model_files"):
                manyfold.covers[mid] = changed

        manyfold.model_answers[f"/models/{mid}/model_files/{fid}"] = change_after_attach
    else:
        manyfold.cover_after_attach = changed
    with pytest.raises(core.ToolError, match="UNKNOWN.*selected cover") as caught:
        run(lambda: models.models_preview(mid, put(tmp_path, "shot.png")))
    message = str(caught.value)
    assert f'models_verify(model_id="{mid}", file="{SHOT_NAME}", expected="{sha(SHOT)}")' in message
    assert f'models_preview(model_id="{mid}")' in message and "Do not retry" in message
    assert manyfold.covers[mid] == changed
    assert manyfold.models[mid]["files"][fid]["data"] == MESH
    assert manyfold.names(mid) == sorted(["previous.3mf", "other.3mf", SHOT_NAME])
    assert [e["method"] for e in writes(manyfold)] == ["POST", "PATCH", "POST"]


@pytest.mark.parametrize("case", ["multiple images", "missing listing", "unresolved detail", "dangling cover", "duplicate refs"])
def test_ambiguous_preview_preflight_never_uploads(manyfold, saving, tmp_path, case):
    second = png(color=(3, 2, 1)) if case == "multiple images" else SHOT
    mid = manyfold.add_model("Bracket", files=[("one.png", png(color=(1, 2, 3))), ("two.png", second)])
    path = f"/models/{mid}"
    if case == "missing listing":
        manyfold.model_answers[path] = lambda data: data.pop("hasPart")
    elif case == "unresolved detail":
        manyfold.faults = {f"/model_files/{manyfold.file_id(mid, 'one.png')}": 403}
    elif case == "dangling cover":
        manyfold.covers[mid] = "bcdfghjklmnp"
    elif case == "duplicate refs":
        manyfold.model_answers[path] = lambda data: data["hasPart"].append(data["hasPart"][0])
    with pytest.raises(core.ToolError, match="(ambiguous|unavailable|incomplete|unconfirmed)"):
        run(lambda: models.models_preview(mid, put(tmp_path, "shot.png")))
    assert read_only(manyfold) and "write upload" not in manyfold.token_requests


def test_unsafe_reused_png_never_becomes_the_selected_cover(manyfold, saving, tmp_path):
    mid = manyfold.add_model("Bracket", files=[("mesh.3mf", MESH), ("cover.jpg.png", SHOT), ("cover.jpg", b"other")])
    original = manyfold.covers[mid] = manyfold.file_id(mid, "mesh.3mf")
    with pytest.raises(core.ToolError, match="ambiguous raw filename"):
        run(lambda: models.models_preview(mid, put(tmp_path, "shot.png")))
    assert manyfold.covers[mid] == original and read_only(manyfold)
    assert not manyfold.requests("GET", f"/models/{mid}/raw/")


def test_reuse_refuses_if_candidate_bytes_change_during_preflight(manyfold, saving, tmp_path):
    mid = manyfold.add_model("Bracket", files=[("mesh.3mf", MESH), ("cover.png", SHOT)])
    original = manyfold.covers[mid] = manyfold.file_id(mid, "mesh.3mf")
    path = f"/models/{mid}"

    def change_after_candidate_scan(data):
        if len(manyfold.requests("GET", path + "/raw/cover.png")):
            manyfold.store(mid, "cover.png", b"different bytes")

    manyfold.model_answers[path] = change_after_candidate_scan
    with pytest.raises(core.ToolError, match="candidate.*changed"):
        run(lambda: models.models_preview(mid, put(tmp_path, "shot.png")))
    assert manyfold.covers[mid] == original and not writes(manyfold)


@pytest.mark.parametrize("reuse", [False, True])
def test_switch_verifies_target_bytes_again_after_selection(manyfold, saving, tmp_path, reuse):
    files = [("mesh.3mf", MESH), ("cover.png", SHOT)] if reuse else [("mesh.3mf", MESH)]
    mid = manyfold.add_model("Bracket", files=files)
    original = manyfold.covers[mid] = manyfold.file_id(mid, "mesh.3mf")
    manyfold.bytes_after_selection = b"different bytes"
    candidate = "cover.png" if reuse else SHOT_NAME
    with pytest.raises(core.ToolError, match="UNKNOWN.*MISMATCH") as caught:
        run(lambda: models.models_preview(mid, put(tmp_path, "shot.png")))
    assert f'models_verify(model_id="{mid}", file="{candidate}", expected="{sha(SHOT)}")' in str(caught.value)
    assert manyfold.covers[mid] == manyfold.file_id(mid, candidate)
    assert manyfold.models[mid]["files"][original]["data"] == MESH
    assert [e["method"] for e in writes(manyfold)] == (["PATCH"] if reuse else ["POST", "PATCH", "POST", "PATCH"])


def test_registered_unselected_generated_name_with_404_never_gets_overwritten(manyfold, saving, tmp_path):
    mid = manyfold.add_model("Bracket", files=[(SHOT_NAME, b"")])
    manyfold.faults = {f"/raw/{SHOT_NAME}": 404}
    with pytest.raises(core.ToolError, match="registered.*unavailable"):
        run(lambda: models.models_preview(mid, put(tmp_path, "shot.png")))
    assert read_only(manyfold)


@pytest.mark.parametrize("has_mesh", [False, True])
def test_failed_cover_selection_leaves_one_attachment_and_explicit_repeat_selects_without_upload(
    manyfold, saving, tmp_path, has_mesh,
):
    mid = manyfold.add_model("Bracket", files=[("mesh.3mf", MESH)] if has_mesh else [])
    original = ""
    if has_mesh:
        original = manyfold.covers[mid] = manyfold.file_id(mid, "mesh.3mf")
    names = sorted(["mesh.3mf", SHOT_NAME]) if has_mesh else [SHOT_NAME]
    put(tmp_path, "shot.png")
    manyfold.refuse_selection, manyfold.selection_status = True, 406
    with pytest.raises(core.ToolError, match="UNKNOWN.*selected cover") as caught:
        run(lambda: models.models_preview(mid, "shot.png"))
    message = str(caught.value)
    assert f'models_verify(model_id="{mid}", file="{SHOT_NAME}", expected="{sha(SHOT)}")' in message
    assert f'models_preview(model_id="{mid}")' in message and "HTTP 406" in message
    assert manyfold.names(mid) == names and manyfold.covers.get(mid, "") == original
    assert [e["method"] for e in writes(manyfold)] == ["POST", "PATCH", "POST", "PATCH"]
    manyfold.refuse_selection = False
    done = run(lambda: models.models_preview(mid, "shot.png"))
    assert "selected cover" in done and "HTTP 406" in done
    assert [e["method"] for e in writes(manyfold)] == ["POST", "PATCH", "POST", "PATCH", "PATCH"]
    assert manyfold.names(mid) == names and manyfold.covers[mid] == manyfold.file_id(mid, SHOT_NAME)
    if original:
        assert manyfold.models[mid]["files"][original]["data"] == MESH


def test_matching_replacement_bytes_do_not_prove_the_cover_is_still_selected(manyfold, saving, tmp_path):
    mid = manyfold.add_model("Bracket", files=[("cover.png", png(color=(1, 2, 3))), ("unrelated.png", SHOT)])
    manyfold.covers[mid] = manyfold.file_id(mid, "cover.png")
    manyfold.cover_after_put = manyfold.file_id(mid, "unrelated.png")
    with pytest.raises(core.ToolError, match="UNKNOWN.*selected cover") as caught:
        run(lambda: models.models_preview(mid, put(tmp_path, "shot.png")))
    assert f'models_verify(model_id="{mid}", file="cover.png", expected="{sha(SHOT)}")' in str(caught.value)
    assert [e["method"] for e in writes(manyfold)] == ["PUT"]


@pytest.mark.parametrize("bad_bytes", [True, False])
def test_ambiguous_put_response_is_resolved_by_one_readback(manyfold, saving, tmp_path, bad_bytes):
    mid = manyfold.add_model("Bracket", files=[("cover.png", png(color=(1, 2, 3)))])
    manyfold.covers[mid] = manyfold.file_id(mid, "cover.png")
    manyfold.replace_status, manyfold.bad_replacement = 406, bad_bytes
    put(tmp_path, "shot.png")
    if bad_bytes:
        with pytest.raises(core.ToolError, match="UNKNOWN.*MISMATCH.*HTTP 406") as caught:
            run(lambda: models.models_preview(mid, "shot.png"))
        assert "Do not retry" in str(caught.value)
    else:
        text = run(lambda: models.models_preview(mid, "shot.png"))
        assert "Replaced" in text and "HTTP 406" in text and "read back and matches" in text
    assert [e["method"] for e in writes(manyfold)] == ["PUT"]
    assert len(manyfold.requests("GET", f"/models/{mid}/raw/cover.png")) == 2


def test_a_taken_name_with_other_bytes_is_never_replaced(manyfold, saving, tmp_path):
    mid = manyfold.add_model("Bracket", files=[(SHOT_NAME, b"\x89PNG\r\n\x1a\nsomething else")])
    put(tmp_path, "shot.png")
    with pytest.raises(core.ToolError, match="different bytes") as caught:
        run(lambda: models.models_preview(mid, "shot.png"))
    assert "Nothing was attached" in str(caught.value)
    assert manyfold.models[mid]["files"][manyfold.file_id(mid, SHOT_NAME)]["data"] == b"\x89PNG\r\n\x1a\nsomething else"
    assert writes(manyfold) == [] and "write upload" not in manyfold.token_requests


def test_preview_is_off_unless_saving_is_enabled(manyfold, tmp_path):
    mid = manyfold.add_model("Bracket")
    put(tmp_path, "shot.png")
    with pytest.raises(core.ToolError, match="switched off") as caught:
        run(lambda: models.models_preview(mid, "shot.png"))
    assert "MANYFOLD_SAVE_ENABLED=true" in str(caught.value) and "Nothing was attached" in str(caught.value)
    assert manyfold.log == [] and manyfold.token_requests == []


def test_preview_needs_a_model_that_exists_and_writes_nothing_otherwise(manyfold, saving, tmp_path):
    put(tmp_path, "shot.png")
    with pytest.raises(core.ToolError, match="no model") as caught:
        run(lambda: models.models_preview("bcdfghjklmnp", "shot.png"))
    assert "Nothing was attached" in str(caught.value)
    assert writes(manyfold) == [] and manyfold.token_requests == ["read"]


def bad_files(tmp_path):
    put(tmp_path, "notes.txt", b"plain text")
    put(tmp_path, "photo.png", b"\xff\xd8\xff\xe0 synthetic jpeg")
    put(tmp_path, "broken.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 40)
    put(tmp_path, "cut.png", SHOT[:-20])
    put(tmp_path, "wide.png", png((models.MAX_PREVIEW_SIDE + 1, 1), mode="1"))
    put(tmp_path, "real.png")
    os.symlink(tmp_path / "real.png", tmp_path / "link.png")
    (tmp_path / "folder.png").mkdir()


@pytest.mark.parametrize("model_id, file, message", [
    ("../admin", "real.png", "model_id"),
    ("bcdfghjklmnp", "", "file must be the plain name"),
    ("bcdfghjklmnp", "../real.png", "file must be the plain name"),
    ("bcdfghjklmnp", "sub/real.png", "file must be the plain name"),
    ("bcdfghjklmnp", ".real.png", "file must be the plain name"),
    ("bcdfghjklmnp", "missing.png", "no file named 'missing.png' in the workspace"),
    ("bcdfghjklmnp", " real.png ", "file must be the plain name"),
    ("bcdfghjklmnp", "REAL.png", "no file named 'REAL.png' in the workspace"),
    ("bcdfghjklmnp", "notes.txt", "must be a .png"),
    ("bcdfghjklmnp", "photo.png", "is not a PNG"),
    ("bcdfghjklmnp", "broken.png", "not a valid PNG image"),
    ("bcdfghjklmnp", "cut.png", "not a valid PNG image"),
    ("bcdfghjklmnp", "wide.png", "too large"),
    ("bcdfghjklmnp", "link.png", "not a regular file"),
    ("bcdfghjklmnp", "folder.png", "not a regular file"),
])
def test_preview_refuses_a_bad_file_before_any_request(manyfold, saving, tmp_path, model_id, file, message):
    bad_files(tmp_path)
    with pytest.raises(core.ToolError, match=message) as caught:
        run(lambda: models.models_preview(model_id, file))
    assert "Nothing was attached" in str(caught.value) or message == "model_id"
    assert manyfold.log == [] and manyfold.token_requests == []


def test_preview_bounds_bytes_and_pixels(manyfold, saving, tmp_path, monkeypatch):
    put(tmp_path, "shot.png")
    monkeypatch.setattr(models, "MAX_PREVIEW_BYTES", len(SHOT) - 1)
    with pytest.raises(core.ToolError, match="larger than"):
        run(lambda: models.models_preview("bcdfghjklmnp", "shot.png"))
    monkeypatch.setattr(models, "MAX_PREVIEW_BYTES", len(SHOT))
    monkeypatch.setattr(models, "MAX_PREVIEW_PIXELS", 11)
    with pytest.raises(core.ToolError, match="too large"):
        run(lambda: models.models_preview("bcdfghjklmnp", "shot.png"))
    assert manyfold.log == [] and manyfold.token_requests == []


def test_a_refused_attach_adds_nothing_and_is_not_retried(manyfold, saving, tmp_path):
    mid = manyfold.add_model("Bracket")
    put(tmp_path, "shot.png")
    manyfold.attach_status = 403
    with pytest.raises(core.ToolError, match="NOT ATTACHED") as caught:
        run(lambda: models.models_preview(mid, "shot.png"))
    assert "HTTP 403" in str(caught.value) and "Nothing was added" in str(caught.value)
    assert len(manyfold.requests("POST", f"/models/{mid}/model_files")) == 1 and manyfold.names(mid) == []


def test_an_unclear_attach_is_settled_by_one_read_back(manyfold, saving, tmp_path):
    mid = manyfold.add_model("Bracket")
    put(tmp_path, "shot.png")
    manyfold.attach_status = 500  # Manyfold still runs the job
    text = run(lambda: models.models_preview(mid, "shot.png"))
    assert text.startswith(f"Attached {SHOT_NAME} ") and "HTTP 500" in text
    assert len(manyfold.requests("POST", f"/models/{mid}/model_files")) == 1


def test_no_bytes_after_an_unclear_attach_is_unknown_with_a_read_only_next_step(manyfold, saving, tmp_path):
    mid = manyfold.add_model("Bracket")
    put(tmp_path, "shot.png")
    manyfold.attach_status = 502
    manyfold.never = {".png"}
    with pytest.raises(core.ToolError) as caught:
        run(lambda: models.models_preview(mid, "shot.png"))
    message = str(caught.value)
    assert message.startswith("UNKNOWN:") and all(s in message for s in (SHOT_NAME, mid, "HTTP 502"))
    assert f'models_verify(model_id="{mid}", file="{SHOT_NAME}", expected="{sha(SHOT)}")' in message
    assert "call models_preview again" not in message and "not in the model" not in message
    assert len(manyfold.requests("POST", f"/models/{mid}/model_files")) == 1
    assert len(manyfold.requests("GET", f"/models/{mid}/raw/{SHOT_NAME}")) == 2  # before and after, no polling


def test_changed_bytes_after_the_attach_are_a_mismatch(manyfold, saving, tmp_path):
    mid = manyfold.add_model("Bracket")
    put(tmp_path, "shot.png")
    manyfold.corrupt = {".png"}
    with pytest.raises(core.ToolError, match="UNKNOWN") as caught:
        run(lambda: models.models_preview(mid, "shot.png"))
    assert "MISMATCH" in str(caught.value)
    assert f'models_verify(model_id="{mid}", file="{SHOT_NAME}", expected="{sha(SHOT)}")' in str(caught.value)
    assert len(manyfold.requests("POST", f"/models/{mid}/model_files")) == 1


@pytest.mark.parametrize("location", ["http://[", "", "/models/some-other-model/model_files/unrelated"])
def test_optional_attach_location_cannot_stop_readback(manyfold, saving, tmp_path, location):
    mid = manyfold.add_model("Bracket")
    put(tmp_path, "shot.png")
    manyfold.after_attach_location = location
    text = run(lambda: models.models_preview(mid, "shot.png"))
    assert "read back and matches" in text and sha(SHOT) in text
    assert "Nothing else" not in text and "unrelated" not in text
    assert len(manyfold.requests("POST", f"/models/{mid}/model_files")) == 1
    assert len(manyfold.requests("GET", f"/models/{mid}/raw/{SHOT_NAME}")) == 3  # before, after attach, after selection


def test_client_error_after_a_successful_attach_is_resolved_by_one_readback(manyfold, saving, tmp_path):
    mid = manyfold.add_model("Bracket")
    put(tmp_path, "shot.png")
    manyfold.after_attach_status = 406  # content negotiation happens after the synchronous add
    text = run(lambda: models.models_preview(mid, "shot.png"))
    assert "read back and matches" in text and "HTTP 406" in text
    assert len(manyfold.requests("POST", f"/models/{mid}/model_files")) == 1
    raw = f"/models/{mid}/raw/{SHOT_NAME}"
    attach = f"/models/{mid}/model_files"
    select = f"/models/{mid}"
    relevant = [(e["method"], e["path"]) for e in manyfold.log
                if e["path"] == raw or (e["method"], e["path"]) in [("POST", attach), ("PATCH", select)]]
    assert relevant == [("GET", raw), ("POST", attach), ("GET", raw), ("PATCH", select), ("GET", raw)]


def test_read_auth_failure_after_attach_is_unknown_not_an_invitation_to_retry(manyfold, saving, tmp_path, monkeypatch):
    mid = manyfold.add_model("Bracket")
    put(tmp_path, "shot.png")
    original = services._manyfold_headers
    readback_attempts = 0

    async def headers():
        nonlocal readback_attempts
        if manyfold.requests("POST", f"/models/{mid}/model_files"):
            readback_attempts += 1
            raise core.ToolError("synthetic token refresh failure (do not include details)")
        return await original()

    monkeypatch.setattr(services, "_manyfold_headers", headers)
    with pytest.raises(core.ToolError, match="UNKNOWN") as caught:
        run(lambda: models.models_preview(mid, "shot.png"))
    message = str(caught.value)
    assert f'models_verify(model_id="{mid}", file="{SHOT_NAME}", expected="{sha(SHOT)}")' in message
    assert "Nothing was attached" not in message and "do not include details" not in message
    assert readback_attempts == 1 and len(manyfold.requests("POST", f"/models/{mid}/model_files")) == 1
    assert manyfold.names(mid) == [SHOT_NAME]


def test_preview_waits_for_nothing_while_another_heavy_call_runs(manyfold, saving, tmp_path):
    from lab_mcp import sculta as real

    mid = manyfold.add_model("Bracket")
    put(tmp_path, "shot.png")
    assert real._HEAVY.acquire(blocking=False)
    try:
        with pytest.raises(core.ToolError, match="busy"):
            run(lambda: models.models_preview(mid, "shot.png"))
    finally:
        real._HEAVY.release()
    assert manyfold.log == []


def test_models_preview_is_exported_for_registration_but_the_three_tools_stay_as_they_are():
    import asyncio
    import inspect

    assert asyncio.iscoroutinefunction(models.models_preview)
    assert list(inspect.signature(models.models_preview).parameters) == ["model_id", "file"]
    doc = inspect.getdoc(models.models_preview)
    assert len(doc) < 1200 and "MANYFOLD_SAVE_ENABLED=true" in doc
    assert [fn.__name__ for fn in models.MODEL_TOOLS] == ["models_search", "models_get", "models_save"]
