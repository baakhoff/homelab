"""The HTTP checks, run over loopback against a stand-in worker.

worker_checks.py is what CI runs against the real worker in the image.
These tests prove each check passes on a worker that keeps the contract and
fails on one that gets that one thing wrong, so a green CI run means the
worker answered, not that a check was too loose to notice.

The STEP checks reopen files with the CAD kernel (OCP), so these tests need
it: CI runs them inside the image. Without OCP they fail; none skips.
"""

from __future__ import annotations

import re
import socket
import sys
import time

import pytest

import worker_checks as wc
from fake_worker import (
    MODEL_TYPE, RELS_TYPE, START_PART, THUMBNAIL, FakeWorker, box_triangles, content_types, model_xml,
    opc_package, png_bytes, root_rels, step_bytes, step_dangling, step_open_shell, stl_bytes, threemf_bytes,
)

LO, HI = (-5.0, -10.0, -1.5), (5.0, 10.0, 1.5)


def worker(fake, timeout=5.0):
    return wc.Worker(fake.url, timeout=timeout)


# -- the whole run --------------------------------------------------------


def test_every_check_passes_on_a_worker_that_keeps_the_contract(capsys):
    with FakeWorker() as fake:
        assert wc.main([fake.url, "--startup-timeout", "5", "--job-timeout", "5"]) == 0
    out = capsys.readouterr().out
    for name in wc.CHECK_NAMES:
        assert f"ok    {name}" in out
    assert fake.operations == ["cad_export", "geometry_inspect", "blender_render"]


def test_the_run_stops_at_the_first_failure_and_exits_non_zero(capsys):
    with FakeWorker(faults={"step-open"}) as fake:
        assert wc.main([fake.url, "--startup-timeout", "5", "--job-timeout", "5"]) == 1
    out = capsys.readouterr().out
    assert "FAIL  cad-export" in out
    assert "solid" in out
    assert "ok    mesh-inspect" not in out


def test_the_checks_send_the_contracts_minimal_examples():
    with FakeWorker() as fake:
        w = worker(fake)
        wc.check_cad_export(w, job_timeout=5)
        wc.check_blender_render(w, job_timeout=5)
    assert fake.params["cad_export"] == {
        "recipe": [{"op": "box", "size": [10, 20, 3]}],
        "formats": ["step", "stl", "3mf"],
    }
    assert fake.params["blender_render"] == {
        "objects": [{"type": "box", "size": [10, 20, 3]}],
        "resolution": 128,
        "samples": 1,
    }


def test_mesh_inspect_sends_one_stl_and_empty_params():
    with FakeWorker() as fake:
        wc.check_mesh_inspect(worker(fake), job_timeout=5)
    assert fake.params["geometry_inspect"] == {}
    assert list(fake.inputs["geometry_inspect"]) == ["box.stl"]
    tris = wc.stl_triangles(fake.inputs["geometry_inspect"]["box.stl"])
    extents, volume = wc.solid_summary("fixture", tris)
    assert extents == pytest.approx((10, 20, 3)) and volume == pytest.approx(600.0)


# -- startup and the job lifecycle ------------------------------------------


def test_wait_ready_returns_once_the_worker_answers():
    with FakeWorker(ready_after=0.6) as fake:
        started = time.monotonic()
        wc.wait_ready(worker(fake), timeout=5.0)
        assert 0.5 <= time.monotonic() - started < 5.0


def test_wait_ready_gives_up_within_its_bound_when_nothing_listens():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    started = time.monotonic()
    with pytest.raises(wc.CheckFailed, match="not ready"):
        wc.wait_ready(wc.Worker(f"http://127.0.0.1:{port}", timeout=1.0), timeout=1.0)
    assert time.monotonic() - started < 3.0


def test_a_job_that_never_finishes_fails_within_the_job_timeout():
    with FakeWorker(faults={"stuck"}) as fake:
        started = time.monotonic()
        with pytest.raises(wc.CheckFailed, match="still running"):
            wc.check_cad_export(worker(fake), job_timeout=1.0)
        assert time.monotonic() - started < 3.0


def test_the_checks_poll_until_the_job_leaves_running():
    with FakeWorker(running_polls=3) as fake:
        wc.check_cad_export(worker(fake), job_timeout=5)
    assert fake.polls >= 3


def test_health_takes_any_body_that_does_not_claim_to_be_json():
    with FakeWorker(plain_health=True) as fake:
        assert wc.check_health(worker(fake)) == "200"


def test_only_the_worker_url_shape_is_accepted():
    with pytest.raises(ValueError):
        wc.Worker("https://127.0.0.1:8080")
    with pytest.raises(ValueError):
        wc.Worker("127.0.0.1:8080")


# -- each check fails on the fault it exists for ----------------------------


@pytest.mark.parametrize(
    "fault, check, message",
    [
        ("health-500", wc.check_health, "500"),
        ("health-not-json", wc.check_health, "JSON"),
        ("missing-200", wc.check_missing_job, "404"),
        ("missing-no-error", wc.check_missing_job, "error"),
        ("accepted-200", wc.check_cad_export, "202"),
        ("id-format", wc.check_cad_export, "id"),
        ("operation-echo", wc.check_cad_export, "operation"),
        ("status-id", wc.check_cad_export, "another job"),
        ("result-id", wc.check_cad_export, "another job"),
        ("result-operation", wc.check_cad_export, "operation"),
        ("report-nan", wc.check_mesh_inspect, "finite"),
        ("report-infinity", wc.check_mesh_inspect, "finite"),
        ("report-overflow", wc.check_mesh_inspect, "finite"),
        ("job-failed", wc.check_cad_export, "failed"),
        ("bad-base64", wc.check_cad_export, "base64"),
        ("bad-name", wc.check_cad_export, "name"),
        ("no-step", wc.check_cad_export, "step"),
        ("step-header", wc.check_cad_export, "ISO-10303-21"),
        ("step-inch", wc.check_cad_export, "millimetre"),
        ("step-open", wc.check_cad_export, "solid"),
        ("step-size", wc.check_cad_export, "extents"),
        ("step-hollow", wc.check_cad_export, "volume"),
        ("step-two-solids", wc.check_cad_export, "2 solids"),
        ("step-dangling", wc.check_cad_export, "undefined"),
        ("stl-size", wc.check_cad_export, "extents"),
        ("stl-open", wc.check_cad_export, "closed"),
        ("stl-flipped", wc.check_cad_export, "inside out"),
        ("stl-moved", wc.check_cad_export, "bounds"),
        ("3mf-unit", wc.check_cad_export, "unit"),
        ("3mf-size", wc.check_cad_export, "extents"),
        ("3mf-crc", wc.check_cad_export, "CRC"),
        ("3mf-no-rels", wc.check_cad_export, "relationship"),
        ("3mf-no-start", wc.check_cad_export, "StartPart"),
        ("3mf-content-type", wc.check_cad_export, "content type"),
        ("mesh-volume", wc.check_mesh_inspect, "600"),
        ("mesh-size", wc.check_mesh_inspect, "10, 20, 3"),
        ("mesh-not-watertight", wc.check_mesh_inspect, "watertight"),
        ("mesh-report-list", wc.check_mesh_inspect, "report"),
        ("no-png", wc.check_blender_render, "png"),
        ("png-size", wc.check_blender_render, "128"),
        ("png-crc", wc.check_blender_render, "CRC"),
        ("png-blank", wc.check_blender_render, "blank"),
    ],
)
def test_check_fails_on_its_fault(fault, check, message):
    with FakeWorker(faults={fault}) as fake:
        w = worker(fake)
        with pytest.raises(wc.CheckFailed, match=message):
            if check in (wc.check_health, wc.check_missing_job):
                check(w)
            else:
                check(w, job_timeout=5)


def test_every_fault_of_the_stand_in_is_covered():
    import fake_worker

    covered = {
        "health-500", "health-not-json", "missing-200", "missing-no-error", "accepted-200",
        "id-format", "operation-echo", "status-id", "result-id", "result-operation",
        "report-nan", "report-infinity", "report-overflow", "job-failed", "bad-base64",
        "bad-name", "no-step", "step-header", "step-inch", "step-open", "step-size",
        "step-hollow", "step-two-solids", "step-dangling", "stl-size", "stl-open",
        "stl-flipped", "stl-moved", "3mf-unit", "3mf-size", "3mf-crc", "3mf-no-rels",
        "3mf-no-start", "3mf-content-type", "mesh-volume", "mesh-size", "mesh-not-watertight",
        "mesh-report-list", "no-png", "png-size", "png-crc", "png-blank", "stuck",
    }
    assert fake_worker.FAULTS == covered


# -- JSON -----------------------------------------------------------------


@pytest.mark.parametrize("body", [
    b'{"volume": NaN}', b'{"volume": Infinity}', b'{"volume": -Infinity}',
    b'{"volume": 1e400}', b'{"volume": -1E+999}', b'{"volume": [1, 2, 1e309]}',
    b'{"volume": 1' + b"0" * 400 + b"}",
])
def test_json_that_is_not_finite_is_refused(body):
    resp = wc.Response(200, [("Content-Type", "application/json")], body)
    with pytest.raises(wc.CheckFailed, match="finite"):
        resp.json("report")


def test_finite_json_at_the_edges_of_a_double_is_read():
    body = b'{"a": 1.7976931348623157e308, "b": -0.0, "c": 5e-324, "d": 12345678901234567890}'
    resp = wc.Response(200, [("Content-Type", "application/json")], body)
    assert resp.json("report") == {"a": 1.7976931348623157e308, "b": -0.0, "c": 5e-324, "d": 12345678901234567890}


# -- the parsers, on bytes that are wrong in ways a worker could be ---------


def test_box_fixture_is_a_closed_outward_box():
    tris = wc.stl_triangles(wc.box_stl())
    assert len(tris) == 12
    extents, volume = wc.solid_summary("fixture", tris)
    assert extents == pytest.approx((10, 20, 3)) and volume == pytest.approx(600.0)
    lo, hi = wc.bounds(tris)
    assert lo == (0, 0, 0) and hi == pytest.approx((10, 20, 3))


def test_stl_parser_reads_ascii_as_well_as_binary():
    tris = box_triangles((-5, -10, -1.5), (5, 10, 1.5))
    lines = ["solid box"]
    for t in tris:
        lines += ["facet normal 0 0 0", "outer loop"]
        lines += [f"vertex {x!r} {y!r} {z!r}" for x, y, z in t]
        lines += ["endloop", "endfacet"]
    lines.append("endsolid box")
    ascii_tris = wc.stl_triangles("\n".join(lines).encode())
    assert ascii_tris == wc.stl_triangles(stl_bytes(tris))


def test_stl_parser_rejects_a_text_answer_and_a_short_file():
    with pytest.raises(wc.CheckFailed, match="stl"):
        wc.stl_triangles(b'{"error": "engine_error"}')
    data = stl_bytes(box_triangles((0, 0, 0), (1, 1, 1)))
    with pytest.raises(wc.CheckFailed, match="length"):
        wc.stl_triangles(data[:-10])


def test_threemf_reader_applies_build_and_component_transforms():
    tris = box_triangles((0, 0, 0), (10, 20, 3))
    data = threemf_bytes(tris, "millimeter", item_transform=(1, 0, 0, 0, 1, 0, 0, 0, 1, 100, 0, 0), component=True)
    unit, world = wc.threemf_triangles(data)
    assert unit == "millimeter"
    lo, hi = wc.bounds(world)
    assert lo == pytest.approx((100, 0, 0)) and hi == pytest.approx((110, 20, 3))
    extents, volume = wc.solid_summary("3mf", world)
    assert extents == pytest.approx((10, 20, 3)) and volume == pytest.approx(600.0)


def test_threemf_reader_rejects_a_triangle_pointing_past_the_vertices():
    tris = box_triangles((0, 0, 0), (1, 1, 1))
    data = threemf_bytes(tris, "millimeter", bad_index=True)
    with pytest.raises(wc.CheckFailed, match="vertex"):
        wc.threemf_triangles(data)


def test_threemf_unit_defaults_to_millimetre_when_absent():
    data = threemf_bytes(box_triangles((0, 0, 0), (1, 1, 1)), None)
    assert wc.threemf_triangles(data)[0] == "millimeter"


def test_threemf_reader_keeps_a_mirrored_item_outward():
    # 3MF: a transform with a negative determinant must not turn the shape inside out.
    tris = box_triangles((0, 0, 0), (10, 20, 3))
    data = threemf_bytes(tris, "millimeter", item_transform=(-1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0))
    _, world = wc.threemf_triangles(data)
    assert wc.bounds(world)[0] == pytest.approx((-10, 0, 0))
    extents, volume = wc.solid_summary("3mf", world)
    assert extents == pytest.approx((10, 20, 3)) and volume == pytest.approx(600.0)


@pytest.mark.parametrize("target, member, types", [
    # Absolute, relative, and named in another case than the ZIP item.
    ("/Models/box.model", "Models/box.model", content_types()),
    ("Models/box.model", "Models/box.model", content_types()),
    ("/models/BOX.model", "Models/box.model", content_types()),
    # Any extension, given an Override that says the part is a 3D model.
    ("/Models/box.xml", "Models/box.xml",
     content_types(defaults=(("rels", RELS_TYPE), ("xml", "application/xml")),
                   overrides=(("/Models/box.xml", MODEL_TYPE),))),
])
def test_threemf_reader_follows_the_start_part_wherever_it_is(target, member, types):
    box = model_xml(box_triangles(LO, HI), "millimeter")
    # Something else at the usual path, which nothing names as the model.
    decoy = model_xml(box_triangles((0, 0, 0), (1, 1, 1)), "millimeter")
    rels = root_rels(("/Metadata/thumbnail.png", THUMBNAIL), (target, START_PART))
    data = opc_package({member: box, "3D/3dmodel.model": decoy, "Metadata/thumbnail.png": b"\x89PNG"},
                       rels=rels, types=types)
    unit, world = wc.threemf_triangles(data)
    assert unit == "millimeter"
    assert wc.bounds(world) == (pytest.approx(LO), pytest.approx(HI))
    assert wc.solid_summary("3mf", world)[1] == pytest.approx(600.0)


def box_package(**kwargs):
    defaults = {"parts": {"3D/3dmodel.model": model_xml(box_triangles(LO, HI), "millimeter")},
                "rels": root_rels(("/3D/3dmodel.model", START_PART)), "types": content_types()}
    return opc_package(**{**defaults, **kwargs})


@pytest.mark.parametrize("package, message", [
    (lambda: box_package(rels=None), "no root relationships"),
    (lambda: box_package(types=None), r"\[Content_Types\]"),
    (lambda: box_package(rels=root_rels(("/Metadata/thumbnail.png", THUMBNAIL))), "0 StartPart"),
    (lambda: box_package(rels=root_rels(("/3D/3dmodel.model", START_PART), ("/3D/3dmodel.model", START_PART))),
     "2 StartPart"),
    (lambda: box_package(rels=root_rels(("/3D/other.model", START_PART))), "not in the package"),
    (lambda: box_package(rels=root_rels(("/3D/3dmodel.model", START_PART, "External"))), "outside the package"),
    (lambda: box_package(rels=root_rels(("http://example.com/3D/3dmodel.model", START_PART))), "not a part"),
    (lambda: box_package(rels=root_rels(("/3D/3dmodel.model#box", START_PART))), "not a part"),
    (lambda: box_package(types=content_types(defaults=(("rels", RELS_TYPE),))), "content type"),
    (lambda: box_package(types=content_types(defaults=(("rels", "application/xml"), ("model", MODEL_TYPE)))),
     "content type"),
    (lambda: box_package(parts={"3D/3dmodel.model": b"<model/>"}), "not a 3MF core model"),
    (lambda: box_package(parts={"3D/3dmodel.model": b"<model"}), "does not parse"),
    (lambda: b"PK\x05\x06" + bytes(18), "no \\[Content_Types\\]"),
    (lambda: b"not a zip", "not a ZIP package"),
])
def test_threemf_package_faults_are_refused(package, message):
    with pytest.raises(wc.CheckFailed, match=message):
        wc.threemf_triangles(package())


@pytest.mark.parametrize("model, message", [
    ({"required": "p"}, "extensions"),
    ({"repeated_index": True}, "distinct"),
    ({"first_x": "nan"}, "finite"),
    ({"first_x": "INF"}, "finite"),
    ({"first_x": "ten"}, "parse"),
    ({"unit": "furlong"}, "unit"),
    ({"item_transform": (0, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0)}, "singular"),
    ({"item_transform": (1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0)}, "12 finite"),
])
def test_threemf_model_faults_are_refused(model, message):
    unit = model.pop("unit", "millimeter")
    data = threemf_bytes(box_triangles(LO, HI), unit, **model)
    with pytest.raises(wc.CheckFailed, match=message):
        wc.threemf_triangles(data)


def test_the_real_workers_3mf_layout_is_read():
    # Deflated members, content types by extension, the model at the usual path.
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", content_types())
        z.writestr("_rels/.rels", root_rels(("/3D/3dmodel.model", START_PART)))
        z.writestr("3D/3dmodel.model", model_xml(box_triangles(LO, HI), "millimeter"))
    unit, world = wc.threemf_triangles(buf.getvalue())
    assert unit == "millimeter" and wc.solid_summary("3mf", world)[1] == pytest.approx(600.0)


@pytest.mark.parametrize("filter_type", [0, 1, 2, 3, 4])
def test_png_reader_undoes_every_filter_type(filter_type):
    from fake_worker import pattern_rows

    data = png_bytes(16, 8, filter_type=filter_type)
    width, height, channels, rows = wc.png_pixels(data)
    assert (width, height, channels) == (16, 8, 4)
    assert rows == pattern_rows(16, 8)


@pytest.mark.parametrize("filter_type", [0, 4])
def test_png_reader_reads_16_bit_samples(filter_type):
    from fake_worker import pattern_rows

    width, height, pixel_size, rows = wc.png_pixels(png_bytes(16, 8, filter_type=filter_type, depth=16))
    assert (width, height, pixel_size) == (16, 8, 8)
    assert rows == [bytes(b for v in row for b in (v, v)) for row in pattern_rows(16, 8)]


def test_png_reader_rejects_a_truncated_image():
    data = png_bytes(32, 32)
    with pytest.raises(wc.CheckFailed):
        wc.png_pixels(data[:-20])


def test_the_cad_kernel_reopens_the_box_with_its_extents_volume_and_place():
    extents, volume, (lo, hi) = wc.step_solid(step_bytes(LO, HI))
    assert extents == pytest.approx((10, 20, 3), abs=1e-9)
    assert volume == pytest.approx(600.0, abs=1e-6)
    assert lo == pytest.approx(LO, abs=1e-9) and hi == pytest.approx(HI, abs=1e-9)


def test_a_hollow_box_has_the_extents_but_not_the_volume():
    extents, volume, _ = wc.step_solid(step_bytes(LO, HI, hollow=True))
    assert extents == pytest.approx((10, 20, 3), abs=1e-9)
    assert volume == pytest.approx(600.0 - 8 * 18 * 1, abs=1e-6)
    with pytest.raises(wc.CheckFailed, match="volume"):
        wc.expect_box("step", extents, volume)


@pytest.mark.parametrize("data, message", [
    (lambda: step_open_shell(step_bytes(LO, HI)), "0 solids"),
    (lambda: step_bytes(LO, HI, two_solids=True), "2 solids"),
    (lambda: step_bytes(LO, HI, unit="INCH"), "millimetre"),
    # The kernel on its own, without the reference scan in front of it.
    (lambda: step_dangling(step_bytes(LO, HI)), "reports failures"),
    (lambda: b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n", "no shape|cannot read"),
    (lambda: b"\x00\x01 not STEP", "cannot read"),
])
def test_the_cad_kernel_refuses_what_is_not_one_millimetre_solid(data, message):
    with pytest.raises(wc.CheckFailed, match=message):
        wc.step_solid(data())


def test_the_reference_scan_finds_a_reference_to_nothing():
    wc.step_references(step_bytes(LO, HI))
    with pytest.raises(wc.CheckFailed, match="undefined"):
        wc.step_references(step_dangling(step_bytes(LO, HI)))


def test_the_reference_scan_skips_strings_and_comments():
    text = step_bytes(LO, HI).decode("latin-1")
    name = re.search(r"PRODUCT\('([^']*)'", text).group(1)
    text = text.replace(f"PRODUCT('{name}'", "PRODUCT('box #77777 it''s'", 1)
    text = text.replace("DATA;", "DATA;\n/* see #99999 */", 1)
    data = text.encode("latin-1")
    wc.step_references(data)
    assert wc.step_solid(data)[1] == pytest.approx(600.0, abs=1e-6)


def test_the_reference_scan_refuses_an_entity_defined_twice():
    text = step_bytes(LO, HI).decode("latin-1")
    first = re.search(r"^(#\d+)\s*=", text, re.M).group(1)
    text = text.replace("ENDSEC;\nEND-ISO", f"{first} = CARTESIAN_POINT('',(0.,0.,0.));\nENDSEC;\nEND-ISO", 1)
    with pytest.raises(wc.CheckFailed, match="twice"):
        wc.step_references(text.encode("latin-1"))


def test_the_step_check_fails_without_the_kernel_rather_than_skipping(monkeypatch):
    for name in [n for n in sys.modules if n == "OCP" or n.startswith("OCP.")]:
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setitem(sys.modules, "OCP", None)
    with pytest.raises(wc.CheckFailed, match="CAD kernel"):
        wc.step_solid(b"ISO-10303-21;")


def test_report_search_finds_numbers_and_vectors_wherever_they_are():
    report = {"files": [{"size": {"x": 10.0, "y": 20.0, "z": 3.0}, "stats": [{"volume_mm3": 600.0000001}]}]}
    assert wc.has_number(report, 600.0, 0.01)
    assert wc.has_vector(report, (10, 20, 3), 1e-3)
    assert not wc.has_vector(report, (20, 10, 3), 1e-3)
    assert not wc.has_number({"ok": True}, 1.0, 0.01)
