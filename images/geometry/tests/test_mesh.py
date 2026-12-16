"""Tests for the mesh engine (geometry_worker/mesh.py).

Every fixture is synthetic and built here: boxes and solids written as STL,
OBJ, GLB and 3MF bytes by small writers in this file, plus a few solids from
manifold3d as an independent generator. Expected values are analytic (a box's
volume, a known gap, the angle at which a rotating bar first touches a post)
or come from a second library (manifold3d's own volume and min_gap), never
from the engine itself.
"""

import io
import json
import math
import pathlib
import re
import struct
import sys
import zipfile

import numpy as np
import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from geometry_worker import mesh  # noqa: E402

# ---------------------------------------------------------------------------
# Fixture writers
# ---------------------------------------------------------------------------

BOX_FACES = np.array([
    [0, 2, 1], [0, 3, 2],  # bottom (z = 0), normal -z
    [4, 5, 6], [4, 6, 7],  # top, normal +z
    [0, 1, 5], [0, 5, 4],  # front (y = 0), normal -y
    [1, 2, 6], [1, 6, 5],  # right (x = sx), normal +x
    [2, 3, 7], [2, 7, 6],  # back, normal +y
    [3, 0, 4], [3, 4, 7],  # left (x = 0), normal -x
], dtype=np.int64)


def box(size=(10.0, 20.0, 3.0), origin=(0.0, 0.0, 0.0)):
    sx, sy, sz = size
    v = np.array([
        [0, 0, 0], [sx, 0, 0], [sx, sy, 0], [0, sy, 0],
        [0, 0, sz], [sx, 0, sz], [sx, sy, sz], [0, sy, sz],
    ], dtype=float) + np.asarray(origin, float)
    return v, BOX_FACES.copy()


def combine(*meshes):
    vs, fs, off = [], [], 0
    for v, f in meshes:
        vs.append(v)
        fs.append(f + off)
        off += len(v)
    return np.vstack(vs), np.vstack(fs)


def tris_of(v, f):
    return np.asarray(v, float)[np.asarray(f)]


def stl_binary(tris, header=b"synthetic"):
    tris = np.asarray(tris, dtype="<f4")
    out = io.BytesIO()
    out.write(header.ljust(80, b" ")[:80])
    out.write(struct.pack("<I", len(tris)))
    for t in tris:
        out.write(struct.pack("<3f", 0, 0, 0))
        out.write(t.astype("<f4").tobytes())
        out.write(b"\0\0")
    return out.getvalue()


def stl_ascii(tris):
    lines = ["solid synthetic"]
    for t in tris:
        lines.append("  facet normal 0 0 0")
        lines.append("    outer loop")
        for p in t:
            lines.append("      vertex %.9g %.9g %.9g" % tuple(p))
        lines.append("    endloop")
        lines.append("  endfacet")
    lines.append("endsolid synthetic")
    return ("\n".join(lines) + "\n").encode("ascii")


def obj_text(v, f, quads=None):
    lines = ["# synthetic", "mtllib missing.mtl", "o part"]
    for p in v:
        lines.append("v %.9g %.9g %.9g" % tuple(p))
    lines.append("vt 0 0")
    lines.append("vn 0 0 1")
    for t in f:
        lines.append("f %d/1/1 %d/1/1 %d/1/1" % tuple(i + 1 for i in t))
    for q in quads or []:
        lines.append("f " + " ".join(str(i) for i in q))
    return ("\n".join(lines) + "\n").encode("ascii")


def glb_bytes(parts, extra_json=None, uri=None):
    """parts: list of (vertices, faces, node dict without 'mesh')."""
    gltf = {"asset": {"version": "2.0"}, "buffers": [], "bufferViews": [],
            "accessors": [], "meshes": [], "nodes": [], "scenes": [{"nodes": []}],
            "scene": 0}
    blob = bytearray()
    for v, f, node in parts:
        pos = np.asarray(v, "<f4").tobytes()
        idx = np.asarray(f, "<u4").tobytes()
        for data, target in ((pos, 34962), (idx, 34963)):
            while len(blob) % 4:
                blob.append(0)
            gltf["bufferViews"].append({"buffer": 0, "byteOffset": len(blob),
                                        "byteLength": len(data), "target": target})
            blob.extend(data)
        nv = len(gltf["bufferViews"])
        gltf["accessors"].append({"bufferView": nv - 2, "componentType": 5126,
                                  "count": len(v), "type": "VEC3",
                                  "min": np.min(v, 0).tolist(), "max": np.max(v, 0).tolist()})
        gltf["accessors"].append({"bufferView": nv - 1, "componentType": 5125,
                                  "count": int(np.size(f)), "type": "SCALAR"})
        na = len(gltf["accessors"])
        gltf["meshes"].append({"primitives": [{"attributes": {"POSITION": na - 2},
                                               "indices": na - 1, "mode": 4}]})
        n = dict(node)
        n["mesh"] = len(gltf["meshes"]) - 1
        gltf["nodes"].append(n)
    # roots: every node that is no other node's child
    children = {c for n in gltf["nodes"] for c in n.get("children", [])}
    gltf["scenes"][0]["nodes"] = [i for i in range(len(gltf["nodes"])) if i not in children]
    while len(blob) % 4:
        blob.append(0)
    buf = {"byteLength": len(blob)}
    if uri:
        buf["uri"] = uri
    gltf["buffers"].append(buf)
    if extra_json:
        extra_json(gltf)
    js = json.dumps(gltf).encode()
    while len(js) % 4:
        js += b" "
    body = struct.pack("<II", len(js), 0x4E4F534A) + js
    body += struct.pack("<II", len(blob), 0x004E4942) + bytes(blob)
    return struct.pack("<4sII", b"glTF", 2, 12 + len(body)) + body


NS_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
NS_PROD = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
REL_MODEL = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"


def mesh_xml(v, f):
    vs = "".join('<vertex x="%.9g" y="%.9g" z="%.9g"/>' % tuple(p) for p in v)
    ts = "".join('<triangle v1="%d" v2="%d" v3="%d"/>' % tuple(t) for t in f)
    return "<mesh><vertices>%s</vertices><triangles>%s</triangles></mesh>" % (vs, ts)


def model_xml(resources, build, unit="millimeter", extra_attrs="", prolog=""):
    return (prolog + '<?xml version="1.0" encoding="UTF-8"?>' if not prolog else prolog) + (
        '<model unit="%s" xml:lang="en-US" xmlns="%s" xmlns:p="%s" %s>'
        "<resources>%s</resources><build>%s</build></model>"
        % (unit, NS_CORE, NS_PROD, extra_attrs, resources, build))


def threemf_bytes(root_xml, others=None, root_name="3D/3dmodel.model"):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml",
                   '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.'
                   'openxmlformats.org/package/2006/content-types"><Default Extension="rels" '
                   'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                   '<Default Extension="model" ContentType="application/vnd.ms-package.'
                   '3dmanufacturing-3dmodel+xml"/></Types>')
        z.writestr("_rels/.rels",
                   '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.'
                   'openxmlformats.org/package/2006/relationships"><Relationship Target="/%s" '
                   'Id="rel0" Type="%s"/></Relationships>' % (root_name, REL_MODEL))
        z.writestr(root_name, root_xml)
        for name, data in (others or {}).items():
            z.writestr(name, data)
    return out.getvalue()


def write(tmp_path, name, data):
    p = tmp_path / "in" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


def out_dir(tmp_path, label="out"):
    d = tmp_path / label
    n = 0
    while d.exists():
        n += 1
        d = tmp_path / ("%s%d" % (label, n))
    d.mkdir()
    return d


def run(tmp_path, operation, params, files, label="out"):
    """files: list of (name, bytes) in order."""
    inputs = {}
    for name, data in files:
        inputs[name] = write(tmp_path, name, data)
    report = mesh.run(operation, params, inputs, out_dir(tmp_path, label))
    # Every report must be finite, JSON-safe and small.
    text = json.dumps(report, allow_nan=False)
    assert len(text.encode()) <= 256 * 1024
    return report


def box_stl(size=(10.0, 20.0, 3.0), origin=(0, 0, 0)):
    return stl_binary(tris_of(*box(size, origin)))


def mf_box(size=(10.0, 20.0, 3.0), origin=(0, 0, 0)):
    """A box from manifold3d, as a triangle array (independent generator)."""
    import manifold3d
    m = manifold3d.Manifold.cube(list(size)).translate(list(origin))
    g = m.to_mesh()
    return np.asarray(g.vert_properties)[:, :3][np.asarray(g.tri_verts)]


def mf_tris(m):
    g = m.to_mesh64()
    return np.asarray(g.vert_properties)[:, :3][np.asarray(g.tri_verts)]


# ---------------------------------------------------------------------------
# Contract
# ---------------------------------------------------------------------------


def test_operations_list_matches_contract():
    assert set(mesh.OPERATIONS) == {
        "geometry_inspect", "geometry_measure", "geometry_clearance",
        "geometry_collision", "geometry_assembly", "geometry_thickness",
        "geometry_printability", "geometry_compare", "geometry_reference"}


def test_unknown_operation_is_value_error(tmp_path):
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_explode", {}, [("a.stl", box_stl())])


def test_params_must_be_a_dict_and_unknown_keys_are_rejected(tmp_path):
    with pytest.raises(ValueError):
        mesh.run("geometry_inspect", [], {"a.stl": write(tmp_path, "a.stl", box_stl())},
                 out_dir(tmp_path))
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {"colour": "red"}, [("a.stl", box_stl())])


def test_out_dir_must_exist_and_be_empty(tmp_path):
    inputs = {"a.stl": write(tmp_path, "a.stl", box_stl())}
    with pytest.raises(ValueError):
        mesh.run("geometry_inspect", {}, inputs, tmp_path / "missing")
    full = out_dir(tmp_path, "full")
    (full / "stale.png").write_bytes(b"x")
    with pytest.raises(ValueError):
        mesh.run("geometry_inspect", {}, inputs, full)


def test_inspect_takes_exactly_one_file(tmp_path):
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {}, [])
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {},
            [("a.stl", box_stl()), ("b.stl", box_stl())])


def test_bad_input_names_are_rejected(tmp_path):
    p = write(tmp_path, "a.stl", box_stl())
    for bad in ("../a.stl", ".a.stl", "a b.stl", "", "x" * 121 + ".stl"):
        with pytest.raises(ValueError):
            mesh.run("geometry_inspect", {}, {bad: p}, out_dir(tmp_path, "o%d" % len(bad)))


def test_unsupported_extension_is_rejected(tmp_path):
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {}, [("a.ply", b"ply\nformat ascii 1.0\n")])


def test_inspect_writes_no_files(tmp_path):
    run(tmp_path, "geometry_inspect", {}, [("a.stl", box_stl())])
    assert list((tmp_path / "out").iterdir()) == []


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------


def assert_box(report, size=(10, 20, 3), origin=(0, 0, 0)):
    m = report["mesh"]
    assert m["bounds"]["size"] == pytest.approx(list(size), abs=1e-5)
    assert m["bounds"]["min"] == pytest.approx(list(origin), abs=1e-5)
    assert m["volume_mm3"] == pytest.approx(size[0] * size[1] * size[2], rel=1e-6)
    sx, sy, sz = size
    assert m["area_mm2"] == pytest.approx(2 * (sx * sy + sx * sz + sy * sz), rel=1e-6)
    assert m["watertight"] is True
    assert m["winding_consistent"] is True
    assert m["orientation"] == "outward"
    assert m["shells"] == 1
    assert m["genus"] == 0
    assert m["triangles"] == 12
    assert m["vertices"] == 8


def test_binary_stl_box(tmp_path):
    r = run(tmp_path, "geometry_inspect", {}, [("part.stl", box_stl())])
    assert r["operation"] == "geometry_inspect"
    assert r["units"] == "mm"
    assert r["inputs"][0]["format"] == "stl"
    assert r["inputs"][0]["unit"] == "mm"
    assert_box(r)


def test_binary_stl_whose_header_starts_with_solid(tmp_path):
    data = stl_binary(tris_of(*box()), header=b"solid but binary")
    r = run(tmp_path, "geometry_inspect", {}, [("part.stl", data)])
    assert_box(r)


def test_ascii_stl_box(tmp_path):
    r = run(tmp_path, "geometry_inspect", {}, [("part.stl", stl_ascii(tris_of(*box())))])
    assert_box(r)


def test_truncated_and_garbage_stl_are_rejected(tmp_path):
    data = box_stl()
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {}, [("a.stl", data[:-7])])
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {}, [("b.stl", b"\x00\x01garbage" * 3)])
    bad_ascii = stl_ascii(tris_of(*box())).replace(b"vertex 0 0 0", b"vertex 0 0", 1)
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {}, [("c.stl", bad_ascii)])


def test_non_finite_vertices_are_rejected(tmp_path):
    tris = tris_of(*box())
    tris[0, 0, 0] = np.nan
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {}, [("a.stl", stl_binary(tris))])
    text = stl_ascii(tris_of(*box())).replace(b"vertex 0 0 0", b"vertex inf 0 0", 1)
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {}, [("b.stl", text)])


def test_empty_stl_is_rejected(tmp_path):
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {}, [("a.stl", stl_binary(np.zeros((0, 3, 3))))])


def test_obj_with_quads_negative_indices_and_ignored_material(tmp_path):
    v, f = box()
    # Replace the top two triangles by one quad written with negative indices.
    keep = np.array([i for i in range(12) if i not in (2, 3)])
    lines = obj_text(v, f[keep]).decode().splitlines()
    lines.append("f -4 -3 -2 -1")  # vertices 4,5,6,7 (top), relative to the 8 so far
    r = run(tmp_path, "geometry_inspect", {}, [("part.obj", ("\n".join(lines) + "\n").encode())])
    assert r["inputs"][0]["format"] == "obj"
    m = r["mesh"]
    assert m["volume_mm3"] == pytest.approx(600)
    assert m["watertight"] is True
    assert m["triangles"] == 12
    assert any("mtllib" in n for n in r["inputs"][0]["notes"])


def test_obj_freeform_and_bad_index_are_rejected(tmp_path):
    v, f = box()
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {},
            [("a.obj", obj_text(v, f) + b"cstype bspline\n")])
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {}, [("b.obj", obj_text(v, f) + b"f 1 2 99\n")])


def test_glb_is_read_in_metres_with_node_transforms(tmp_path):
    v, f = box((0.010, 0.020, 0.003))
    parent = {"translation": [0.1, 0.0, 0.0], "children": [1]}
    child = {"translation": [0.0, 0.05, 0.0]}
    data = glb_bytes([(v, f, parent), (v, f, child)])
    r = run(tmp_path, "geometry_inspect", {}, [("scene.glb", data)])
    inp = r["inputs"][0]
    assert inp["format"] == "glb"
    assert inp["unit"] == "m"
    m = r["mesh"]
    # Two boxes: one at x = 100 mm, the child at (100, 50) mm in world space.
    assert m["shells"] == 2
    assert m["bounds"]["min"] == pytest.approx([100, 0, 0], abs=1e-3)
    assert m["bounds"]["max"] == pytest.approx([110, 70, 3], abs=1e-3)
    assert m["volume_mm3"] == pytest.approx(1200, rel=1e-4)


def test_glb_rotation_scale_and_mirror_keep_positive_volume(tmp_path):
    v, f = box((0.010, 0.020, 0.003))
    s = math.sqrt(0.5)
    rotated = {"rotation": [0, 0, s, s], "scale": [2, 2, 2]}  # 90 deg about z, x2
    mirrored = {"translation": [1, 0, 0], "scale": [-1, 1, 1]}
    r = run(tmp_path, "geometry_inspect", {},
            [("rot.glb", glb_bytes([(v, f, rotated)]))], label="o1")
    assert r["mesh"]["bounds"]["size"] == pytest.approx([40, 20, 6], abs=1e-3)
    assert r["mesh"]["volume_mm3"] == pytest.approx(600 * 8, rel=1e-4)
    r = run(tmp_path, "geometry_inspect", {},
            [("mir.glb", glb_bytes([(v, f, mirrored)]))], label="o2")
    assert r["mesh"]["orientation"] == "outward"
    assert r["mesh"]["volume_mm3"] == pytest.approx(600, rel=1e-4)
    assert r["mesh"]["bounds"]["min"] == pytest.approx([990, 0, 0], abs=1e-3)


def test_glb_unit_can_be_overridden(tmp_path):
    v, f = box()
    r = run(tmp_path, "geometry_inspect", {"units": {"mm.glb": "mm"}},
            [("mm.glb", glb_bytes([(v, f, {})]))])
    assert r["inputs"][0]["unit"] == "mm"
    assert_box(r)


def test_glb_external_buffer_and_required_extension_are_rejected(tmp_path):
    v, f = box()
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {},
            [("a.glb", glb_bytes([(v, f, {})], uri="https://example.invalid/b.bin"))])

    def draco(g):
        g["extensionsUsed"] = ["KHR_draco_mesh_compression"]
        g["extensionsRequired"] = ["KHR_draco_mesh_compression"]
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {}, [("b.glb", glb_bytes([(v, f, {})], draco))])


def test_glb_accessor_out_of_bounds_is_rejected(tmp_path):
    v, f = box()

    def lie(g):
        g["accessors"][0]["count"] = 10_000
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {}, [("a.glb", glb_bytes([(v, f, {})], lie))])


def test_glb_node_cycle_is_rejected(tmp_path):
    v, f = box()

    def cycle(g):
        g["nodes"].append({"children": [1]})
        g["nodes"].append({"children": [1]})
        g["scenes"][0]["nodes"] = [0, 1]
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {}, [("a.glb", glb_bytes([(v, f, {})], cycle))])


def merge_primitives(shared_positions):
    """Move the second mesh's primitive into the first mesh (one node left)."""
    def edit(d):
        second = d["meshes"].pop()["primitives"][0]
        if shared_positions:
            second["attributes"]["POSITION"] = d["meshes"][0]["primitives"][0]["attributes"][
                "POSITION"]
        d["meshes"][0]["primitives"].append(second)
        d["nodes"].pop()
        d["scenes"][0]["nodes"].pop()
    return edit


@pytest.mark.parametrize("shared_positions", [False, True])
def test_glb_primitives_of_one_mesh_are_welded_into_one_shell(tmp_path, shared_positions):
    v, f = box((0.01, 0.01, 0.01))
    data = glb_bytes([(v, f[:6], {}), (v, f[6:], {})], merge_primitives(shared_positions))
    m = run(tmp_path, "geometry_inspect", {}, [("cube.glb", data)])["mesh"]
    assert m["vertices"] == 8 and m["shells"] == 1
    assert m["watertight"] is True and m["boundary_edges"] == 0
    assert m["volume_mm3"] == pytest.approx(1000, rel=1e-4)


def test_glb_instances_stay_separate_shells_even_where_they_touch(tmp_path):
    v, f = box((0.25, 0.25, 0.25))  # exact in float32, so the faces meet exactly

    def reuse(d):
        d["nodes"].append({"mesh": 0, "translation": [0.25, 0, 0]})  # face to face
        d["nodes"].append({"mesh": 0})  # in the same place as the first
        d["scenes"][0]["nodes"].extend([1, 2])
    data = glb_bytes([(v, f, {})], reuse)
    m = run(tmp_path, "geometry_inspect", {"self_intersections": False},
            [("c.glb", data)])["mesh"]
    assert m["shells"] == 3 and m["vertices"] == 24
    assert m["boundary_edges"] == 0 and m["nonmanifold_edges"] == 0
    a = run(tmp_path, "geometry_assembly", {}, [("c.glb", data)], label="a")
    assert a["summary"]["parts"] == 3
    assert pair_of(a, "c.glb#1", "c.glb#2")["state"] == "contact"
    assert pair_of(a, "c.glb#1", "c.glb#3")["containment"] == "equal"


def spy_on(monkeypatch, module, name, record):
    real = getattr(module, name)

    def spy(*args):
        record(args)
        return real(*args)
    monkeypatch.setattr(module, name, spy)


def test_glb_unused_vertices_are_dropped_before_instancing(tmp_path, monkeypatch):
    v = np.array([[0., 0, 0], [1, 0, 0], [0, 1, 0], [9, 9, 9], [8, 8, 8]])

    def replicate(d):
        d["nodes"].extend([{"mesh": 0, "translation": [2, 0, 0]},
                           {"mesh": 0, "translation": [4, 0, 0]}])
        d["scenes"][0]["nodes"].extend([1, 2])
    data = glb_bytes([(v, [[0, 1, 2]], {})], replicate)
    sizes = []
    spy_on(monkeypatch, mesh.mesh_io, "_apply", lambda a: sizes.append(len(a[1])))
    body = mesh.mesh_io.load("r.glb", write(tmp_path, "r.glb", data))
    assert sizes == [3, 3, 3]
    assert len(body.faces) == 3 and len(body.vertices) == 9
    assert mesh.geom.bounds(body.vertices)["max"] == pytest.approx([5000, 1000, 0])


def test_glb_accessors_are_decoded_once_within_a_bound(tmp_path, monkeypatch):
    v, f = box((0.01, 0.01, 0.01))

    def many(d):
        for k in range(20):
            d["meshes"].append({"primitives": [dict(d["meshes"][0]["primitives"][0])]})
            d["nodes"].append({"mesh": len(d["meshes"]) - 1,
                               "translation": [0.02 * (k + 1), 0, 0]})
            d["scenes"][0]["nodes"].append(len(d["nodes"]) - 1)
    path = write(tmp_path, "m.glb", glb_bytes([(v, f, {})], many))
    calls = []
    spy_on(monkeypatch, mesh.mesh_io, "_accessor", lambda a: calls.append(a[1]))
    body = mesh.mesh_io.load("m.glb", path)
    assert len(body.faces) == 21 * 12
    assert sorted(calls) == [0, 1]
    monkeypatch.setattr(mesh.mesh_io, "MAX_GLB_ELEMENTS", 40, raising=False)
    with pytest.raises(ValueError, match="glb"):
        mesh.mesh_io.load("m.glb", path)


def test_3mf_unused_vertices_are_dropped_before_instancing(tmp_path, monkeypatch):
    v, f = box()
    v = np.vstack([v, [[500, 500, 500]]])
    res = '<object id="1" type="model">%s</object>' % mesh_xml(v, f)
    build = '<item objectid="1"/><item objectid="1" transform="1 0 0 0 1 0 0 0 1 20 0 0"/>'
    sizes = []
    spy_on(monkeypatch, mesh.mesh_io, "_apply", lambda a: sizes.append(len(a[1])))
    body = mesh.mesh_io.load("p.3mf", write(tmp_path, "p.3mf",
                                            threemf_bytes(model_xml(res, build))))
    assert sizes == [8, 8]
    assert len(body.vertices) == 16
    assert mesh.geom.bounds(body.vertices)["max"] == pytest.approx([30, 20, 3])


U_OUTLINE = [(0, 0), (3, 0), (3, 3), (2, 3), (2, 1), (1, 1), (1, 3), (0, 3)]


def polygon_obj(points, order):
    lines = ["v %r %r %r" % tuple(float(c) for c in p) for p in points]
    lines.append("f " + " ".join(str(i + 1) for i in order))
    return ("\n".join(lines) + "\n").encode()


@pytest.mark.parametrize("start", range(8))
@pytest.mark.parametrize("reverse", [False, True])
def test_obj_concave_polygon_is_triangulated_inside_its_outline(tmp_path, start, reverse):
    order = [(start + k) % 8 for k in range(8)]
    if reverse:
        order = order[::-1]
    data = polygon_obj([(x, y, 0) for x, y in U_OUTLINE], order)
    m = run(tmp_path, "geometry_inspect", {}, [("u.obj", data)])["mesh"]
    assert m["area_mm2"] == pytest.approx(7)
    assert m["triangles"] == 6


def test_obj_concave_prism_is_closed_with_the_right_volume(tmp_path):
    n, h = len(U_OUTLINE), 2.0
    lines = ["v %g %g 0" % p for p in U_OUTLINE] + ["v %g %g %g" % (x, y, h) for x, y in U_OUTLINE]
    lines.append("f " + " ".join(str(i) for i in range(n, 0, -1)))  # bottom, facing -z
    lines.append("f " + " ".join(str(n + i) for i in range(1, n + 1)))  # top, facing +z
    for i in range(n):
        j = (i + 1) % n
        lines.append("f %d %d %d %d" % (i + 1, j + 1, n + j + 1, n + i + 1))
    m = run(tmp_path, "geometry_inspect", {}, [("u.obj", ("\n".join(lines) + "\n").encode())])[
        "mesh"]
    assert m["watertight"] is True and m["orientation"] == "outward"
    assert m["volume_mm3"] == pytest.approx(7 * h)
    assert m["triangles"] == 2 * (n - 2) + 2 * n
    assert m["self_intersections"]["pairs"] == 0


def test_obj_convex_polygons_keep_their_area(tmp_path):
    hexagon = [(math.cos(k * math.pi / 3), math.sin(k * math.pi / 3), 0) for k in range(6)]
    m = run(tmp_path, "geometry_inspect", {},
            [("h.obj", polygon_obj(hexagon, range(6)))], label="h")["mesh"]
    assert m["area_mm2"] == pytest.approx(1.5 * math.sqrt(3))
    assert m["triangles"] == 4
    square = [(0, 0, 0), (1, 0, 0), (2, 0, 0), (2, 2, 0), (1, 2, 0), (0, 2, 0)]
    m = run(tmp_path, "geometry_inspect", {},
            [("s.obj", polygon_obj(square, range(6)))], label="s")["mesh"]
    assert m["area_mm2"] == pytest.approx(4)
    warped = [(0, 0, 0), (1, 0, 0.1), (1, 1, 0), (0, 1, 0.1)]
    m = run(tmp_path, "geometry_inspect", {},
            [("w.obj", polygon_obj(warped, range(4)))], label="w")["mesh"]
    assert m["triangles"] == 2


@pytest.mark.parametrize("case", ["bowtie", "pentagram", "non-planar", "repeated"])
def test_obj_polygons_that_cannot_be_split_reliably_are_rejected(tmp_path, case):
    if case == "bowtie":
        pts, order = [(0, 0, 0), (1, 1, 0), (1, 0, 0), (0, 1, 0)], range(4)
    elif case == "pentagram":
        pts = [(math.cos(2 * math.pi * k / 5), math.sin(2 * math.pi * k / 5), 0)
               for k in range(5)]
        order = [0, 2, 4, 1, 3]
    elif case == "non-planar":
        pts = [(x, y, 0.5 if k == 4 else 0) for k, (x, y) in enumerate(U_OUTLINE)]
        order = range(8)
    else:
        pts = [(x, y, 0) for x, y in U_OUTLINE] + [(1.5, 2, 0)]
        order = [0, 1, 2, 3, 4, 8, 4, 5, 6, 7]
    with pytest.raises(ValueError, match="obj"):
        run(tmp_path, "geometry_inspect", {}, [("p.obj", polygon_obj(pts, order))])


def test_obj_concave_polygon_corner_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(mesh.mesh_io, "MAX_CONCAVE_CORNERS", 6, raising=False)
    data = polygon_obj([(x, y, 0) for x, y in U_OUTLINE], range(8))
    with pytest.raises(ValueError, match="obj"):
        run(tmp_path, "geometry_inspect", {}, [("u.obj", data)])
    hexagon = [(math.cos(k * math.pi / 4), math.sin(k * math.pi / 4), 0) for k in range(8)]
    m = run(tmp_path, "geometry_inspect", {}, [("h.obj", polygon_obj(hexagon, range(8)))],
            label="ok")["mesh"]
    assert m["triangles"] == 6


def test_3mf_units_build_transform_and_nested_rotated_components(tmp_path):
    v, f = box()  # 10 x 20 x 3 in model units
    # object 1: mesh; object 2: component of 1 rotated 90 deg about z (row-vector
    # convention: x' = x*m00 + y*m10 + z*m20 + m30); object 3: component of 2.
    rot = "0 1 0 -1 0 0 0 0 1 0 0 0"
    res = ('<object id="1" type="model">%s</object>' % mesh_xml(v, f)
           + '<object id="2" type="model"><components><component objectid="1" '
             'transform="%s"/></components></object>' % rot
           + '<object id="3" type="model"><components><component objectid="2" '
             'transform="1 0 0 0 1 0 0 0 1 0 0 1"/></components></object>')
    build = '<item objectid="3" transform="1 0 0 0 1 0 0 0 1 5 0 0"/>'
    data = threemf_bytes(model_xml(res, build, unit="centimeter"))
    r = run(tmp_path, "geometry_inspect", {}, [("part.3mf", data)])
    inp = r["inputs"][0]
    assert inp["format"] == "3mf"
    assert inp["unit"] == "cm"
    m = r["mesh"]
    # Rotated +90 deg about z: x in [-20, 0], y in [0, 10]; then +1 z, +5 x; cm -> mm.
    assert m["bounds"]["min"] == pytest.approx([-150, 0, 10], abs=1e-4)
    assert m["bounds"]["max"] == pytest.approx([50, 100, 40], abs=1e-4)
    assert m["volume_mm3"] == pytest.approx(600_000, rel=1e-6)
    assert m["orientation"] == "outward"


def test_3mf_production_path_component_in_other_model_part(tmp_path):
    v, f = box()
    child = model_xml('<object id="7" type="model">%s</object>' % mesh_xml(v, f), "")
    res = ('<object id="1" type="model"><components><component p:path="/3D/Objects/a.model" '
           'objectid="7" transform="1 0 0 0 1 0 0 0 1 0 0 0"/><component p:path="/3D/Objects/a.model" '
           'objectid="7" transform="1 0 0 0 1 0 0 0 1 30 0 0"/></components></object>')
    root = model_xml(res, '<item objectid="1"/>', extra_attrs='requiredextensions="p"')
    data = threemf_bytes(root, {"3D/Objects/a.model": child})
    r = run(tmp_path, "geometry_inspect", {}, [("plate.3mf", data)])
    m = r["mesh"]
    assert m["shells"] == 2
    assert m["bounds"]["size"] == pytest.approx([40, 20, 3])
    assert m["volume_mm3"] == pytest.approx(1200)


def test_3mf_mirror_transform_keeps_positive_volume(tmp_path):
    v, f = box()
    res = '<object id="1" type="model">%s</object>' % mesh_xml(v, f)
    build = '<item objectid="1" transform="-1 0 0 0 1 0 0 0 1 10 0 0"/>'
    r = run(tmp_path, "geometry_inspect", {}, [("m.3mf", threemf_bytes(model_xml(res, build)))])
    assert r["mesh"]["orientation"] == "outward"
    assert r["mesh"]["volume_mm3"] == pytest.approx(600)
    assert r["mesh"]["bounds"]["min"] == pytest.approx([0, 0, 0])


@pytest.mark.parametrize("case", ["doctype", "required_ext", "cycle", "missing", "bad_index",
                                  "nonroot_unit", "nonroot_path", "no_items", "singular"])
def test_3mf_invalid_packages_are_rejected(tmp_path, case):
    v, f = box()
    res = '<object id="1" type="model">%s</object>' % mesh_xml(v, f)
    others = None
    root = model_xml(res, '<item objectid="1"/>')
    if case == "doctype":
        root = root.replace('<?xml version="1.0" encoding="UTF-8"?>',
                            '<?xml version="1.0"?><!DOCTYPE model [<!ENTITY a "aaaa">]>')
    elif case == "required_ext":
        root = model_xml(res, '<item objectid="1"/>',
                         extra_attrs='xmlns:b="http://schemas.microsoft.com/3dmanufacturing/'
                                     'beamlattice/2017/02" requiredextensions="b"')
    elif case == "cycle":
        res2 = ('<object id="1" type="model"><components><component objectid="2"/></components>'
                '</object><object id="2" type="model"><components><component objectid="1"/>'
                '</components></object>')
        root = model_xml(res2, '<item objectid="1"/>')
    elif case == "missing":
        root = model_xml(res, '<item objectid="9"/>')
    elif case == "bad_index":
        f2 = f.copy()
        f2[0, 0] = 99
        root = model_xml('<object id="1" type="model">%s</object>' % mesh_xml(v, f2),
                         '<item objectid="1"/>')
    elif case == "nonroot_unit":
        child = model_xml('<object id="7" type="model">%s</object>' % mesh_xml(v, f), "",
                          unit="inch")
        root = model_xml('<object id="1" type="model"><components><component '
                         'p:path="/3D/b.model" objectid="7"/></components></object>',
                         '<item objectid="1"/>')
        others = {"3D/b.model": child}
    elif case == "nonroot_path":
        grand = model_xml('<object id="8" type="model">%s</object>' % mesh_xml(v, f), "")
        child = model_xml('<object id="7" type="model"><components><component '
                          'p:path="/3D/c.model" objectid="8"/></components></object>', "")
        root = model_xml('<object id="1" type="model"><components><component '
                         'p:path="/3D/b.model" objectid="7"/></components></object>',
                         '<item objectid="1"/>')
        others = {"3D/b.model": child, "3D/c.model": grand}
    elif case == "no_items":
        root = model_xml(res, "")
    elif case == "singular":
        root = model_xml(res, '<item objectid="1" transform="1 0 0 0 0 0 0 0 1 0 0 0"/>')
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {}, [("bad.3mf", threemf_bytes(root, others))])


def test_3mf_that_is_not_a_zip_is_rejected(tmp_path):
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {}, [("a.3mf", b"PK\x03\x04 not really")])


def test_3mf_support_objects_are_skipped_and_counted(tmp_path):
    v, f = box()
    res = ('<object id="1" type="model">%s</object>' % mesh_xml(v, f)
           + '<object id="2" type="support">%s</object>' % mesh_xml(*box(origin=(50, 0, 0))))
    root = model_xml(res, '<item objectid="1"/><item objectid="2"/>')
    r = run(tmp_path, "geometry_inspect", {}, [("s.3mf", threemf_bytes(root))])
    assert_box(r)
    assert any("support" in n for n in r["inputs"][0]["notes"])


def test_units_override_for_stl_and_refusal_for_3mf(tmp_path):
    r = run(tmp_path, "geometry_inspect", {"units": {"p.stl": "in"}},
            [("p.stl", box_stl((1, 2, 0.5)))], label="o1")
    assert r["mesh"]["bounds"]["size"] == pytest.approx([25.4, 50.8, 12.7], abs=1e-5)
    v, f = box()
    data = threemf_bytes(model_xml('<object id="1" type="model">%s</object>' % mesh_xml(v, f),
                                   '<item objectid="1"/>'))
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {"units": {"p.3mf": "in"}}, [("p.3mf", data)],
            label="o2")
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {"units": {"p.stl": "furlong"}},
            [("p.stl", box_stl())], label="o3")
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_inspect", {"units": {"other.stl": "mm"}},
            [("p.stl", box_stl())], label="o4")


# ---------------------------------------------------------------------------
# geometry_inspect: topology
# ---------------------------------------------------------------------------


def test_open_mesh_reports_boundary_and_no_volume(tmp_path):
    v, f = box()
    r = run(tmp_path, "geometry_inspect", {}, [("open.stl", stl_binary(tris_of(v, f[2:])))])
    m = r["mesh"]
    assert m["watertight"] is False
    assert m["boundary_edges"] == 4
    assert m["volume_mm3"] is None
    assert m["shell_details"][0]["closed"] is False


def test_inverted_mesh_is_reported_inward(tmp_path):
    v, f = box()
    r = run(tmp_path, "geometry_inspect", {}, [("inv.stl", stl_binary(tris_of(v, f[:, ::-1])))])
    m = r["mesh"]
    assert m["watertight"] is True
    assert m["orientation"] == "inward"
    assert m["signed_volume_mm3"] == pytest.approx(-600)


def test_one_flipped_triangle_breaks_winding(tmp_path):
    v, f = box()
    f = f.copy()
    f[5] = f[5][::-1]
    r = run(tmp_path, "geometry_inspect", {}, [("w.stl", stl_binary(tris_of(v, f)))])
    m = r["mesh"]
    assert m["winding_consistent"] is False
    assert m["inconsistent_edges"] == 3
    assert m["orientation"] == "undetermined"


def test_two_shells_and_a_genus_one_part(tmp_path):
    import manifold3d
    plate = manifold3d.Manifold.cube([30, 30, 5]) - manifold3d.Manifold.cylinder(
        20, 5, 5, 64).translate([15, 15, -5])
    tris = np.vstack([mf_tris(plate), mf_box((5, 5, 5), (100, 0, 0))])
    r = run(tmp_path, "geometry_inspect", {}, [("two.stl", stl_binary(tris))])
    m = r["mesh"]
    assert m["shells"] == 2
    assert m["watertight"] is True
    genera = sorted(s["genus"] for s in m["shell_details"])
    assert genera == [0, 1]
    vols = sorted(s["volume_mm3"] for s in m["shell_details"])
    assert vols[0] == pytest.approx(125, rel=1e-5)
    assert vols[1] == pytest.approx(plate.volume(), rel=1e-4)


def test_self_intersections_found_in_overlapping_shells_not_in_a_clean_box(tmp_path):
    clean = run(tmp_path, "geometry_inspect", {}, [("c.stl", box_stl())], label="o1")
    assert clean["mesh"]["self_intersections"]["checked"] is True
    assert clean["mesh"]["self_intersections"]["pairs"] == 0
    tris = np.vstack([tris_of(*box()), tris_of(*box(origin=(5, 5, 1)))])
    dirty = run(tmp_path, "geometry_inspect", {}, [("d.stl", stl_binary(tris))], label="o2")
    si = dirty["mesh"]["self_intersections"]
    assert si["checked"] is True
    assert si["pairs"] > 0
    assert 0 < len(si["examples"]) <= 10
    # A finely triangulated but clean surface stays clean (shared edges and
    # shared vertices are not intersections).
    import manifold3d
    sphere = mf_tris(manifold3d.Manifold.sphere(10, 48))
    fine = run(tmp_path, "geometry_inspect", {}, [("s.stl", stl_binary(sphere))], label="o3")
    assert fine["mesh"]["self_intersections"]["pairs"] == 0


def test_self_intersection_check_can_be_switched_off(tmp_path):
    r = run(tmp_path, "geometry_inspect", {"self_intersections": False}, [("c.stl", box_stl())])
    assert r["mesh"]["self_intersections"]["checked"] is False


BIG_FACE = np.array([[0., 0, 0], [4, 0, 0], [0, 4, 0]])
SMALL_FACE = np.array([[1., 1, -0.125], [1, 1, 0.125], [1.25, 1, 0]])


@pytest.mark.parametrize("big_first", [True, False])
def test_self_intersection_of_a_large_and_a_small_triangle_in_either_order(tmp_path, big_first):
    tris = [BIG_FACE, SMALL_FACE] if big_first else [SMALL_FACE, BIG_FACE]
    si = run(tmp_path, "geometry_inspect", {}, [("x.stl", stl_binary(tris))])["mesh"][
        "self_intersections"]
    assert si["checked"] is True
    assert si["pairs"] == 1 and len(si["examples"]) == 1
    p = si["examples"][0]
    assert surface_distance(p, BIG_FACE, [[0, 1, 2]]) <= 1e-9
    assert surface_distance(p, SMALL_FACE, [[0, 1, 2]]) <= 1e-9


def brute_box_pairs(mins_a, maxs_a, mins_b, maxs_b, same):
    out = set()
    for i in range(len(mins_a)):
        for j in range(len(mins_b)):
            if same and j <= i:
                continue
            if np.all(mins_a[i] <= maxs_b[j]) and np.all(mins_b[j] <= maxs_a[i]):
                out.add((i, j))
    return out


@pytest.mark.parametrize("seed", [0, 1, 2])
def test_box_pairs_yields_every_overlapping_pair_once_across_size_groups(seed):
    rng = np.random.default_rng(seed)
    n = 120
    lo = rng.uniform(0, 20, (n, 3))
    size = 2.0 ** rng.integers(-4, 4, (n, 1)) * rng.uniform(0.5, 1, (n, 3))
    hi = lo + size
    for perm in (np.arange(n), rng.permutation(n)):
        a, b = lo[perm], hi[perm]
        got = [(int(i), int(j)) for ci, cj in mesh.geom.box_pairs(a, b) for i, j in zip(ci, cj)]
        assert len(got) == len(set(got))
        assert all(i < j for i, j in got)
        assert set(got) == brute_box_pairs(a, b, a, b, True)
    m = 70
    got = [(int(i), int(j)) for ci, cj in mesh.geom.box_pairs(lo[:m], hi[:m], lo[m:], hi[m:])
           for i, j in zip(ci, cj)]
    assert len(got) == len(set(got))
    assert set(got) == brute_box_pairs(lo[:m], hi[:m], lo[m:], hi[m:], False)


# ---------------------------------------------------------------------------
# geometry_measure
# ---------------------------------------------------------------------------


def test_measure_box_sections_and_points(tmp_path):
    params = {
        "sections": [{"axis": "z", "at": 1.5}, {"axis": "x", "at": 5}, {"axis": "z", "at": 10}],
        "points": [[5, 10, 10], [5, 10, 1], [12, 22, 3]],
    }
    r = run(tmp_path, "geometry_measure", params, [("box.stl", box_stl())])
    m = r["mesh"]
    assert m["volume_mm3"] == pytest.approx(600)
    assert m["area_mm2"] == pytest.approx(580)
    assert m["centroid"] == pytest.approx([5, 10, 1.5])
    assert m["convex_hull_volume_mm3"] == pytest.approx(600)
    s = r["sections"]
    assert s[0]["area_mm2"] == pytest.approx(200)
    assert s[0]["perimeter_mm"] == pytest.approx(60)
    assert s[0]["contours"] == 1
    assert s[1]["area_mm2"] == pytest.approx(60)
    assert s[1]["perimeter_mm"] == pytest.approx(46)
    assert s[2]["area_mm2"] == 0 and s[2]["contours"] == 0
    p = r["points"]
    assert p[0]["distance_mm"] == pytest.approx(7)
    assert p[0]["nearest"] == pytest.approx([5, 10, 3])
    assert p[0]["inside"] is False
    assert p[1]["distance_mm"] == pytest.approx(1)
    assert p[1]["inside"] is True
    assert p[2]["distance_mm"] == pytest.approx(math.sqrt(8))
    assert p[2]["nearest"] == pytest.approx([10, 20, 3])


def test_measure_tube_section_has_two_contours_and_polygon_area(tmp_path):
    import manifold3d
    n = 64
    tube = (manifold3d.Manifold.cylinder(20, 10, 10, n)
            - manifold3d.Manifold.cylinder(22, 8, 8, n).translate([0, 0, -1]))
    r = run(tmp_path, "geometry_measure", {"sections": [{"axis": "z", "at": 7.25}]},
            [("tube.stl", stl_binary(mf_tris(tube)))])
    s = r["sections"][0]
    polygon = 0.5 * n * math.sin(2 * math.pi / n)
    assert s["contours"] == 2
    # The STL stores float32 coordinates, hence the relative tolerance.
    assert s["area_mm2"] == pytest.approx(polygon * (100 - 64), rel=1e-6)
    assert r["mesh"]["genus"] == 1


def test_measure_rejects_sections_on_open_mesh_and_bad_params(tmp_path):
    v, f = box()
    open_stl = stl_binary(tris_of(v, f[2:]))
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_measure", {"sections": [{"axis": "z", "at": 1}]},
            [("o.stl", open_stl)])
    for bad in ({"sections": [{"axis": "w", "at": 1}]},
                {"sections": [{"axis": "z"}]},
                {"sections": [{"axis": "z", "at": 1}] * 65},
                {"points": [[0, 0]]},
                {"points": [[0, 0, float("nan")]]}):
        with pytest.raises(ValueError):
            run(tmp_path, "geometry_measure", bad, [("b.stl", box_stl())])


def test_measure_open_mesh_reports_distances_without_inside(tmp_path):
    v, f = box()
    r = run(tmp_path, "geometry_measure", {"points": [[5, 10, 10]]},
            [("o.stl", stl_binary(tris_of(v, f[2:])))])
    assert r["mesh"]["volume_mm3"] is None
    assert r["points"][0]["distance_mm"] == pytest.approx(7)
    assert r["points"][0]["inside"] is None


# ---------------------------------------------------------------------------
# geometry_clearance
# ---------------------------------------------------------------------------


def test_clearance_gap_between_boxes(tmp_path):
    r = run(tmp_path, "geometry_clearance", {"min_gap_mm": 3},
            [("a.stl", box_stl()), ("b.stl", box_stl(origin=(12.5, 0, 0)))])
    assert r["a"] == "a.stl" and r["b"] == "b.stl"
    assert r["state"] == "separated"
    assert r["gap_mm"] == pytest.approx(2.5, abs=1e-9)
    assert r["closest"]["a"][0] == pytest.approx(10)
    assert r["closest"]["b"][0] == pytest.approx(12.5)
    assert r["passes"] is False
    assert r["controls"]["passed"] is True


def beams(gap):
    import manifold3d
    c = math.sqrt(2)
    zc = 1 + 2 * c + gap
    a = (manifold3d.Manifold.cube([10, 2, 2]).translate([0, 4, 0])
         .translate([0, -5, -1]).rotate([45, 0, 0]).translate([0, 5, 1]))
    b = (manifold3d.Manifold.cube([2, 10, 2]).translate([4, 0, zc - 1])
         .translate([-5, 0, -zc]).rotate([0, 45, 0]).translate([5, 0, zc]))
    return a, b


def test_clearance_edge_to_edge_gap_is_exact_and_matches_manifold3d(tmp_path):
    a, b = beams(0.75)
    r = run(tmp_path, "geometry_clearance", {},
            [("a.stl", stl_binary(mf_tris(a))), ("b.stl", stl_binary(mf_tris(b)))])
    assert r["state"] == "separated"
    # The STL stores float32 coordinates (about 1e-6 mm here).
    assert r["gap_mm"] == pytest.approx(0.75, abs=1e-5)
    assert r["gap_mm"] == pytest.approx(a.min_gap(b, 5.0), abs=1e-5)
    assert r["controls"]["passed"] is True
    # The closest points are on the two crossing edges, at x = y = 5.
    assert r["closest"]["a"][:2] == pytest.approx([5, 5], abs=1e-5)
    assert r["closest"]["b"][:2] == pytest.approx([5, 5], abs=1e-5)


def test_clearance_contact_interference_and_containment(tmp_path):
    touch = run(tmp_path, "geometry_clearance", {},
                [("a.stl", box_stl()), ("b.stl", box_stl(origin=(10, 0, 0)))], label="t")
    assert touch["state"] == "contact"
    assert touch["gap_mm"] == 0
    assert touch["intersection_volume_mm3"] == pytest.approx(0, abs=1e-6)
    over = run(tmp_path, "geometry_clearance", {},
               [("c.stl", box_stl()), ("d.stl", box_stl(origin=(5, 0, 0)))], label="o")
    assert over["state"] == "interfering"
    assert over["intersection_volume_mm3"] == pytest.approx(300)
    assert over["intersection_bounds"]["size"] == pytest.approx([5, 20, 3])
    assert over["containment"] == "none"
    inner = run(tmp_path, "geometry_clearance", {},
                [("e.stl", box_stl()), ("f.stl", box_stl((2, 2, 1), (4, 4, 1)))], label="i")
    assert inner["state"] == "interfering"
    assert inner["containment"] == "b_in_a"
    assert inner["surfaces_touch"] is False
    assert inner["intersection_volume_mm3"] == pytest.approx(4)


def tetra(apex, base):
    v = np.array([apex] + list(base), dtype=float)
    f = np.array([[0, 1, 2], [0, 2, 3], [0, 3, 1], [1, 3, 2]])
    a, b, c = v[f[:, 0]], v[f[:, 1]], v[f[:, 2]]
    if np.einsum("ij,ij->i", a, np.cross(b, c)).sum() < 0:
        f = f[:, ::-1].copy()
    return v, f


def surface_distance(p, v, f):
    """Brute-force distance from point p to the triangles (v, f)."""
    t = tris_of(v, f)
    q = np.repeat(np.asarray([p], dtype=float), len(t), axis=0)
    near = mesh.geom.closest_on_triangle(q, t[:, 0], t[:, 1], t[:, 2])
    return float(np.linalg.norm(near - q, axis=1).min())


CONTACTS = {
    "apex on a face": (tetra((3, 4, 10), [(2, 3, 12), (5, 4, 12), (3, 6, 12)]), [3, 4, 10]),
    "edge on a face": (tetra((2, 2, 10), [(8, 3, 10), (5, 8, 13), (4, 1, 14)]), None),
    "corner on a corner": (box((5, 5, 5), (10, 10, 10)), [10, 10, 10]),
}


@pytest.mark.parametrize("case", sorted(CONTACTS))
def test_clearance_contact_witness_lies_on_both_surfaces(tmp_path, case):
    cube = box((10, 10, 10))
    other, point = CONTACTS[case]
    r = run(tmp_path, "geometry_clearance", {},
            [("a.stl", stl_binary(tris_of(*cube))), ("b.stl", stl_binary(tris_of(*other)))])
    assert r["state"] == "contact" and r["gap_mm"] == 0
    for key in ("a", "b"):
        p = r["closest"][key]
        assert surface_distance(p, *cube) <= 1e-9
        assert surface_distance(p, *other) <= 1e-9
        if point is not None:
            assert p == pytest.approx(point, abs=1e-9)


def test_clearance_open_sheets_that_meet_get_a_witness_but_no_verdict(tmp_path):
    other = np.array([[1., 1, 0], [2, 1, 1], [1, 2, 1]])
    r = run(tmp_path, "geometry_clearance", {},
            [("a.stl", stl_binary([BIG_FACE])), ("b.stl", stl_binary([other]))])
    assert r["state"] == "indeterminate" and r["passes"] is False and r["gap_mm"] is None
    assert r["closest"]["a"] == pytest.approx([1, 1, 0], abs=1e-9)
    assert r["closest"]["b"] == pytest.approx([1, 1, 0], abs=1e-9)


def test_contact_witness_is_null_when_no_point_is_on_both_triangles():
    a = BIG_FACE[None]
    far = (BIG_FACE + [0, 0, 1])[None]
    pa, pb, ok = mesh.geom.meeting_points(a, far, 1e-9)
    assert not ok[0]
    pa, pb, ok = mesh.geom.meeting_points(a, SMALL_FACE[None], 1e-9)
    assert ok[0] and pa[0] == pytest.approx(pb[0])
    assert pa[0][1:] == pytest.approx([1, 0]) and 1 <= pa[0][0] <= 1.25


def test_clearance_names_in_params_choose_the_pair(tmp_path):
    files = [("x.stl", box_stl()), ("y.stl", box_stl(origin=(15, 0, 0))),
             ("z.stl", box_stl(origin=(0, 30, 0)))]
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_clearance", {}, files, label="n0")
    r = run(tmp_path, "geometry_clearance", {"a": "z.stl", "b": "x.stl"}, files, label="n1")
    assert (r["a"], r["b"]) == ("z.stl", "x.stl")
    assert r["gap_mm"] == pytest.approx(10)
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_clearance", {"a": "x.stl", "b": "x.stl"}, files, label="n2")


def test_clearance_of_open_meshes_cannot_judge_containment(tmp_path):
    v, f = box()
    r = run(tmp_path, "geometry_clearance", {},
            [("a.stl", stl_binary(tris_of(v, f[2:]))), ("b.stl", box_stl(origin=(12, 0, 0)))])
    assert r["state"] == "separated"
    assert r["gap_mm"] == pytest.approx(2)
    assert r["containment"] is None
    assert any("open" in x for x in r["limits"])


@pytest.mark.parametrize("big_first", [True, False])
def test_clearance_finds_a_tiny_cube_inside_a_large_one(tmp_path, big_first):
    big = ("big.stl", box_stl((1000, 1000, 1000)))
    tiny = ("tiny.stl", box_stl((0.1, 0.1, 0.1), (1, 1, 1)))
    r = run(tmp_path, "geometry_clearance", {}, [big, tiny] if big_first else [tiny, big])
    assert r["surfaces_touch"] is False
    assert r["state"] == "interfering"
    assert r["passes"] is False and r["gap_mm"] is None
    assert r["intersection_volume_mm3"] == pytest.approx(0.001, rel=1e-3)
    assert r["containment"] == ("b_in_a" if big_first else "a_in_b")
    assert r["controls"]["passed"] is not False


def test_clearance_tells_a_tiny_corner_overlap_from_corner_contact(tmp_path):
    cube = ("cube.stl", box_stl((10, 10, 10)))
    over = run(tmp_path, "geometry_clearance", {},
               [cube, ("over.stl", box_stl((1, 1, 1), (9.99, 9.99, 9.99)))], label="o")
    assert over["state"] == "interfering" and over["passes"] is False
    assert over["intersection_volume_mm3"] == pytest.approx(1e-6, rel=1e-2)
    touch = run(tmp_path, "geometry_clearance", {},
                [cube, ("touch.stl", box_stl((1, 1, 1), (10, 10, 10)))], label="t")
    assert touch["state"] == "contact" and touch["passes"] is True
    assert touch["gap_mm"] == 0 and touch["intersection_volume_mm3"] == 0


def obj_exact(*meshes):
    """OBJ with full float64 coordinates, so sub-micron offsets survive."""
    v, f = combine(*meshes)
    lines = ["v %.17g %.17g %.17g" % tuple(p) for p in v]
    lines += ["f %d %d %d" % tuple(int(i) + 1 for i in t) for t in f]
    return ("\n".join(lines) + "\n").encode("ascii")


def mf_mesh(m):
    g = m.to_mesh64()
    return (np.asarray(g.vert_properties)[:, :3].copy(),
            np.asarray(g.tri_verts, dtype=np.int64).reshape(-1, 3))


# Four 1000 x 1000 mm plates of each part overlap by GRAZE, below the contact
# tolerance of these parts (about 1.4e-6 mm): broad grazing contact.
GRAZE = 1e-6


def plates(shift):
    return [box((1000, 1000, 1), (0, 0, 20 * i + shift)) for i in range(4)]


def pair_both_ways(tmp_path, a, b, a_first, label):
    """Clearance of a and b in the given order; assembly must agree."""
    files = [("a.obj", a), ("b.obj", b)]
    if not a_first:
        files.reverse()
    c = run(tmp_path, "geometry_clearance", {}, files, label=label + "c")
    s = run(tmp_path, "geometry_assembly", {}, files, label=label + "s")["pairs"][0]
    for key in ("state", "gap_mm", "intersection_volume_mm3", "containment"):
        assert s[key] == c[key], key
    return c


@pytest.mark.parametrize("a_first", [True, False])
@pytest.mark.parametrize("shift, volume", [(1 - GRAZE, 4.125), (1, 0.125)])
def test_embedded_cube_is_not_averaged_away_by_broad_grazing_contact(tmp_path, a_first,
                                                                     shift, volume):
    # A 0.5 mm cube sits inside a 10 mm host. With the plates grazing, the
    # mean thickness of the whole overlap (2 V / area) is below the tolerance;
    # with them in exact contact, only the cube overlaps.
    host = box((10, 10, 10), (100, 100, 80))
    insert = box((0.5, 0.5, 0.5), (104, 104, 84))
    c = pair_both_ways(tmp_path, obj_exact(*plates(0), host),
                       obj_exact(*plates(shift), insert), a_first, "m")
    assert c["surfaces_touch"] is True
    assert c["state"] == "interfering"
    assert c["passes"] is False and c["gap_mm"] is None
    assert c["intersection_volume_mm3"] == pytest.approx(volume, rel=1e-6)
    assert c["containment"] == "none"


@pytest.mark.parametrize("a_first", [True, False])
def test_protrusion_from_a_grazing_contact_is_interference(tmp_path, a_first):
    # One connected overlap: a GRAZE film over 1000 x 1000 mm with a 0.5 mm
    # peg sunk 0.5 mm into the lower plate near a corner, away from the
    # middle of the overlap. Its mean thickness, 1.125e-6 mm, is still below
    # the tolerance.
    import manifold3d
    upper = (manifold3d.Manifold.cube([1000, 1000, 1]).translate([0, 0, 1 - GRAZE])
             + manifold3d.Manifold.cube([0.5, 0.5, 0.5]).translate([900, 900, 0.5]))
    c = pair_both_ways(tmp_path, obj_exact(box((1000, 1000, 1))), obj_exact(mf_mesh(upper)),
                       a_first, "p")
    assert c["state"] == "interfering"
    assert c["passes"] is False and c["gap_mm"] is None
    assert c["intersection_volume_mm3"] == pytest.approx(1.125, rel=1e-5)


@pytest.mark.parametrize("a_first", [True, False])
def test_sheet_thinner_than_the_tolerance_through_a_part_is_not_contact(tmp_path, a_first):
    # The overlap is thin, but both of its faces belong to the sheet, so it is
    # not two surfaces meeting: it is not certified as contact.
    sheet = box((20, 20, 1e-9), (-5, -5, 5))
    c = pair_both_ways(tmp_path, obj_exact(box((10, 10, 10))), obj_exact(sheet), a_first, "s")
    assert c["surfaces_touch"] is True
    assert c["state"] in ("interfering", "indeterminate")
    assert c["passes"] is False and c["gap_mm"] is None


@pytest.mark.parametrize("a_first", [True, False])
@pytest.mark.parametrize("shift, state", [(1, "contact"), (1 - GRAZE, "contact"),
                                          (1.5, "separated")])
def test_plate_pairs_in_contact_grazing_or_clear_still_pass(tmp_path, a_first, shift, state):
    c = pair_both_ways(tmp_path, obj_exact(*plates(0)), obj_exact(*plates(shift)),
                       a_first, "c")
    assert c["state"] == state and c["passes"] is True
    assert c["intersection_volume_mm3"] == 0
    assert c["gap_mm"] == pytest.approx(0.5 if state == "separated" else 0)


@pytest.mark.parametrize("cause", ["boolean", "work"])
def test_overlap_that_cannot_be_shown_thin_does_not_pass_as_contact(tmp_path, monkeypatch,
                                                                     cause):
    # The grazing overlap is real material; if it cannot be shown to lie
    # within the tolerance of both surfaces, the pair is not judged.
    if cause == "boolean":
        monkeypatch.setattr(mesh.geom, "shave", lambda *a, **k: None, raising=False)
    else:
        monkeypatch.setattr(mesh, "MAX_SHAVE_WORK", 1, raising=False)
    c = run(tmp_path, "geometry_clearance", {},
            [("a.obj", obj_exact(*plates(0))), ("b.obj", obj_exact(*plates(1 - GRAZE)))])
    assert c["state"] == "indeterminate" and c["passes"] is False
    assert c["gap_mm"] is None and c["intersection_volume_mm3"] is None
    assert "indeterminate_reason" in c


def core_plus(extra_at):
    import manifold3d
    return mf_mesh(manifold3d.Manifold.cube([1000, 1000, 1000])
                   + manifold3d.Manifold.cube([2, 2, 2]).translate(list(extra_at)))


@pytest.mark.parametrize("a_first", [True, False])
@pytest.mark.parametrize("extra_at", [(1005, 0, 0), (1000, 0, 0)], ids=["apart", "attached"])
def test_extra_material_beside_a_matching_core_is_not_equal(tmp_path, a_first, extra_at):
    # 8 mm^3 of extra material is below the old global allowance (about
    # 11 mm^3 here) but is real: the core is inside the other part, not equal.
    c = pair_both_ways(tmp_path, obj_exact(box((1000, 1000, 1000))),
                       obj_exact(core_plus(extra_at)), a_first, "x")
    assert c["state"] == "interfering" and c["passes"] is False
    assert c["intersection_volume_mm3"] == pytest.approx(1e9, rel=1e-9)
    assert c["containment"] == ("a_in_b" if a_first else "b_in_a")


@pytest.mark.parametrize("a_first", [True, False])
@pytest.mark.parametrize("shift", [0, 1e-7])
def test_matching_parts_are_equal_within_the_tolerance(tmp_path, a_first, shift):
    c = pair_both_ways(tmp_path, obj_exact(box((1000, 1000, 1000))),
                       obj_exact(box((1000, 1000, 1000), (shift, 0, 0))), a_first, "e")
    assert c["state"] == "interfering"
    assert c["intersection_volume_mm3"] == pytest.approx(1e9, rel=1e-9)
    assert c["containment"] == "equal"


@pytest.mark.parametrize("cause", ["boolean", "work"])
def test_containment_is_null_when_unmatched_material_cannot_be_judged(tmp_path, monkeypatch,
                                                                     cause):
    # Each part has a 1e-7 mm sliver outside the other; if the slivers
    # cannot be shown to lie within the tolerance, equality is not claimed.
    if cause == "boolean":
        monkeypatch.setattr(mesh.geom, "shave", lambda *a, **k: None, raising=False)
    else:
        monkeypatch.setattr(mesh, "MAX_SHAVE_WORK", 1, raising=False)
    c = run(tmp_path, "geometry_clearance", {},
            [("a.obj", obj_exact(box((1000, 1000, 1000)))),
             ("b.obj", obj_exact(box((1000, 1000, 1000), (1e-7, 0, 0))))])
    assert c["state"] == "interfering" and c["passes"] is False
    assert c["containment"] is None


@pytest.mark.parametrize("a_first", [True, False])
def test_nested_core_with_a_separate_part_outside_has_no_containment(tmp_path, a_first):
    # The surfaces are apart: the core lies inside the box, the 2 mm cube
    # outside it. The shells and the unmatched material agree on "none".
    c = pair_both_ways(tmp_path,
                       obj_exact(box((1000, 1000, 1000)), box((2, 2, 2), (2000, 0, 0))),
                       obj_exact(box((1010, 1010, 1010), (-5, -5, -5))), a_first, "n")
    assert c["surfaces_touch"] is False
    assert c["state"] == "interfering"
    assert c["intersection_volume_mm3"] == pytest.approx(1e9, rel=1e-9)
    assert c["containment"] == "none"


def test_clearance_does_not_pass_when_the_boolean_contradicts_the_shells(tmp_path, monkeypatch):
    # The shells say the small box is inside; a Boolean claiming no overlap
    # cannot be reconciled with that, so the pair is not judged.
    monkeypatch.setattr(mesh.geom, "manifold_intersection",
                        lambda a, b: (0.0, 0.0, None), raising=False)
    r = run(tmp_path, "geometry_clearance", {},
            [("e.stl", box_stl()), ("f.stl", box_stl((2, 2, 1), (4, 4, 1)))])
    assert r["state"] == "indeterminate"
    assert r["passes"] is False and r["gap_mm"] is None


def test_clearance_of_an_open_surface_meeting_a_part_is_not_judged(tmp_path):
    v, f = box()
    open_box = ("a.stl", stl_binary(tris_of(v, f[2:])))
    r = run(tmp_path, "geometry_clearance", {},
            [open_box, ("b.stl", box_stl(origin=(5, 0, 0)))])
    assert r["surfaces_touch"] is True
    assert r["state"] == "indeterminate" and r["passes"] is False
    assert r["gap_mm"] is None


def test_clearance_finds_an_open_surface_inside_a_closed_part(tmp_path):
    v, f = box((1, 1, 1), (4, 4, 1))
    r = run(tmp_path, "geometry_clearance", {},
            [("solid.stl", box_stl()), ("sheet.stl", stl_binary(tris_of(v, f[2:])))])
    assert r["surfaces_touch"] is False
    assert r["state"] == "interfering" and r["passes"] is False
    assert r["gap_mm"] is None


def test_clearance_does_not_pass_when_the_gap_control_disagrees(tmp_path, monkeypatch):
    monkeypatch.setattr(mesh, "_gap_control", lambda A, B, pair: {
        "method": "manifold3d min_gap", "gap_mm": 0.0, "passed": False})
    r = run(tmp_path, "geometry_clearance", {},
            [("a.stl", box_stl()), ("b.stl", box_stl(origin=(12, 0, 0)))])
    assert r["gap_mm"] == pytest.approx(2)
    assert r["passes"] is False
    assert any("disagree" in x for x in r["limits"])


def test_clearance_without_booleans_judges_nesting_but_not_crossing(tmp_path, monkeypatch):
    monkeypatch.setattr(mesh.geom, "to_manifold", lambda v, f: None)
    nested = run(tmp_path, "geometry_clearance", {},
                 [("e.stl", box_stl()), ("f.stl", box_stl((2, 2, 1), (4, 4, 1)))], label="n")
    assert nested["state"] == "interfering" and nested["passes"] is False
    assert nested["intersection_volume_mm3"] is None
    files = [("c.stl", box_stl()), ("d.stl", box_stl(origin=(5, 0, 0)))]
    crossing = run(tmp_path, "geometry_clearance", {}, files, label="c")
    assert crossing["state"] == "indeterminate" and crossing["passes"] is False
    a = run(tmp_path, "geometry_assembly", {}, files, label="a")
    assert a["pairs"][0]["state"] == "indeterminate"
    assert a["pairs"][0]["below_min_gap"] is None
    assert a["summary"]["indeterminate"] == 1


# ---------------------------------------------------------------------------
# geometry_collision
# ---------------------------------------------------------------------------


def test_collision_translation_finds_first_contact_within_resolution(tmp_path):
    params = {"motion": {"type": "translate", "vector": [-20, 0, 0]}, "steps": 7,
              "resolution_mm": 0.01}
    r = run(tmp_path, "geometry_collision", params,
            [("fixed.stl", box_stl()), ("moving.stl", box_stl(origin=(20, 0, 0)))])
    fc = r["first_contact"]
    assert fc["unit"] == "mm"
    lo, hi = fc["value"]
    assert lo <= 10 + 1e-9 and hi >= 10 - 0.001 - 1e-9
    assert hi - lo <= 0.01 + 1e-9
    assert fc["proven_first"] is True
    assert r["clear"] is False
    assert r["max_step_travel_mm"] == pytest.approx(20 / 7)


def bar_and_post():
    bar = box((50, 2, 2), (0, -1, 0))
    post = box((2, 2, 2), (30, 10, 0))
    return stl_binary(tris_of(*post)), stl_binary(tris_of(*bar))


def test_collision_rotation_brackets_the_analytic_contact_angle(tmp_path):
    post, bar = bar_and_post()
    expected = math.degrees(math.atan2(10, 32) - math.asin(1 / math.hypot(32, 10)))
    params = {"motion": {"type": "rotate", "axis": [0, 0, 1], "origin": [0, 0, 0],
                         "angle_deg": 30}, "steps": 6, "resolution_mm": 0.01}
    r = run(tmp_path, "geometry_collision", params, [("post.stl", post), ("bar.stl", bar)])
    fc = r["first_contact"]
    assert fc["unit"] == "deg"
    lo, hi = fc["value"]
    assert lo <= expected <= hi + 0.001
    assert hi - lo <= 0.05
    assert fc["proven_first"] is True
    assert r["moving"] == "bar.stl" and r["fixed"] == "post.stl"


def test_collision_clear_rotation_is_certified(tmp_path):
    post, bar = bar_and_post()
    params = {"motion": {"type": "rotate", "axis": [0, 0, 1], "origin": [0, 0, 0],
                         "angle_deg": 10}, "steps": 4}
    r = run(tmp_path, "geometry_collision", params, [("post.stl", post), ("bar.stl", bar)])
    assert r["clear"] is True
    assert r["first_contact"] is None
    assert r["certified_clear"] is True
    assert r["uncertain_intervals"] == []
    # The smallest gap is at the end (10 deg): corner (32, 10) to the bar's
    # leading face, whose offset from the axis is 1 mm.
    t = math.radians(10)
    expected_gap = -32 * math.sin(t) + 10 * math.cos(t) - 1
    assert r["min_gap_mm"] == pytest.approx(expected_gap, abs=1e-6)


def test_collision_without_refinement_reports_the_coarse_bracket(tmp_path):
    post, bar = bar_and_post()
    expected = math.degrees(math.atan2(10, 32) - math.asin(1 / math.hypot(32, 10)))
    params = {"motion": {"type": "rotate", "axis": [0, 0, 1], "origin": [0, 0, 0],
                         "angle_deg": 30}, "steps": 6, "max_evaluations": 7}
    r = run(tmp_path, "geometry_collision", params, [("post.stl", post), ("bar.stl", bar)])
    lo, hi = r["first_contact"]["value"]
    # No pose beyond the seven samples is evaluated; the lower end may still
    # move past 15 deg by the gap at 15 deg divided by the fastest point speed.
    assert hi == pytest.approx(20)
    assert 15 <= lo <= expected <= hi
    assert r["evaluations"] == 7
    assert r["first_contact"]["proven_first"] is False
    assert r["uncertain_intervals"] == [pytest.approx([10, 15])]


def test_collision_starting_in_contact_and_invalid_motions(tmp_path):
    files = [("a.stl", box_stl()), ("b.stl", box_stl(origin=(5, 0, 0)))]
    r = run(tmp_path, "geometry_collision",
            {"motion": {"type": "translate", "vector": [5, 0, 0]}}, files, label="s")
    assert r["first_contact"]["fraction"] == [0, 0]
    bad = [
        {"motion": {"type": "translate", "vector": [0, 0, 0]}},
        {"motion": {"type": "rotate", "axis": [0, 0, 0], "angle_deg": 10}},
        {"motion": {"type": "rotate", "axis": [0, 0, 1], "angle_deg": 400}},
        {"motion": {"type": "twist"}},
        {"motion": {"type": "translate", "vector": [1, 0, 0]}, "steps": 0},
        {"motion": {"type": "translate", "vector": [1, 0, 0]}, "max_evaluations": 2},
        {"motion": {"type": "translate", "vector": [1, 0, 0]},
         "start": {"rotation": [[1, 0, 0], [0, 1, 0], [0, 0, -1]]}},
    ]
    for i, params in enumerate(bad):
        with pytest.raises(ValueError):
            run(tmp_path, "geometry_collision", params, files, label="b%d" % i)


def test_collision_start_pose_is_a_proper_rotation(tmp_path):
    # Rotate the moving box 90 deg about z at the start: 10 x 20 becomes 20 x 10.
    params = {"motion": {"type": "translate", "vector": [-50, 0, 0]},
              "start": {"rotation": [[0, -1, 0], [1, 0, 0], [0, 0, 1]],
                        "translation": [70, 0, 0]}}
    r = run(tmp_path, "geometry_collision", params,
            [("a.stl", box_stl()), ("b.stl", box_stl())])
    # After the start pose, b spans x in [50, 70]; contact when its face x=50 reaches 10.
    lo, hi = r["first_contact"]["value"]
    assert lo <= 40 + 1e-9 and hi >= 40 - 0.002


def stl_of(*meshes):
    """One STL holding every (vertices, faces) mesh as its own shell, in order."""
    return stl_binary(tris_of(*combine(*meshes)))


def cavity_box(cavity_first=False):
    """A 10 mm cube with a 6 mm cavity (inward-facing shell) at (2, 2, 2)."""
    outer = box((10, 10, 10))
    v, f = box((6, 6, 6), (2, 2, 2))
    inner = (v, f[:, ::-1])
    return (inner, outer) if cavity_first else (outer, inner)


TRANSLATE_X = {"motion": {"type": "translate", "vector": [1, 0, 0]}}


@pytest.mark.parametrize("nested_first", [False, True])
def test_collision_finds_a_nested_moving_shell_in_either_shell_order(tmp_path, nested_first):
    remote, nested = box((1, 1, 1), (30, 0, 0)), box((1, 1, 1), (2, 2, 2))
    shells = (nested, remote) if nested_first else (remote, nested)
    files = [("fixed.stl", box_stl((10, 10, 10))), ("moving.stl", stl_of(*shells))]
    r = run(tmp_path, "geometry_collision", TRANSLATE_X, files, label="c")
    assert r["clear"] is False and r["certified_clear"] is False
    assert r["first_contact"]["fraction"] == [0, 0]
    assert r["min_gap_mm"] == 0
    q = run(tmp_path, "geometry_clearance", {}, files, label="q")
    assert q["state"] == "interfering" and q["intersection_volume_mm3"] == pytest.approx(1)


@pytest.mark.parametrize("nested_first", [False, True])
def test_collision_finds_a_nested_fixed_shell_with_inputs_swapped(tmp_path, nested_first):
    remote, nested = box((1, 1, 1), (30, 0, 0)), box((1, 1, 1), (2, 2, 2))
    shells = (nested, remote) if nested_first else (remote, nested)
    files = [("fixed.stl", stl_of(*shells)), ("moving.stl", box_stl((10, 10, 10)))]
    r = run(tmp_path, "geometry_collision", TRANSLATE_X, files)
    assert r["clear"] is False and r["certified_clear"] is False
    assert r["first_contact"]["fraction"] == [0, 0]


@pytest.mark.parametrize("entering_first", [False, True])
def test_collision_finds_a_shell_that_ends_inside_during_the_motion(tmp_path, entering_first):
    # A thin shell starts 1 mm left of the cube and ends deep inside it; it
    # crosses the wall in under 0.2 % of the move, between the sampled poses.
    remote, entering = box((1, 1, 1), (40, 0, 0)), box((0.01, 1, 1), (-1.01, 4.5, 4.5))
    shells = (entering, remote) if entering_first else (remote, entering)
    params = {"motion": {"type": "translate", "vector": [5.5, 0, 0]}, "steps": 1,
              "max_evaluations": 6}
    r = run(tmp_path, "geometry_collision", params,
            [("fixed.stl", box_stl((10, 10, 10))), ("moving.stl", stl_of(*shells))])
    assert r["clear"] is False and r["certified_clear"] is False
    lo, hi = r["first_contact"]["value"]
    assert lo <= 1 + 1e-9 <= hi + 1e-9


@pytest.mark.parametrize("cavity_first", [False, True])
def test_collision_inside_a_cavity_is_certified_clear(tmp_path, cavity_first):
    hollow = stl_of(*cavity_box(cavity_first))
    small = box_stl((1, 1, 1), (4, 4, 4))
    # Moving the small cube 1 mm along x keeps it 2 mm from the cavity walls;
    # moving the hollow cube instead brings a cavity wall to 1 mm.
    for label, files, gap in (("f", [("hollow.stl", hollow), ("small.stl", small)], 2),
                              ("m", [("small.stl", small), ("hollow.stl", hollow)], 1)):
        r = run(tmp_path, "geometry_collision", TRANSLATE_X, files, label=label)
        assert r["clear"] is True and r["certified_clear"] is True, label
        assert r["min_gap_mm"] == pytest.approx(gap), label
        q = run(tmp_path, "geometry_clearance", {}, files, label=label + "q")
        assert q["state"] == "separated" and q["gap_mm"] == pytest.approx(2)
        assert q["containment"] == "none"


def test_collision_of_separate_far_shells_is_certified_clear(tmp_path):
    shells = (box((1, 1, 1), (30, 0, 0)), box((1, 1, 1), (2, 2, 20)))
    r = run(tmp_path, "geometry_collision", TRANSLATE_X,
            [("fixed.stl", box_stl((10, 10, 10))), ("moving.stl", stl_of(*shells))])
    assert r["clear"] is True and r["certified_clear"] is True
    assert r["min_gap_mm"] == pytest.approx(10)


def test_collision_refuses_when_the_shell_check_exceeds_its_work_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(mesh, "MAX_INSIDE_WORK", 10, raising=False)
    shells = (box((1, 1, 1), (30, 0, 0)), box((1, 1, 1), (2, 2, 2)))
    with pytest.raises(ValueError, match="more work"):
        run(tmp_path, "geometry_collision", TRANSLATE_X,
            [("fixed.stl", box_stl((10, 10, 10))), ("moving.stl", stl_of(*shells))])


# ---------------------------------------------------------------------------
# geometry_assembly
# ---------------------------------------------------------------------------


def pair_of(report, x, y):
    for p in report["pairs"]:
        if {p["a"], p["b"]} == {x, y}:
            return p
    raise AssertionError("pair missing")


def test_assembly_of_files(tmp_path):
    files = [("a.stl", box_stl()), ("b.stl", box_stl(origin=(10, 0, 0))),
             ("c.stl", box_stl(origin=(15, 0, 0))), ("d.stl", box_stl(origin=(0, 23, 0)))]
    r = run(tmp_path, "geometry_assembly", {}, files)
    assert [p["name"] for p in r["parts"]] == ["a.stl", "b.stl", "c.stl", "d.stl"]
    assert pair_of(r, "a.stl", "b.stl")["state"] == "contact"
    bc = pair_of(r, "b.stl", "c.stl")
    assert bc["state"] == "interfering"
    assert bc["intersection_volume_mm3"] == pytest.approx(300)
    assert pair_of(r, "a.stl", "d.stl")["gap_mm"] == pytest.approx(3)
    assert r["summary"] == {"parts": 4, "pairs": 6, "interfering": 1, "contact": 1,
                            "separated": 4, "indeterminate": 0, "below_min_gap": 0}


def test_assembly_reports_a_part_nested_inside_another(tmp_path):
    files = [("big.stl", box_stl((1000, 1000, 1000))),
             ("tiny.stl", box_stl((0.1, 0.1, 0.1), (1, 1, 1))),
             ("side.stl", box_stl((1, 1, 1), (1010, 0, 0)))]
    r = run(tmp_path, "geometry_assembly", {"min_gap_mm": 5}, files)
    p = pair_of(r, "big.stl", "tiny.stl")
    assert p["state"] == "interfering" and p["gap_mm"] is None
    assert p["containment"] == "b_in_a" and p["below_min_gap"] is False
    assert p["intersection_volume_mm3"] == pytest.approx(0.001, rel=1e-3)
    assert r["summary"]["interfering"] == 1 and r["summary"]["separated"] == 2


def test_assembly_of_3mf_build_items(tmp_path):
    v, f = box()
    res = '<object id="1" type="model">%s</object>' % mesh_xml(v, f)
    build = ('<item objectid="1"/>'
             '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 5 0 0"/>'
             '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 30 0 0"/>')
    data = threemf_bytes(model_xml(res, build))
    r = run(tmp_path, "geometry_assembly", {"min_gap_mm": 16}, [("plate.3mf", data)])
    names = [p["name"] for p in r["parts"]]
    assert names == ["plate.3mf#1", "plate.3mf#2", "plate.3mf#3"]
    assert pair_of(r, "plate.3mf#1", "plate.3mf#2")["intersection_volume_mm3"] == pytest.approx(300)
    assert pair_of(r, "plate.3mf#1", "plate.3mf#3")["gap_mm"] == pytest.approx(20)
    p23 = pair_of(r, "plate.3mf#2", "plate.3mf#3")
    assert p23["gap_mm"] == pytest.approx(15)
    assert p23["below_min_gap"] is True
    assert r["summary"]["below_min_gap"] == 1


def test_assembly_needs_two_parts(tmp_path):
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_assembly", {}, [("a.stl", box_stl())])


# ---------------------------------------------------------------------------
# geometry_thickness
# ---------------------------------------------------------------------------


def test_thickness_of_a_plate(tmp_path):
    params = {"samples": 1000, "min_wall_mm": 2.5}
    r = run(tmp_path, "geometry_thickness", params, [("plate.stl", box_stl((40, 40, 2)))])
    t = r["thickness"]
    assert t["samples"] == 1000
    assert t["hits"] == 1000
    assert t["min_mm"] == pytest.approx(2.0, abs=1e-9)
    assert t["median_mm"] == pytest.approx(2.0, abs=1e-9)
    assert t["max_mm"] == pytest.approx(40.0, abs=1e-9)
    assert t["below_min_wall"] / 1000 == pytest.approx(3200 / 3520, abs=0.05)
    assert t["sample_spacing_mm"] == pytest.approx(math.sqrt(3520 / 1000), rel=1e-6)
    assert len(t["thinnest"]) <= 10
    again = run(tmp_path, "geometry_thickness", params, [("plate.stl", box_stl((40, 40, 2)))],
                label="again")
    assert again["thickness"] == t


def test_thickness_of_a_tube_wall(tmp_path):
    import manifold3d
    tube = (manifold3d.Manifold.cylinder(20, 10, 10, 128)
            - manifold3d.Manifold.cylinder(22, 9, 9, 128).translate([0, 0, -1]))
    r = run(tmp_path, "geometry_thickness", {"samples": 400},
            [("tube.stl", stl_binary(mf_tris(tube)))])
    t = r["thickness"]
    assert t["min_mm"] == pytest.approx(1.0, abs=0.01)
    assert t["median_mm"] == pytest.approx(1.0, abs=0.01)


def test_thickness_rejects_open_meshes_and_bad_sample_counts(tmp_path):
    v, f = box()
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_thickness", {}, [("o.stl", stl_binary(tris_of(v, f[2:])))])
    for n in (0, 5000, 2.5):
        with pytest.raises(ValueError):
            run(tmp_path, "geometry_thickness", {"samples": n}, [("b.stl", box_stl())])


# ---------------------------------------------------------------------------
# geometry_printability
# ---------------------------------------------------------------------------


def checks(report):
    return {f["check"]: f for f in report["findings"]}


def test_printability_clean_cube(tmp_path):
    r = run(tmp_path, "geometry_printability", {"build_volume_mm": [256, 256, 256]},
            [("cube.stl", box_stl((20, 20, 20)))])
    assert r["ok"] is True
    assert [f for f in r["findings"] if f["severity"] != "info"] == []
    assert r["bed"]["contact_area_mm2"] == pytest.approx(400)
    assert r["overhangs"]["area_mm2"] == 0
    assert r["build_volume"]["fits"] is True


def test_printability_t_shape_overhangs(tmp_path):
    import manifold3d
    t = (manifold3d.Manifold.cube([10, 10, 20]).translate([10, 0, 0])
         + manifold3d.Manifold.cube([30, 10, 5]).translate([0, 0, 20]))
    r = run(tmp_path, "geometry_printability", {}, [("t.stl", stl_binary(mf_tris(t)))])
    assert r["bed"]["contact_area_mm2"] == pytest.approx(100)
    assert r["overhangs"]["area_mm2"] == pytest.approx(200)
    assert len(r["overhangs"]["regions"]) == 2
    assert all(g["area_mm2"] == pytest.approx(100) for g in r["overhangs"]["regions"])
    assert checks(r)["overhang"]["severity"] == "warning"
    assert r["ok"] is True


def test_printability_overhang_threshold_on_a_sloped_underside(tmp_path):
    # A wedge whose sloped side overhangs 30 deg from vertical.
    import manifold3d
    h = 10.0
    run_ = h * math.tan(math.radians(30))
    prism = manifold3d.Manifold.extrude(
        manifold3d.CrossSection([[[0, 0], [10, 0], [10 + run_, h], [0, h]]]), 5)
    # extrude along z: rotate so that the polygon's y becomes z
    wedge = prism.rotate([90, 0, 0]).translate([0, 5, 0])
    r = run(tmp_path, "geometry_printability", {"overhang_deg": 45},
            [("w.stl", stl_binary(mf_tris(wedge)))])
    assert r["overhangs"]["area_mm2"] == 0
    r = run(tmp_path, "geometry_printability", {"overhang_deg": 20},
            [("w.stl", stl_binary(mf_tris(wedge)))], label="steep")
    assert r["overhangs"]["area_mm2"] == pytest.approx(5 * h / math.cos(math.radians(30)))


def test_printability_findings_for_islands_thin_walls_size_and_holes(tmp_path):
    tris = np.vstack([tris_of(*box((20, 20, 2))), tris_of(*box((5, 5, 3), (40, 0, 5)))])
    r = run(tmp_path, "geometry_printability", {}, [("isl.stl", stl_binary(tris))], label="i")
    assert checks(r)["floating_shell"]["severity"] == "warning"
    thin = run(tmp_path, "geometry_printability", {"min_wall_mm": 0.8},
               [("fin.stl", box_stl((20, 0.4, 10)))], label="t")
    assert checks(thin)["thin_wall"]["severity"] == "warning"
    assert thin["thickness"]["min_mm"] == pytest.approx(float(np.float32(0.4)), abs=1e-9)
    big = run(tmp_path, "geometry_printability", {"build_volume_mm": [10, 10, 10]},
              [("cube.stl", box_stl((20, 20, 20)))], label="b")
    assert checks(big)["build_volume"]["severity"] == "error"
    assert big["ok"] is False
    v, f = box()
    hole = run(tmp_path, "geometry_printability", {},
               [("o.stl", stl_binary(tris_of(v, f[2:])))], label="h")
    assert checks(hole)["watertight"]["severity"] == "error"
    assert hole["thickness"] is None
    raised = run(tmp_path, "geometry_printability", {}, [("r.stl", box_stl(origin=(0, 0, 4)))],
                 label="r")
    assert checks(raised)["bed_offset"]["severity"] == "info"


def test_printability_pointed_bottom_has_tiny_bed_contact(tmp_path):
    v = np.array([[0, 0, 0], [5, 0, 5], [0, 5, 5], [-5, 0, 5], [0, -5, 5], [0, 0, 10]], float)
    f = np.array([[0, 2, 1], [0, 3, 2], [0, 4, 3], [0, 1, 4],
                  [5, 1, 2], [5, 2, 3], [5, 3, 4], [5, 4, 1]])
    r = run(tmp_path, "geometry_printability", {}, [("oct.stl", stl_binary(tris_of(v, f)))])
    assert r["bed"]["contact_area_mm2"] == 0
    assert checks(r)["bed_contact"]["severity"] == "error"


# ---------------------------------------------------------------------------
# geometry_compare
# ---------------------------------------------------------------------------


def test_compare_identical_geometry_in_two_formats(tmp_path):
    v, f = box()
    mf = threemf_bytes(model_xml('<object id="1" type="model">%s</object>' % mesh_xml(v, f),
                                 '<item objectid="1"/>'))
    r = run(tmp_path, "geometry_compare", {}, [("old.stl", box_stl()), ("new.3mf", mf)])
    assert r["identical"] is True
    assert r["identity"]["verified"] is True
    assert r["delta"]["volume_mm3"] == 0
    assert r["deviation"]["max_mm"] == 0


SQUARE = [[0, 0, 0], [2, 0, 0], [2, 2, 0], [0, 2, 0], [1, 1, 0]]
FAN = [[0, 1, 4], [1, 2, 4], [2, 3, 4], [3, 0, 4]]


@pytest.mark.parametrize("samples", [1, 2, 200])
def test_compare_missing_face_with_the_same_vertices_is_not_identical(tmp_path, samples):
    r = run(tmp_path, "geometry_compare", {"samples": samples},
            [("old.stl", stl_binary(tris_of(SQUARE, FAN))),
             ("new.stl", stl_binary(tris_of(SQUARE, FAN[1:])))])
    assert r["identical"] is not True
    assert r["identity"]["verified"] is False
    if r["identical"] is False:
        assert r["deviation"]["max_mm"] > r["tolerance_mm"]


def test_compare_tells_sampled_agreement_from_verified_identity(tmp_path):
    split = [[0, 1, 2], [0, 2, 3]]
    other = [[0, 1, 3], [1, 2, 3]]
    r = run(tmp_path, "geometry_compare", {},
            [("old.stl", stl_binary(tris_of(SQUARE, split))),
             ("new.stl", stl_binary(tris_of(SQUARE, other)))])
    assert r["deviation"]["max_mm"] == 0
    assert r["identity"]["sampled_agreement"] is True
    assert r["identity"]["verified"] is False
    assert r["identical"] is None


def test_compare_verifies_identity_within_the_tolerance(tmp_path):
    v, f = box()
    near = run(tmp_path, "geometry_compare", {"tolerance_mm": 0.001},
               [("old.stl", box_stl()), ("new.obj", obj_text(v + [0.0004, 0, 0], f))],
               label="near")
    assert near["identical"] is True and near["identity"]["verified"] is True
    far = run(tmp_path, "geometry_compare", {"tolerance_mm": 0.001},
              [("old.stl", box_stl()), ("new.obj", obj_text(v + [0.002, 0, 0], f))], label="far")
    assert far["identical"] is False and far["identity"]["verified"] is False


def test_compare_bump_revision(tmp_path):
    import manifold3d
    old = manifold3d.Manifold.cube([10, 20, 3])
    new = old + manifold3d.Manifold.cube([2, 2, 1]).translate([4, 9, 3])
    r = run(tmp_path, "geometry_compare", {"tolerance_mm": 0.01},
            [("old.stl", stl_binary(mf_tris(old))), ("new.stl", stl_binary(mf_tris(new)))])
    assert r["identical"] is False
    assert r["delta"]["volume_mm3"] == pytest.approx(4)
    assert r["delta"]["bounds_max"] == pytest.approx([0, 0, 1])
    assert r["volumes"]["added_mm3"] == pytest.approx(4)
    assert r["volumes"]["removed_mm3"] == pytest.approx(0, abs=1e-9)
    assert r["deviation"]["new_to_old"]["max_mm"] == pytest.approx(1.0, abs=1e-9)
    regions = r["changed_regions"]
    assert len(regions) == 1
    lo, hi = regions[0]["bounds"]["min"], regions[0]["bounds"]["max"]
    assert lo[0] >= 4 - 1e-6 and hi[0] <= 6 + 1e-6 and hi[2] == pytest.approx(4)


def test_compare_shifted_revision(tmp_path):
    r = run(tmp_path, "geometry_compare", {},
            [("old.stl", box_stl()), ("new.stl", box_stl(origin=(0.5, 0, 0)))])
    assert r["delta"]["volume_mm3"] == pytest.approx(0, abs=1e-9)
    assert r["delta"]["bounds_min"] == pytest.approx([0.5, 0, 0])
    assert r["deviation"]["max_mm"] == pytest.approx(0.5, abs=1e-9)
    assert r["volumes"]["added_mm3"] == pytest.approx(30)
    assert r["volumes"]["removed_mm3"] == pytest.approx(30)
    assert "lower bound" in r["deviation"]["method"]


# ---------------------------------------------------------------------------
# geometry_reference
# ---------------------------------------------------------------------------


def png_bytes(draw_fn, size=(400, 200), mode="L", bg=255):
    from PIL import Image, ImageDraw
    img = Image.new(mode, size, bg)
    draw_fn(ImageDraw.Draw(img))
    out = io.BytesIO()
    img.save(out, format="PNG")
    return out.getvalue()


def test_reference_image_rectangle_matches_box_front_view(tmp_path):
    ref = png_bytes(lambda d: d.rectangle([50, 55, 349, 144], fill=0))
    r = run(tmp_path, "geometry_reference", {"view": "front", "resolution": 256},
            [("box.stl", box_stl()), ("ref.png", ref)])
    assert r["reference_kind"] == "image"
    assert r["iou"] >= 0.97
    assert r["aspect"]["mesh"] == pytest.approx(0.3, rel=0.02)
    assert r["aspect"]["reference"] == pytest.approx(90 / 300, rel=0.02)
    out = sorted(p.name for p in (tmp_path / "out").iterdir())
    assert out == ["overlay.png", "silhouette.png"]
    from PIL import Image
    with Image.open(tmp_path / "out" / "overlay.png") as im:
        assert im.format == "PNG" and im.mode == "RGB"
    assert {f["name"] for f in r["files"]} == {"overlay.png", "silhouette.png"}


def test_reference_image_ellipse_scores_lower(tmp_path):
    ref = png_bytes(lambda d: d.ellipse([50, 55, 349, 144], fill=0))
    r = run(tmp_path, "geometry_reference", {"view": "front"},
            [("box.stl", box_stl()), ("ref.png", ref)])
    assert 0.70 < r["iou"] < 0.85


def test_reference_transparent_png_uses_alpha(tmp_path):
    ref = png_bytes(lambda d: d.rectangle([50, 55, 349, 144], fill=(10, 10, 10, 255)),
                    mode="RGBA", bg=(255, 255, 255, 0))
    r = run(tmp_path, "geometry_reference", {"view": "front"},
            [("box.stl", box_stl()), ("ref.png", ref)])
    assert r["foreground"] == "alpha"
    assert r["iou"] >= 0.97


def test_reference_mesh_against_mesh_in_millimetres(tmp_path):
    r = run(tmp_path, "geometry_reference", {"view": "top", "resolution": 512},
            [("a.stl", box_stl()), ("b.stl", box_stl(origin=(1, 0, 0)))])
    assert r["reference_kind"] == "mesh"
    assert r["iou"] == pytest.approx(9 * 20 / (11 * 20), abs=0.01)
    px = r["pixel_mm"]
    assert r["outline_deviation_mm"]["max"] == pytest.approx(1.0, abs=2 * px)


def test_reference_rejects_bad_images_and_views(tmp_path):
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_reference", {"view": "front"},
            [("box.stl", box_stl()), ("ref.png", b"\x89PNG\r\n\x1a\nnot really")])
    ref = png_bytes(lambda d: d.rectangle([50, 55, 349, 144], fill=0))
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_reference", {"view": "diagonal"},
            [("box.stl", box_stl()), ("ref.png", ref)])
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_reference", {"view": "front"},
            [("box.stl", box_stl()), ("ref.png", png_bytes(lambda d: None))])
    with pytest.raises(ValueError):
        run(tmp_path, "geometry_reference", {"view": "front", "resolution": 4096},
            [("box.stl", box_stl()), ("ref.png", ref)])


# ---------------------------------------------------------------------------
# Dense meshes against independent oracles
#
# The fixtures above are small enough to fit in one search run; these use
# about a thousand triangles or more so that the pruned searches (distance, rays, points)
# really skip work, and check them against manifold3d or a brute-force loop.
# Oracles see the same float32-rounded coordinates the STL carries.
# ---------------------------------------------------------------------------


def rounded(m):
    """m rebuilt from float32-rounded vertices, as the STL will store it."""
    import manifold3d
    g = m.to_mesh64()
    v = np.asarray(g.vert_properties)[:, :3].astype(np.float32).astype(np.float64)
    return manifold3d.Manifold(manifold3d.Mesh64(
        vert_properties=np.array(v, dtype=np.float64),
        tri_verts=np.array(g.tri_verts, dtype=np.uint64)))


def dense_pair(seed):
    import manifold3d
    rng = np.random.default_rng(seed)
    a = manifold3d.Manifold.sphere(10, 48).rotate(list(rng.uniform(-180, 180, 3)))
    b = (manifold3d.Manifold.cube([12, 6, 4], True)
         + manifold3d.Manifold.cylinder(14, 2, 2, 40).translate([0, 0, -7]))
    b = b.rotate(list(rng.uniform(-180, 180, 3))).translate(list(rng.uniform(-20, 20, 3)))
    return rounded(a), rounded(b)


@pytest.mark.parametrize("seed", range(6))
def test_clearance_of_dense_parts_matches_manifold3d(tmp_path, seed):
    a, b = dense_pair(seed)
    assert len(mf_tris(a)) > 1000  # many search runs of 16 triangles
    r = run(tmp_path, "geometry_clearance", {},
            [("a.stl", stl_binary(mf_tris(a))), ("b.stl", stl_binary(mf_tris(b)))])
    overlap = (a ^ b).volume()
    if overlap > 1e-6:
        assert r["state"] == "interfering"
        assert r["intersection_volume_mm3"] == pytest.approx(overlap, rel=1e-6)
    else:
        assert r["state"] == "separated"
        assert r["gap_mm"] == pytest.approx(a.min_gap(b, 100.0), abs=1e-9)
        pa, pb = np.array(r["closest"]["a"]), np.array(r["closest"]["b"])
        assert np.linalg.norm(pa - pb) == pytest.approx(r["gap_mm"], abs=1e-9)


def brute_point_distance(p, tris):
    """Plane projection when it falls inside, else the nearest edge point."""
    a, b, c = tris[:, 0], tris[:, 1], tris[:, 2]
    n = np.cross(b - a, c - a)
    n /= np.linalg.norm(n, axis=1)[:, None]
    q = p - ((p - a) * n).sum(1)[:, None] * n
    inside = np.ones(len(tris), dtype=bool)
    for x, y in ((a, b), (b, c), (c, a)):
        inside &= (np.cross(y - x, q - x) * n).sum(1) >= 0
    best = np.where(inside, np.linalg.norm(p - q, axis=1), np.inf)
    for x, y in ((a, b), (b, c), (c, a)):
        e = y - x
        s = np.clip(((p - x) * e).sum(1) / (e * e).sum(1), 0, 1)
        best = np.minimum(best, np.linalg.norm(p - (x + s[:, None] * e), axis=1))
    return best.min()


def test_measure_point_distances_on_a_dense_mesh_match_brute_force(tmp_path):
    a, _ = dense_pair(1)
    tris = mf_tris(a)
    rng = np.random.default_rng(7)
    pts = np.vstack([rng.uniform(-30, 30, (12, 3)), rng.uniform(-5, 5, (4, 3))])
    r = run(tmp_path, "geometry_measure", {"points": pts.tolist()}, [("s.stl", stl_binary(tris))])
    for p, rep in zip(pts, r["points"]):
        assert rep["distance_mm"] == pytest.approx(brute_point_distance(p, tris), abs=1e-9)
        assert rep["inside"] is bool(np.linalg.norm(p) < 9.9)


def test_thickness_of_a_dense_spherical_shell(tmp_path):
    import manifold3d
    shell = manifold3d.Manifold.sphere(10, 64) - manifold3d.Manifold.sphere(8, 64)
    r = run(tmp_path, "geometry_thickness", {"samples": 600},
            [("shell.stl", stl_binary(mf_tris(shell)))])
    t = r["thickness"]
    assert t["hits"] == 600
    # Facets sit inside the true spheres by at most r(1 - cos(pi/64)) < 0.013 mm.
    assert 1.97 < t["min_mm"] <= t["median_mm"] < 2.03


def test_collision_of_a_dense_sphere_against_a_wall(tmp_path):
    import manifold3d
    ball = rounded(manifold3d.Manifold.sphere(5, 40).rotate([10, 20, 30]).translate([30, 0, 0]))
    tris = mf_tris(ball)
    wall = box((2, 40, 40), (-2, -20, -20))
    params = {"motion": {"type": "translate", "vector": [-40, 0, 0]}, "steps": 10,
              "resolution_mm": 0.001}
    r = run(tmp_path, "geometry_collision", params,
            [("wall.stl", stl_binary(tris_of(*wall))), ("ball.stl", stl_binary(tris))])
    expected = tris[:, :, 0].min()  # the lowest vertex reaches the wall face x = 0
    lo, hi = r["first_contact"]["value"]
    assert lo - 1e-9 <= expected <= hi + 1e-9
    assert hi - lo <= 0.001 + 1e-9
    assert r["first_contact"]["proven_first"] is True


# ---------------------------------------------------------------------------
# The examples in mesh.md
# ---------------------------------------------------------------------------

DOC = pathlib.Path(__file__).resolve().parent.parent / "mesh.md"
DOC_ROW = re.compile(r"^\| `(geometry_[a-z]+)` \| ([^|]+) \| `(\{.*?\})` \|", re.M)
DOC_FILES = {
    "part.stl": box_stl(),
    "a.stl": box_stl(),
    "b.stl": box_stl(origin=(0, 0, 5)),
    "c.stl": box_stl(origin=(0, 0, 10)),
    "fixed.stl": box_stl(),
    "moving.stl": box_stl(origin=(0, 0, 10)),
    "old.stl": box_stl(),
    "new.stl": box_stl(size=(10, 20, 4)),
}


def doc_png():
    from PIL import Image, ImageDraw
    im = Image.new("L", (240, 112), 255)
    ImageDraw.Draw(im).rectangle((20, 20, 219, 79), fill=0)  # 200 x 60 px, as 10 x 3 mm
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_every_operation_has_a_working_example_in_the_docs(tmp_path):
    rows = DOC_ROW.findall(DOC.read_text(encoding="utf-8"))
    assert [r[0] for r in rows] == list(mesh.OPERATIONS)
    for k, (operation, files, params) in enumerate(rows):
        names = re.findall(r"`([^`]+)`", files)
        data = [(n, doc_png() if n.endswith(".png") else DOC_FILES[n]) for n in names]
        report = run(tmp_path / str(k), operation, json.loads(params), data)
        assert report["operation"] == operation
        assert report["units"] == "mm"
