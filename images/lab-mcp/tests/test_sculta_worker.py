"""The Sculta tools against a real worker: Sculta v0.4.6's forma-server.

Skipped unless SCULTA_WORKER_URL names a running worker, e.g. in CI:

    forma-server --bind 127.0.0.1:8080 --workers 2 &
    SCULTA_WORKER_URL=http://127.0.0.1:8080 pytest -q -p no:cacheprovider tests/test_sculta_worker.py

The worker is the release asset forma-server-linux-x86_64-musl.tar.gz of
tag v0.4.6, or the ghcr.io/baakhoff/sculta:0.4.6 image. These tests prove
the wire shapes the pretend worker in test_sculta.py assumes.
"""

import asyncio
import io
import os
import zipfile

import httpx
import pytest

from lab_mcp import core, sculta

URL = os.environ.get("SCULTA_WORKER_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="needs a running Sculta worker in SCULTA_WORKER_URL")

BOX = "body = box(40, 20, 10)\n"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def real_worker(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "WORK", tmp_path)
    monkeypatch.setattr(sculta, "SCULTA_URL", URL.rstrip("/"))
    core.set_client(httpx.AsyncClient(timeout=httpx.Timeout(60, connect=5)))
    yield
    core.set_client(None)


def test_health_names_the_pinned_version():
    answer = httpx.get(f"{URL.rstrip('/')}/health", timeout=10).json()
    assert answer["status"] == "ok" and answer["version"] == "0.4.6"


def test_spec_and_a_topic():
    assert "Forma-Pipe" in run(sculta.sculta_spec())
    assert "group" in run(sculta.sculta_spec(topic="scene"))


def test_eval_and_inspect_in_millimetres():
    text = run(sculta.sculta_eval(BOX))
    assert "unit=mm" in text and "body: 40 × 20 × 10 mm, volume 8000 mm³" in text and "watertight" in text
    assert "body: 40 × 20 × 10 mm" in run(sculta.sculta_inspect(code=BOX))


def test_eval_in_another_unit_and_a_refused_switch():
    assert "body: 40 × 20 × 10 cm" in run(sculta.sculta_eval(BOX, unit="cm"))
    with pytest.raises(core.ToolError, match="switched the unit to m"):
        run(sculta.sculta_eval('units("m")\n' + BOX))


def test_script_errors_and_several_parts():
    with pytest.raises(core.ToolError, match="could not run the code"):
        run(sculta.sculta_eval("body = boxx(1, 1, 1)\n"))
    with pytest.raises(core.ToolError, match="made 2 parts"):
        run(sculta.sculta_export(BOX + "lid = box(40, 20, 2, at=(0, 0, 6))\n"))


def test_export_every_format(tmp_path):
    for kind in sculta.EXPORT_FORMATS:
        text = run(sculta.sculta_export(BOX, format=kind, save_as=f"box.{kind}"))
        assert f"Saved box.{kind}" in text and (tmp_path / f"box.{kind}").stat().st_size > 0
    with zipfile.ZipFile(tmp_path / "box.3mf") as archive:
        assert 'unit="millimeter"' in archive.read("3D/3dmodel.model").decode()


def test_preview_and_process_and_inspect_a_file(tmp_path):
    assert "front, right, top and iso" in run(sculta.sculta_preview(BOX, size=256, save_as="box.png"))
    run(sculta.sculta_export(BOX, format="stl", save_as="box.stl"))
    assert "mesh: 40 × 20 × 10 mm" in run(sculta.sculta_inspect(file="box.stl"))
    text = run(sculta.sculta_process("box.stl", output_format="3mf", scale=2, center=True, save_as="big.3mf"))
    assert "Saved big.3mf" in text and "watertight" in text
    run(sculta.sculta_export(BOX, format="glb", save_as="box.glb"))
    assert "mesh: 40 × 20 × 10 mm" in run(sculta.sculta_inspect(file="box.glb"))


def test_revision_outputs_are_a_matched_pair(tmp_path):
    from PIL import Image

    model, picture = run(sculta.revision_outputs(BOX))
    with zipfile.ZipFile(io.BytesIO(model)) as archive:
        assert 'unit="millimeter"' in archive.read("3D/3dmodel.model").decode()
    assert Image.open(io.BytesIO(picture)).format == "PNG"
    assert list(tmp_path.iterdir()) == []
