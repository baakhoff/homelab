"""Importing an existing STL or 3MF as a package with provenance instead of
editable source, against the fake Manyfold of test_packages.py.

models_package_save takes source="" and provenance={original_url, author,
license, original_sha256} for exactly one workspace .stl or .3mf. The checks
of the file, the provenance and the preview are in
test_package_import_checks.py; here the whole save and models_package_verify
run on loopback, together with design packages saved the original way. All
data is made up; the original address is text only and never contacted.

Run from images/lab-mcp:  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. uv run --offline --no-project --python 3.13 --with-requirements requirements.txt --with pytest --with reportlab python -B -m pytest -q -p no:cacheprovider -rs tests/test_package_import.py
"""

import asyncio
import inspect
import json
import os
import zipfile

import pytest
from mcp.server.mcpserver import MCPServer
from test_package_import_checks import (
    ASCII_STL, INCH_3MF, ROOT_ONLY_3MF, THREE_MF, UNTYPED_3MF, URL, flipped, picture, three_mf,
)
from test_packages import (  # noqa: F401  (manyfold and packaging are fixtures)
    PACKAGE_REV, PARAMS, QA, SHOT, SRC, STEM, STEP, STL, call_in, canonical, forge, manyfold, packaging, sha, verify,
)
from test_models import HOSTS, run

from lab_mcp import app, core, models, package_import, packages, tools

VIEW = picture()
AUTHOR = "A. Maker (synthetic)"
LICENSE = "CC-BY-4.0"
REV = "p20261216T090000Z-0a1b2c3d"
IMPORT = "lab-mcp.package-import/1"
AS_FILE = "as-file"  # an import keeps the file's own units; only a design package says mm


@pytest.fixture
def workspace(tmp_path):
    files = {
        "view.png": VIEW, "shot.png": SHOT, "flat.png": picture(flat=True), "tiny.png": picture(32, 32),
        "bracket.stl": STL, "ascii.stl": ASCII_STL, "bracket.3mf": THREE_MF, "bracket.step": STEP,
        "damaged.3mf": flipped(three_mf(method=zipfile.ZIP_STORED), b"<resources>"),
        "archive.3mf": three_mf([("readme.txt", b"synthetic\n")]), "cut.stl": STL[:-1],
        "provenance.stl": STL, "other.stl": STL[:80] + (2).to_bytes(4, "little") + bytes(100),
        "rootonly.3mf": ROOT_ONLY_3MF, "untyped.3mf": UNTYPED_3MF, "inch.3mf": INCH_3MF,
    }
    for name, data in files.items():
        (tmp_path / name).write_bytes(data)
    return tmp_path


def given(data: bytes = STL, **changes) -> dict:
    found = {"original_url": URL, "author": AUTHOR, "license": LICENSE, "original_sha256": sha(data)}
    found.update(changes)
    return found


def save_import(**changes) -> str:
    args = {"name": "Wall bracket", "source": "", "preview": "view.png", "exports": ["bracket.stl"], "provenance": given()}
    args.update(changes)
    return run(lambda: packages.models_package_save(**args))


def refused_import(**changes) -> str:
    with pytest.raises(core.ToolError) as caught:
        save_import(**changes)
    return str(caught.value)


def record(rev: str, data: bytes = STL, label: str = "bracket", ext: str = "stl", **changes) -> dict:
    found = {
        "format": "lab-mcp.provenance/1", "original_url": URL, "author": AUTHOR, "license": LICENSE,
        "original_sha256": sha(data), "original_bytes": len(data), "export": f"{STEM}.{rev}.{label}.{ext}",
        "checked": ["original_sha256"],
    }
    found.update(changes)
    return found


def imported(rev: str, data: bytes = STL, label: str = "bracket", ext: str = "stl") -> dict[str, tuple[str, bytes]]:
    """Every content file of an import as save_import() makes it: name -> (role, bytes)."""
    return {
        f"{STEM}.{rev}.provenance.txt": ("provenance", canonical(record(rev, data, label, ext))),
        f"{STEM}.{rev}.params.txt": ("params", b"{}\n"),
        f"{STEM}.{rev}.qa.txt": ("qa", b"{}\n"),
        f"{STEM}.{rev}.preview.png": ("preview", VIEW),
        f"{STEM}.{rev}.{label}.{ext}": ("export", data),
    }


def forge_import(fake, mid: str, rev: str = REV, change=None, change_record=None, files=None) -> str:
    """Write an import into the fake directly, as packages.md documents it; the manifest's sha256 back."""
    files = dict(imported(rev)) if files is None else files
    if change_record:
        name = f"{STEM}.{rev}.provenance.txt"
        files[name] = ("provenance", change_record(record(rev)))
    entries = []
    for name, (role, data) in files.items():
        fake.store(mid, name, data)
        entries.append({"role": role, "name": name, "bytes": len(data), "sha256": sha(data)})
    manifest = {"format": IMPORT, "model": mid, "revision": rev, "name": "Wall bracket", "stem": STEM, "units": AS_FILE, "files": entries}
    if change:
        change(manifest)
    body = canonical(manifest)
    fake.store(mid, f"{STEM}.{rev}.manifest.txt", body)
    return sha(body)


def other_writes(fake) -> list[dict]:
    """Write requests other than tus uploads, creating a model and attaching files: none may change a cover."""
    return [
        e for e in fake.writes()
        if not e["path"].startswith("/upload") and e["path"] != "/models" and not e["path"].endswith("/model_files")
    ]


# --- the tool's shape stays compatible ---------------------------------------------------


def test_the_original_arguments_keep_their_order_and_defaults_and_provenance_comes_last():
    found = inspect.signature(packages.models_package_save).parameters
    assert list(found) == ["name", "source", "preview", "exports", "params", "qa", "model_id", "tags", "provenance"]
    assert [found[n].default for n in ("params", "qa", "model_id", "tags", "provenance")] == [None, None, "", None, None]
    assert all(found[n].default is inspect.Parameter.empty for n in ("name", "source", "preview", "exports"))
    assert "provenance" in packages.models_package_save.__doc__ and "another writer" in packages.models_package_save.__doc__
    assert "MANYFOLD_PACKAGE_SAVE_ENABLED=true" in packages.models_package_save.__doc__


def test_the_tool_list_adds_provenance_as_an_optional_object():
    server = MCPServer("lab")
    for fn in tools.TOOLS:
        server.tool(structured_output=False)(app._logged(fn))
    save = {tool.name: tool for tool in asyncio.run(server.list_tools())}["models_package_save"]
    assert set(save.input_schema["required"]) == {"name", "source", "preview", "exports"}
    assert "provenance" in save.input_schema["properties"]


def test_a_switched_off_import_logs_sizes_only(monkeypatch, capsys):
    monkeypatch.setenv("MANYFOLD_SAVE_ENABLED", "true")
    monkeypatch.setenv("MANYFOLD_PACKAGE_SAVE_ENABLED", "false")
    secret = {"original_url": "https://secret-host.example.test/secret-path", "author": "Secret Maker",
              "license": "Secret-License", "original_sha256": "5" * 64}
    with pytest.raises(core.ToolError):
        asyncio.run(app._logged(packages.models_package_save)(
            name="Secret Bracket", source="", preview="secret-prev.png", exports=["secret-a.stl"], provenance=secret,
        ))
    output = capsys.readouterr().out
    line = json.loads(output)
    assert line["args"]["provenance"] == "<4 items>" and line["run"] == {"failure_kind": "disabled"}
    assert not any(word in output for word in ("secret-host", "secret-path", "Secret Maker", "Secret-License", "5" * 64))


# --- the switches ------------------------------------------------------------------------------


@pytest.mark.parametrize("switches", [
    {},
    {"MANYFOLD_SAVE_ENABLED": "true"},
    {"MANYFOLD_PACKAGE_SAVE_ENABLED": "true"},
    {"MANYFOLD_SAVE_ENABLED": "true", "MANYFOLD_PACKAGE_SAVE_ENABLED": "1"},
], ids=["none", "save-only", "package-only", "not-true"])
def test_an_import_is_off_unless_both_switches_are_true(manyfold, workspace, monkeypatch, switches):
    for name, value in switches.items():
        monkeypatch.setenv(name, value)
    message = refused_import()
    assert "MANYFOLD_PACKAGE_SAVE_ENABLED=true" in message and "Nothing was saved" in message
    assert manyfold.log == [] and manyfold.token_requests == [] and manyfold.models == {}


# --- importing -------------------------------------------------------------------------------------


def test_a_new_model_gets_an_import_with_provenance_instead_of_source(manyfold, workspace, packaging):
    out = save_import(tags=["bracket"])
    rev = PACKAGE_REV.search(out)[0]
    (mid,) = manyfold.models
    stored = manyfold.stored(mid)
    expected = imported(rev)
    manifest_name = f"{STEM}.{rev}.manifest.txt"
    assert set(stored) == set(expected) | {manifest_name}
    assert all(stored[name] == data for name, (_, data) in expected.items())
    assert not any(name.endswith(".source.txt") for name in stored)
    manifest = json.loads(stored[manifest_name])
    assert stored[manifest_name] == canonical(manifest)
    assert {k: manifest[k] for k in ("format", "model", "revision", "name", "stem", "units")} == {
        "format": IMPORT, "model": mid, "revision": rev, "name": "Wall bracket", "stem": STEM, "units": AS_FILE,
    }
    assert sorted((e["role"], e["name"], e["bytes"], e["sha256"]) for e in manifest["files"]) == sorted(
        (role, name, len(data), sha(data)) for name, (role, data) in expected.items()
    )
    assert out.startswith(f"Saved package {rev} as a new model 'Wall bracket' [id {mid}]")
    assert "an existing .stl file imported with provenance instead of editable source" in out
    assert 'units "as-file"' in out and "never converted" in out
    assert "recorded as given" in out and repr(URL) in out and "never fetched" in out
    assert "Not checked: the author, the license, the address" in out and "whether the preview shows this model" in out
    assert f"original_sha256 {sha(STL)}" in out
    assert call_in(out) == (mid, rev, sha(stored[manifest_name]))
    assert manyfold.models[mid]["tags"] == ["bracket"] and manyfold.ignored == []
    # The manifest went up last, after every content file was read back.
    uploads = manyfold.uploaded()
    assert uploads[-1] == manifest_name and sorted(uploads[:-1]) == sorted(expected)
    # The same tokens and requests as a design package: nothing deleted, replaced or made a cover.
    assert manyfold.token_requests == ["read", "write upload"]
    assert other_writes(manyfold) == [] and not manyfold.requests("DELETE") and not manyfold.requests("PUT")
    # The original address is text in the record only; it is never requested.
    assert set(HOSTS) <= {"127.0.0.1"}
    assert not any("published.example.test" in e["path"] or "published.example.test" in json.dumps(e["query"]) for e in manyfold.log)
    report = verify(*call_in(out))
    assert report.startswith(f"VERIFIED: package {rev} of model 'Wall bracket' [id {mid}]")
    assert report.count(": match, ") == 6 and "recorded as given" in report and repr(URL) in report


def test_an_ascii_stl_and_a_3mf_import_beside_a_design_package_in_one_model(manyfold, workspace, packaging):
    mid = manyfold.add_model("Wall bracket", files=[("photo.png", SHOT)])
    design = run(lambda: packages.models_package_save(
        "Wall bracket", SRC, "shot.png", ["bracket.stl", "bracket.step"], PARAMS, QA, mid,
    ))
    before = {fid: dict(f) for fid, f in manyfold.models[mid]["files"].items()}
    first = save_import(model_id=mid, exports=["ascii.stl"], provenance=given(ASCII_STL), qa={"watertight": True})
    second = save_import(model_id=mid, exports=["bracket.3mf"], provenance=given(THREE_MF), params={"scale": 1})
    assert "added to the existing model 'Wall bracket'" in first and ".3mf file imported" in second
    files = manyfold.models[mid]["files"]
    assert all(files[fid] == f for fid, f in before.items())
    assert len(files) == 1 + 7 + 6 + 6
    rev = PACKAGE_REV.search(second)[0]
    assert manyfold.stored(mid)[f"{STEM}.{rev}.bracket.3mf"] == THREE_MF
    assert manyfold.stored(mid)[f"{STEM}.{rev}.params.txt"] == b'{"scale":1}\n'
    for out in (design, first, second):
        assert verify(*call_in(out)).startswith("VERIFIED: ")
    assert "recorded as given" not in verify(*call_in(design))


def test_an_empty_provenance_object_keeps_the_original_design_package(manyfold, workspace, packaging):
    out = run(lambda: packages.models_package_save(
        "Wall bracket", SRC, "shot.png", ["bracket.stl"], provenance={},
    ))
    mid, rev, _ = call_in(out)
    stored = manyfold.stored(mid)
    assert json.loads(stored[f"{STEM}.{rev}.manifest.txt"])["format"] == "lab-mcp.package/1"
    assert stored[f"{STEM}.{rev}.source.txt"] == SRC.encode() and "recorded as given" not in out


def test_an_export_named_provenance_gets_a_label_of_its_own(manyfold, workspace, packaging):
    out = save_import(exports=["provenance.stl"])
    mid, rev, digest = call_in(out)
    assert f"{STEM}.{rev}.export-provenance.stl" in manyfold.stored(mid)
    assert verify(mid, rev, digest).startswith("VERIFIED: ")


def test_the_bytes_checked_are_the_bytes_uploaded(manyfold, workspace, packaging, monkeypatch):
    real = package_import.check_model

    def swap_then_check(ext, data):
        (workspace / "bracket.stl").write_bytes(STL[:-1] + b"!")  # the workspace file changes after it was read
        return real(ext, data)

    monkeypatch.setattr(package_import, "check_model", swap_then_check)
    out = save_import()
    mid, rev, digest = call_in(out)
    assert manyfold.stored(mid)[f"{STEM}.{rev}.bracket.stl"] == STL
    assert verify(mid, rev, digest).startswith("VERIFIED: ")


INPUT_CASES = {
    "source-and-provenance": ({"source": SRC}, "either source", ""),
    "whitespace-source": ({"source": " "}, "either source", ""),
    "provenance-text": ({"provenance": URL}, "provenance must be a JSON object", ""),
    "missing-license": ({"provenance": {k: v for k, v in given().items() if k != "license"}}, "missing: license", ""),
    "extra-field": ({"provenance": {**given(), "api_key": "hidden-value"}}, "1 other field", "hidden-value"),
    "query": ({"provenance": given(original_url=URL + "?token=hidden-value")}, "original_url", "hidden-value"),
    "userinfo": ({"provenance": given(original_url=URL.replace("https://", "https://me:hidden-value@"))}, "original_url", "hidden-value"),
    "fragment": ({"provenance": given(original_url=URL + "#hidden-value")}, "original_url", "hidden-value"),
    "file-url": ({"provenance": given(original_url="file:///hidden-value")}, "original_url", "hidden-value"),
    "author-lines": ({"provenance": given(author="a\nb")}, "author must be one line", ""),
    "license-blank": ({"provenance": given(license=" ")}, "license must be one line", ""),
    "bad-digest": ({"provenance": given(original_sha256="xyz")}, "must be a sha256", ""),
    "other-digest": ({"provenance": given(STL + b"x")}, "does not match 'bracket.stl'", ""),
    "two-files": ({"exports": ["bracket.stl", "ascii.stl"]}, "exactly one file", ""),
    "no-file": ({"exports": []}, "exactly one file", ""),
    "step": ({"exports": ["bracket.step"], "provenance": given(STEP)}, ".stl or .3mf", ""),
    "folder": ({"exports": ["sub/bracket.stl"]}, "plain name", ""),
    "missing": ({"exports": ["missing.stl"]}, "no file named", ""),
    "cut-stl": ({"exports": ["cut.stl"], "provenance": given(STL[:-1])}, "not a complete STL", ""),
    "plain-zip": ({"exports": ["archive.3mf"], "provenance": given(three_mf([("readme.txt", b"synthetic\n")]))}, "not a complete 3MF", ""),
    "3mf-model-root-only": ({"exports": ["rootonly.3mf"], "provenance": given(ROOT_ONLY_3MF)}, "one <resources> and then one <build>", ""),
    "3mf-model-untyped": ({"exports": ["untyped.3mf"], "provenance": given(UNTYPED_3MF)}, "3D model content type", ""),
    "flat-preview": ({"preview": "flat.png"}, "one flat colour", ""),
    "tiny-preview": ({"preview": "tiny.png"}, "at least 64 px", ""),
    "no-preview": ({"preview": "missing.png"}, "preview", ""),
    "params-text": ({"params": "x=1"}, "params must be a JSON object", ""),
    "tags-on-existing": ({"model_id": "bcdfghjklmnp", "tags": ["x"]}, "tags can only", ""),
}


@pytest.mark.parametrize("case", INPUT_CASES, ids=list(INPUT_CASES))
def test_import_inputs_are_checked_before_anything_is_sent(manyfold, workspace, packaging, case):
    changes, expected, hidden = INPUT_CASES[case]
    message = refused_import(**changes)
    assert expected in message and "othing was saved" in message
    assert not hidden or hidden not in message
    assert manyfold.log == [] and manyfold.token_requests == [] and manyfold.models == {}


def test_a_damaged_3mf_with_its_own_digest_is_refused_before_anything_is_sent(manyfold, workspace, packaging):
    data = (workspace / "damaged.3mf").read_bytes()
    message = refused_import(exports=["damaged.3mf"], provenance=given(data))
    assert "not a complete 3MF" in message and "damaged" in message and "othing was saved" in message
    assert manyfold.log == [] and manyfold.token_requests == []


def test_an_inch_3mf_is_kept_byte_for_byte_and_not_labelled_mm(manyfold, workspace, packaging):
    out = save_import(exports=["inch.3mf"], provenance=given(INCH_3MF))
    mid, rev, digest = call_in(out)
    stored = manyfold.stored(mid)
    assert stored[f"{STEM}.{rev}.inch.3mf"] == INCH_3MF
    assert json.loads(stored[f"{STEM}.{rev}.manifest.txt"])["units"] == AS_FILE
    assert verify(mid, rev, digest).startswith(f"VERIFIED: package {rev}")


def test_a_linked_file_is_refused(manyfold, workspace, packaging):
    os.symlink(workspace / "bracket.stl", workspace / "link.stl")
    assert "regular file" in refused_import(exports=["link.stl"])
    assert manyfold.log == []


def test_the_file_is_read_within_the_package_budget(manyfold, workspace, packaging, monkeypatch):
    monkeypatch.setattr(packages, "MAX_PACKAGE_BYTES", len(STL) + package_import.MAX_RECORD_BYTES)
    assert "still free in the package" in refused_import()
    assert manyfold.log == [] and manyfold.token_requests == []


def test_a_3mf_beyond_the_part_limit_is_refused_before_anything_is_sent(manyfold, workspace, packaging, monkeypatch):
    monkeypatch.setattr(package_import, "MAX_3MF_PARTS", 2)
    message = refused_import(exports=["bracket.3mf"], provenance=given(THREE_MF))
    assert "more than 2 parts" in message and manyfold.log == []


@pytest.mark.parametrize("taken", [f"{STEM}.{REV}.provenance.txt", f"{STEM.upper()}.{REV}.PROVENANCE.TXT", f"{STEM}.{REV}.bracket.stl"])
def test_a_taken_name_stops_the_import_before_uploading(manyfold, workspace, packaging, monkeypatch, taken):
    monkeypatch.setattr(packages, "_package_tag", lambda: REV)
    original = b"someone else's bytes\n"
    mid = manyfold.add_model("Wall bracket", files=[(taken, original)])
    message = refused_import(model_id=mid)
    assert message.startswith("NOT SAVED:") and "already has a file named" in message and "Nothing was uploaded" in message
    assert manyfold.uploaded() == [] and manyfold.writes() == [] and manyfold.stored(mid) == {taken: original}


def test_an_import_that_reads_back_different_gets_no_manifest(manyfold, workspace, packaging):
    manyfold.corrupt.add(".bracket.stl")
    message = refused_import()
    assert message.startswith("NOT SAVED:") and "MISMATCH" in message and "manifest was not uploaded" in message
    assert "save again" not in message.lower()
    assert not any(name.endswith(".manifest.txt") for name in manyfold.uploaded())
    (mid,) = manyfold.models
    rev = PACKAGE_REV.search(message)[0]
    later = verify(mid, rev, "0" * 64)
    assert later.startswith("NOT VERIFIED:") and "manifest: absent" in later


def test_a_late_manifest_is_pending_and_the_import_verifies_once_it_arrives(manyfold, workspace, packaging, monkeypatch):
    monkeypatch.setattr(models, "SAVE_WAIT_SECONDS", 0.5)
    manyfold.held.add(".manifest.txt")
    message = refused_import()
    assert message.startswith("PENDING:") and "it was not sent again" in message
    mid, rev, digest = call_in(message)
    assert manyfold.attaches(mid) == [[f"{STEM}.{rev}.manifest.txt"]]
    assert verify(mid, rev, digest).startswith("NOT VERIFIED:")
    manyfold.release()
    report = verify(mid, rev, digest)
    assert report.startswith(f"VERIFIED: package {rev}") and "recorded as given" in report


def test_an_unclear_new_model_is_unknown_and_nothing_is_sent_again(manyfold, workspace, packaging):
    manyfold.create_status = 500
    message = refused_import()
    assert message.startswith("UNKNOWN:") and "not repeated" in message and "save again" not in message.lower()
    rev = PACKAGE_REV.search(message)[0]
    assert manyfold.writes()[-1]["path"] == "/models"
    assert sorted(manyfold.uploaded()) == sorted(imported(rev))


def test_unclear_attach_answers_are_settled_by_reading_back(manyfold, workspace, packaging):
    mid = manyfold.add_model("Wall bracket")
    manyfold.answers = {"": 502}
    out = save_import(model_id=mid)
    assert out.startswith("Saved package") and "only reading back tells" in out
    rev = PACKAGE_REV.search(out)[0]
    assert manyfold.attaches(mid) == [list(imported(rev)), [f"{STEM}.{rev}.manifest.txt"]]


# --- verifying an import --------------------------------------------------------------------------


def test_a_forged_import_in_the_documented_format_verifies_and_reads_only(manyfold):
    mid = manyfold.add_model("Wall bracket")
    digest = forge_import(manyfold, mid)
    report = verify(mid, REV, digest)
    assert report.startswith(f"VERIFIED: package {REV}") and "recorded as given" in report
    assert f"- provenance {STEM}.{REV}.provenance.txt: match" in report
    assert manyfold.token_requests == ["read"] and all(e["method"] in ("GET", "HEAD") for e in manyfold.log)


RECORD_FORGERIES = {
    "other-digest": lambda r: canonical({**r, "original_sha256": "1" * 64}),
    "other-export": lambda r: canonical({**r, "export": f"{STEM}.{REV}.other.stl"}),
    "claims-license-checked": lambda r: canonical({**r, "checked": ["original_sha256", "license"]}),
    "secret-url": lambda r: canonical({**r, "original_url": URL + "?token=x"}),
    "spaced": lambda r: (json.dumps(r, indent=1) + "\n").encode(),
}


@pytest.mark.parametrize("forgery", RECORD_FORGERIES, ids=list(RECORD_FORGERIES))
def test_a_record_that_is_pinned_but_wrong_is_not_verified(manyfold, forgery):
    mid = manyfold.add_model("Wall bracket")
    report = verify(mid, REV, forge_import(manyfold, mid, change_record=RECORD_FORGERIES[forgery]))
    assert report.startswith("NOT VERIFIED:") and "not a valid provenance record" in report
    assert "recorded as given" not in report


def export_to(ext: str, data: bytes):
    def change(m):
        entry = next(e for e in m["files"] if e["role"] == "export")
        entry.update(name=entry["name"].rsplit(".", 1)[0] + f".{ext}", bytes=len(data), sha256=sha(data))
    return change


MANIFEST_FORGERIES = {
    "two-exports": lambda m: m["files"].append({"role": "export", "name": f"{STEM}.{REV}.second.stl", "bytes": len(STL), "sha256": sha(STL)}),
    "step-export": export_to("step", STEP),
    "source-instead": lambda m: next(e for e in m["files"] if e["role"] == "provenance").update(role="source"),
    "no-provenance": lambda m: m.update(files=[e for e in m["files"] if e["role"] != "provenance"]),
    "design-format": lambda m: m.update(format="lab-mcp.package/1"),
    "large-record": lambda m: next(e for e in m["files"] if e["role"] == "provenance").update(bytes=package_import.MAX_RECORD_BYTES + 1),
    "units-mm": lambda m: m.update(units="mm"),
    "units-blank": lambda m: m.update(units=""),
}


@pytest.mark.parametrize("forgery", MANIFEST_FORGERIES, ids=list(MANIFEST_FORGERIES))
def test_an_import_manifest_outside_its_format_is_not_verified(manyfold, forgery):
    mid = manyfold.add_model("Wall bracket")
    report = verify(mid, REV, forge_import(manyfold, mid, change=MANIFEST_FORGERIES[forgery]))
    assert report.startswith("NOT VERIFIED:") and "not a valid package manifest" in report


def test_a_design_manifest_listing_provenance_is_still_not_verified(manyfold):
    def provenance_for_source(m):
        next(e for e in m["files"] if e["role"] == "source").update(role="provenance")

    mid = manyfold.add_model("Wall bracket")
    report = verify(mid, REV, forge(manyfold, mid, REV, provenance_for_source))
    assert report.startswith("NOT VERIFIED:") and "not a valid package manifest" in report


def test_a_design_manifest_in_file_units_is_not_verified(manyfold):
    mid = manyfold.add_model("Wall bracket")
    report = verify(mid, REV, forge(manyfold, mid, REV, lambda m: m.update(units=AS_FILE)))
    assert report.startswith("NOT VERIFIED:") and "not a valid package manifest" in report


def test_a_design_package_in_the_original_format_still_verifies_without_provenance(manyfold):
    mid = manyfold.add_model("Wall bracket")
    report = verify(mid, REV, forge(manyfold, mid, REV))
    assert report.startswith(f"VERIFIED: package {REV}") and "provenance" not in report


def test_an_imported_file_replaced_later_is_caught(manyfold):
    mid = manyfold.add_model("Wall bracket")
    digest = forge_import(manyfold, mid)
    manyfold.store(mid, f"{STEM}.{REV}.bracket.stl", STL[:-1] + b"!")
    report = verify(mid, REV, digest)
    assert report.startswith("NOT VERIFIED:") and "MISMATCH" in report and "recorded as given" not in report


def test_an_unreadable_record_is_neither_confirmed_nor_ruled_out(manyfold):
    mid = manyfold.add_model("Wall bracket")
    digest = forge_import(manyfold, mid)
    manyfold.faults[".provenance.txt"] = 500
    report = verify(mid, REV, digest)
    assert report.startswith("NOT VERIFIED:") and "unreadable" in report and "HTTP 500" in report


def test_a_record_with_more_bytes_than_listed_is_not_read_in_full(manyfold):
    mid = manyfold.add_model("Wall bracket")
    digest = forge_import(manyfold, mid)
    manyfold.store(mid, f"{STEM}.{REV}.provenance.txt", canonical(record(REV)) + b" " * 100)
    report = verify(mid, REV, digest)
    assert report.startswith("NOT VERIFIED:") and "more bytes than" in report


def listed_record_bytes(change: int):
    def listed(m):
        next(e for e in m["files"] if e["role"] == "provenance")["bytes"] += change
    return listed


def test_a_record_listed_longer_than_it_is_is_a_mismatch_and_not_used(manyfold):
    mid = manyfold.add_model("Wall bracket")
    assert verify(mid, REV, forge_import(manyfold, mid)).startswith("VERIFIED: ")
    report = verify(mid, REV, forge_import(manyfold, mid, change=listed_record_bytes(+1)))
    assert report.startswith("NOT VERIFIED:") and f"- provenance {STEM}.{REV}.provenance.txt: MISMATCH" in report
    assert "recorded as given" not in report and manyfold.writes() == []


def test_a_record_listed_shorter_than_it_is_is_not_read_in_full_or_used(manyfold):
    mid = manyfold.add_model("Wall bracket")
    report = verify(mid, REV, forge_import(manyfold, mid, change=listed_record_bytes(-1)))
    assert report.startswith("NOT VERIFIED:") and "more bytes than" in report
    assert "recorded as given" not in report and manyfold.writes() == []
