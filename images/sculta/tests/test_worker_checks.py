"""The HTTP checks, run over loopback against a fake worker.

worker_checks.py is what CI runs against the real worker, and what the owner
can run against the cluster's. These tests prove each check passes on a worker
that behaves like v0.4.6 and fails on one that gets that one thing wrong, so a
green CI run means the worker answered, not that a check was too loose to
notice.
"""

from __future__ import annotations

import socket
import time

import pytest

import worker_checks as wc
from fake_worker import FakeWorker


def worker(fake, timeout=5.0):
    return wc.Worker(fake.url, timeout=timeout)


# -- the whole run --------------------------------------------------------


def test_every_check_passes_on_a_worker_that_behaves(capsys):
    with FakeWorker() as fake:
        assert wc.main([fake.url, "--version", "0.4.6", "--workers", "1", "--startup-timeout", "5"]) == 0
    out = capsys.readouterr().out
    for name in wc.CHECK_NAMES:
        assert f"ok    {name}" in out


def test_the_run_stops_at_the_first_failure_and_exits_non_zero(capsys):
    with FakeWorker(faults={"genus"}) as fake:
        assert wc.main([fake.url, "--version", "0.4.6", "--startup-timeout", "5"]) == 1
    out = capsys.readouterr().out
    assert "FAIL  plate-json" in out
    assert "genus" in out
    assert "ok    png" not in out


def test_the_checks_send_the_plate_in_millimetres():
    with FakeWorker() as fake:
        w = worker(fake)
        wc.check_plate_json(w)
        wc.check_3mf(w)
    # the fake, like v0.4.6, answers in metres when no unit is sent; passing
    # at all means the unit went out with the request.


# -- startup --------------------------------------------------------------


def test_wait_ready_returns_once_the_worker_answers():
    with FakeWorker(ready_after=0.6) as fake:
        started = time.monotonic()
        health = wc.wait_ready(worker(fake), timeout=5.0)
        assert health["status"] == "ok"
        assert 0.5 <= time.monotonic() - started < 5.0


def test_wait_ready_gives_up_within_its_bound_when_nothing_listens():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    started = time.monotonic()
    with pytest.raises(wc.CheckFailed, match="not ready"):
        wc.wait_ready(wc.Worker(f"http://127.0.0.1:{port}", timeout=1.0), timeout=1.0)
    assert time.monotonic() - started < 3.0


def test_a_worker_that_hangs_fails_within_the_request_timeout():
    with FakeWorker(delay=3.0) as fake:
        started = time.monotonic()
        with pytest.raises(wc.CheckFailed, match="health"):
            wc.check_health(worker(fake, timeout=0.5), "0.4.6")
        assert time.monotonic() - started < 2.5


# -- each check fails on the fault it exists for --------------------------


@pytest.mark.parametrize(
    "fault, check, message",
    [
        ("version", lambda w: wc.check_health(w, "0.4.6"), "version"),
        ("workers", lambda w: wc.check_health(w, "0.4.6", workers=1), "workers"),
        ("spec", wc.check_spec, "spec"),
        ("topic-ok", wc.check_spec, "topic"),
        ("genus", wc.check_plate_json, "genus"),
        ("metres", wc.check_plate_json, "size"),
        ("volume", wc.check_plate_json, "volume"),
        ("not-watertight", wc.check_plate_json, "watertight"),
        ("png-size", wc.check_png, "256"),
        ("png-crc", wc.check_png, "CRC"),
        ("3mf-unit", wc.check_3mf, "millimeter"),
        ("3mf-size", wc.check_3mf, "bounds"),
        ("stl-length", wc.check_stl, "length"),
        ("invalid-json-200", wc.check_malformed, "invalid JSON"),
        ("syntax-200", wc.check_malformed, "syntax"),
        ("no-body-limit", wc.check_body_limit, "413"),
    ],
)
def test_check_fails_on_its_fault(fault, check, message):
    with FakeWorker(faults={fault}) as fake:
        with pytest.raises(wc.CheckFailed, match=message):
            check(worker(fake))


def test_inspect_import_fails_when_the_worker_cannot_read_its_own_stl():
    with FakeWorker() as good:
        stl = wc.check_stl(worker(good))
    with FakeWorker(faults={"import-broken"}) as fake:
        with pytest.raises(wc.CheckFailed, match="422"):
            wc.check_inspect_import(worker(fake), stl)


def test_process_import_fails_when_center_z0_is_ignored():
    with FakeWorker() as good:
        stl = wc.check_stl(worker(good))
    with FakeWorker(faults={"process-center"}) as fake:
        with pytest.raises(wc.CheckFailed, match="bounds"):
            wc.check_process_import(worker(fake), stl)


def test_import_checks_pass_on_the_stl_the_worker_made():
    with FakeWorker() as fake:
        w = worker(fake)
        stl = wc.check_stl(w)
        wc.check_inspect_import(w, stl)
        wc.check_process_import(w, stl)


# -- the parsers, on bytes that are wrong in ways a worker could be -------


def test_png_parser_rejects_a_truncated_image():
    from fake_worker import png_bytes

    data = png_bytes(256, 256)
    assert wc.png_size(data) == (256, 256)
    with pytest.raises(wc.CheckFailed):
        wc.png_size(data[:-20])


def test_stl_parser_rejects_a_text_answer():
    with pytest.raises(wc.CheckFailed, match="length"):
        wc.stl_vertices(b'{"ok": false, "error": "cannot export empty mesh"}')


def test_threemf_parser_rejects_a_triangle_pointing_past_the_vertices():
    import io
    import zipfile

    from fake_worker import box_triangles, threemf_bytes

    data = threemf_bytes(box_triangles((0, 0, 0), (1, 1, 1)), "millimeter")
    assert wc.threemf_mesh(data)[0] == "millimeter"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        model = z.read("3D/3dmodel.model").replace(b'v3="7"', b'v3="99"')
    assert b'v3="99"' in model
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("3D/3dmodel.model", model)
    with pytest.raises(wc.CheckFailed, match="vertex"):
        wc.threemf_mesh(buf.getvalue())


def test_threemf_parser_rejects_a_package_with_a_bad_crc():
    from fake_worker import box_triangles, threemf_bytes

    data = threemf_bytes(box_triangles((0, 0, 0), (1, 1, 1)), "millimeter")
    with pytest.raises(wc.CheckFailed, match="CRC"):
        wc.threemf_mesh(data.replace(b'v3="7"', b'v3="6"'))


def test_expected_volume_is_the_plate_minus_six_64_sided_holes():
    import math

    hole = 64 / 2 * 2.5**2 * math.sin(2 * math.pi / 64) * 3
    assert wc.PLATE_VOLUME == pytest.approx(60 * 40 * 3 - 6 * hole, abs=1e-9)
    assert 6847.0 < wc.PLATE_VOLUME < 6847.3
