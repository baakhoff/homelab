"""The HTTP checks, run over loopback against a stand-in worker.

worker_checks.py is what CI runs against the real worker in the image.
These tests prove each check passes on a worker that keeps the contract and
fails on one that gets that one thing wrong, so a green CI run means the
worker answered, not that a check was too loose to notice.
"""

from __future__ import annotations

import socket
import time

import pytest

import worker_checks as wc
from fake_worker import FakeWorker, box_triangles, png_bytes, stl_bytes, threemf_bytes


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
    with FakeWorker(faults={"step-faces"}) as fake:
        assert wc.main([fake.url, "--startup-timeout", "5", "--job-timeout", "5"]) == 1
    out = capsys.readouterr().out
    assert "FAIL  cad-export" in out
    assert "faces" in out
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
        ("job-failed", wc.check_cad_export, "failed"),
        ("bad-base64", wc.check_cad_export, "base64"),
        ("bad-name", wc.check_cad_export, "name"),
        ("no-step", wc.check_cad_export, "step"),
        ("step-header", wc.check_cad_export, "ISO-10303-21"),
        ("step-inch", wc.check_cad_export, "millimetre"),
        ("step-faces", wc.check_cad_export, "faces"),
        ("step-size", wc.check_cad_export, "extents"),
        ("stl-size", wc.check_cad_export, "extents"),
        ("stl-open", wc.check_cad_export, "closed"),
        ("stl-flipped", wc.check_cad_export, "inside out"),
        ("stl-moved", wc.check_cad_export, "bounds"),
        ("3mf-unit", wc.check_cad_export, "unit"),
        ("3mf-size", wc.check_cad_export, "extents"),
        ("3mf-crc", wc.check_cad_export, "CRC"),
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
        "id-format", "operation-echo", "job-failed", "bad-base64", "bad-name", "no-step",
        "step-header", "step-inch", "step-faces", "step-size", "stl-size", "stl-open",
        "stl-flipped", "stl-moved", "3mf-unit", "3mf-size", "3mf-crc", "mesh-volume",
        "mesh-size", "mesh-not-watertight", "mesh-report-list", "no-png", "png-size",
        "png-crc", "png-blank", "stuck",
    }
    assert fake_worker.FAULTS == covered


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


def test_step_reader_finds_the_box_vertices_faces_and_unit():
    from fake_worker import step_text

    vertices, faces, unit = wc.step_solid(step_text((-5, -10, -1.5), (5, 10, 1.5)))
    assert len(vertices) == 8 and faces == 6 and unit == "millimetre"


def test_report_search_finds_numbers_and_vectors_wherever_they_are():
    report = {"files": [{"size": {"x": 10.0, "y": 20.0, "z": 3.0}, "stats": [{"volume_mm3": 600.0000001}]}]}
    assert wc.has_number(report, 600.0, 0.01)
    assert wc.has_vector(report, (10, 20, 3), 1e-3)
    assert not wc.has_vector(report, (20, 10, 3), 1e-3)
    assert not wc.has_number({"ok": True}, 1.0, 0.01)
