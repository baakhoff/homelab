import importlib
import json
import math
import struct
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter

import cadquery as cq
import pytest


@pytest.fixture
def run():
    return importlib.import_module('geometry_worker.cad').run


def test_box_export_reopens_in_all_three_formats(run, tmp_path):
    params = {'recipe': [{'op': 'box', 'size': [10, 20, 3]}], 'formats': ['step', 'stl', '3mf']}
    report = run('cad_export', params, {}, tmp_path)
    assert report['volume_mm3'] == pytest.approx(600)
    assert set(report['files']) == {'model.step', 'model.stl', 'model.3mf', 'source.json', 'parameters.json'}
    assert cq.importers.importStep(str(tmp_path / 'model.step')).val().Volume() == pytest.approx(600)

    # Read the binary STL and the 3MF package independently of the engine.
    stl = (tmp_path / 'model.stl').read_bytes()
    count, = struct.unpack_from('<I', stl, 80)
    triangles = [tuple(values[3:12]) for values in struct.iter_unpack('<12fH', stl[84:])]
    assert count == len(triangles) == 12
    with zipfile.ZipFile(tmp_path / 'model.3mf') as archive:
        assert archive.testzip() is None
        assert b'Target="/3D/3dmodel.model"' in archive.read('_rels/.rels')
        content_types = ET.fromstring(archive.read('[Content_Types].xml'))
        assert any(t.attrib == {'Extension': 'model',
                                'ContentType': 'application/vnd.ms-package.3dmanufacturing-3dmodel+xml'}
                   for t in content_types)
        root = ET.fromstring(archive.read('3D/3dmodel.model'))
    assert root.attrib['unit'] == 'millimeter'
    obj = root.find('./{*}resources/{*}object')
    item = root.find('./{*}build/{*}item')
    assert obj is not None and item is not None
    assert item.attrib['objectid'] == obj.attrib['id']
    points = [tuple(float(v.attrib[k]) for k in 'xyz') for v in obj.findall('./{*}mesh/{*}vertices/{*}vertex')]
    faces = [tuple(int(f.attrib[k]) for k in ('v1', 'v2', 'v3')) for f in obj.findall('./{*}mesh/{*}triangles/{*}triangle')]
    assert len(points) == 8  # welded, not independent face vertices
    assert Counter(triangles) == Counter(tuple(c for i in face for c in points[i]) for face in faces)
    directed_edges = Counter((f[i - 1], f[i]) for f in faces for i in range(3))
    assert all(n == directed_edges[(b, a)] == 1 for (a, b), n in directed_edges.items())
    assert [max(a) - min(a) for a in zip(*points)] == [10, 20, 3]
    assert {p[2] for p in points} == {0, 3}
    assert json.loads((tmp_path / 'source.json').read_text()) == {'recipe': params['recipe'], 'parameters': {}}
    assert json.loads((tmp_path / 'parameters.json').read_text()) == {}


def test_parameterized_profile_hole_rotation_and_translation(run, tmp_path):
    params = {
        'parameters': {'width': 12, 'thickness': 4},
        'recipe': [
            {'op': 'extrude', 'points': [[0, 0], [{'param': 'width'}, 0], [0, 8]], 'height': {'param': 'thickness'}},
            {'op': 'hole', 'center': [2, 2], 'radius': 1},
            {'op': 'rotate', 'axis': [0, 0, 1], 'angle': 90},
            {'op': 'translate', 'offset': [8, 2, 0]},
        ],
    }
    result = run('cad_evaluate', params, {}, tmp_path)
    assert result['volume_mm3'] == pytest.approx(192 - 4 * math.pi)
    assert result['bounds_mm']['min'] == pytest.approx([0, 2, 0])
    assert result['bounds_mm']['max'] == pytest.approx([8, 14, 4])
    assert result['solids'] == 1
    assert json.loads(json.dumps(result, allow_nan=False)) == result
    params['parameters']['width'] = 20
    assert run('cad_parameters', params, {}, tmp_path)['parameters']['width'] == 20
    assert run('cad_inspect', params, {}, tmp_path)['volume_mm3'] == pytest.approx(320 - 4 * math.pi)
    assert list(tmp_path.iterdir()) == []


def test_named_boolean_features_and_fillet(run, tmp_path):
    recipe = [
        {'op': 'box', 'id': 'base', 'size': [8, 8, 4]},
        {'op': 'box', 'id': 'other', 'size': [8, 8, 4], 'origin': [4, 0, 0]},
    ]
    for op, volume in (('union', 384), ('cut', 128), ('intersect', 128)):
        params = {'recipe': recipe + [{'op': op, 'target': 'base', 'tool': 'other'}]}
        assert run('cad_evaluate', params, {}, tmp_path)['volume_mm3'] == pytest.approx(volume)
    rounded = run('cad_inspect', {'recipe': recipe[:1] + [{'op': 'fillet', 'radius': 0.5, 'axis': 'z'}]}, {}, tmp_path)
    assert rounded['faces'] == 10
    assert rounded['volume_mm3'] == pytest.approx(256 - (4 - math.pi))


def test_step_only_inspection_and_replayable_step_modification(run, tmp_path):
    source = tmp_path / 'plate.stp'
    cq.Solid.makeBox(10, 20, 3).exportStep(str(source))
    inputs = {'plate.stp': source}
    out = tmp_path / 'out'
    out.mkdir()
    report = run('cad_inspect', {}, inputs, out)
    assert report['bounds_mm']['size'] == pytest.approx([10, 20, 3])
    assert run('cad_import', {}, inputs, out)['volume_mm3'] == pytest.approx(600)
    mod = {'recipe': [{'op': 'hole', 'center': [5, 10], 'radius': 2, 'depth': 1}]}
    run('cad_export', mod, inputs, out)
    replay = json.loads((out / 'source.json').read_text())
    assert replay['input'] == 'plate.stp'
    reimported = cq.importers.importStep(str(out / 'model.step')).val()
    assert reimported.Volume() == pytest.approx(600 - 4 * math.pi)
    new_out = tmp_path / 'new'
    new_out.mkdir()
    assert run('cad_evaluate', replay, inputs, new_out)['volume_mm3'] == pytest.approx(reimported.Volume())
    assert cq.importers.importStep(str(source)).val().Volume() == pytest.approx(600)


def test_sections_include_exact_area_and_hole_perimeter(run, tmp_path):
    recipe = [{'op': 'box', 'size': [10, 20, 3]}, {'op': 'hole', 'center': [5, 10], 'radius': 2}]
    params = {'recipe': recipe, 'axis': 'z', 'offset': 1}
    result = run('cad_section', params, {}, tmp_path)
    assert result['area_mm2'] == pytest.approx(200 - 4 * math.pi)
    assert result['perimeter_mm'] == pytest.approx(60 + 4 * math.pi)
    assert result['bounds_mm']['size'] == pytest.approx([10, 20, 0], abs=1e-6)
    assert result['wires'] == 2
    params['offset'] = 4
    result = run('cad_section', params, {}, tmp_path)
    assert result['area_mm2'] == result['perimeter_mm'] == result['wires'] == 0
    assert result['bounds_mm'] is None


@pytest.mark.parametrize(('op', 'params'), [
    ('cad_unknown', {}),
    ('cad_evaluate', {}),
    ('cad_evaluate', {'recipe': [{'op': 'box', 'size': [10, 20, True]}]}),
    ('cad_evaluate', {'recipe': [{'op': 'box', 'size': [10, 20, float('nan')]}]}),
    ('cad_evaluate', {'recipe': [{'op': 'box', 'size': [10, 20, 0]}]}),
    ('cad_evaluate', {'recipe': [{'op': 'box', 'size': [10, 20, 1e10]}]}),
    ('cad_evaluate', {'recipe': [{'op': 'box', 'size': [10, 20, {'param': 'absent'}]}]}),
    ('cad_evaluate', {'recipe': [{'op': 'box', 'size': [10, 20, 3], 'exec': 'unsafe'}]}),
    ('cad_evaluate', {'recipe': [{'op': 'box', 'size': [10, 20, 3]}] * 65}),
    ('cad_evaluate', {'recipe': [{'op': 'extrude', 'height': 2, 'points': [[0, 0], [2, 2], [0, 2], [2, 0]]}]}),
    ('cad_evaluate', {'recipe': [{'op': 'translate', 'offset': [0, 0, 0]}]}),
    ('cad_evaluate', {'recipe': [{'op': 'box', 'size': [10, 20, 3]}, {'op': 'hole', 'center': [150, 150], 'radius': 2}]}),
    ('cad_evaluate', {'recipe': [{'op': 'box', 'size': [10, 20, 3]}, {'op': 'fillet', 'radius': 40}]}),
    ('cad_export', {'recipe': [{'op': 'box', 'size': [10, 20, 3]}], 'formats': ['step', 'step']}),
    ('cad_export', {'recipe': [{'op': 'box', 'size': [10, 20, 3]}], 'formats': ['step', '../escape']}),
    ('cad_export', {'recipe': [{'op': 'box', 'size': [10, 20, 3]}], 'output': '../escape'}),
    ('cad_inspect', {'input': '../../secret.stp'}),
    ('cad_import', {'recipe': [{'op': 'box', 'size': [10, 20, 3]}]}),
])
def test_rejected_input_leaves_no_outputs(run, tmp_path, op, params):
    with pytest.raises(ValueError):
        run(op, params, {}, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_step_import_rejects_garbage_and_external_reference_sections(run, tmp_path):
    path = tmp_path / 'model.step'
    out = tmp_path / 'out'
    out.mkdir()
    path.write_bytes(b'not really a step file')
    with pytest.raises(ValueError):
        run('cad_import', {}, {'model.step': path}, out)
    cq.Solid.makeBox(1, 2, 3).exportStep(str(path))
    step = path.read_bytes()
    path.write_bytes(step.replace(b'DATA;', b'REFERENCE;\n#7=<https://example.invalid/part.step>;\nENDSEC;\nDATA;', 1))
    with pytest.raises(ValueError):
        run('cad_inspect', {}, {'model.step': path}, out)
    path.write_bytes(step.replace(b'DATA;', b'DATA;\n/* REFERENCE; ignored */', 1))
    assert run('cad_inspect', {}, {'model.step': path}, out)['volume_mm3'] == pytest.approx(6)
    assert list(out.iterdir()) == []


def test_step_converter_uses_mm(run, tmp_path):
    path = tmp_path / 'meters.step'
    cq.Solid.makeBox(.01, .02, .003).exportStep(str(path))
    lf = path.read_bytes()
    unit = b'SI_UNIT(.MILLI.,.METRE.)'
    assert unit in lf
    path.write_bytes(lf.replace(unit, b'SI_UNIT($,.METRE.)'))
    report = run('cad_inspect', {}, {'meters.step': path}, tmp_path)
    assert report['bounds_mm']['size'] == pytest.approx([10, 20, 3])
    assert report['volume_mm3'] == pytest.approx(600)


def test_bad_step_does_not_print_native_diagnostics(run, tmp_path, capfd):
    path = tmp_path / 'broken.step'
    path.write_bytes(b"ISO-10303-21; HEADER; FILE_DESCRIPTION(('test'),'2;1'); ENDSEC; "
                     b"DATA; #1=BAD_ENTITY(SYNTHETIC); ENDSEC; END-ISO-10303-21;")
    with pytest.raises(ValueError):
        run('cad_import', {}, {'broken.step': path}, tmp_path)
    assert capfd.readouterr() == ('', '')


def test_disjoint_curved_solids_keep_identical_triangles_and_positive_volume(run, tmp_path):
    recipe = [
        {'op': 'cylinder', 'id': 'left', 'radius': 2, 'height': 5},
        {'op': 'cylinder', 'id': 'right', 'radius': 2, 'height': 5, 'origin': [10, 0, 0]},
        {'op': 'union', 'target': 'left', 'tool': 'right'},
        {'op': 'rotate', 'axis': [1, 2, 3], 'angle': 20},
    ]
    report = run('cad_export', {'recipe': recipe, 'formats': ['3mf', 'stl']}, {}, tmp_path)
    assert report['volume_mm3'] == pytest.approx(40 * math.pi)
    assert report['solids'] == 2
    with zipfile.ZipFile(tmp_path / 'model.3mf') as archive:
        root = ET.fromstring(archive.read('3D/3dmodel.model'))
    stl = (tmp_path / 'model.stl').read_bytes()
    stl_triangles = Counter(tuple(row[3:12]) for row in struct.iter_unpack('<12fH', stl[84:]))
    triangles = Counter()
    objects = root.findall('./{*}resources/{*}object')
    assert len(objects) == 2
    for obj in objects:
        points = [tuple(float(v.attrib[k]) for k in 'xyz') for v in obj.findall('./{*}mesh/{*}vertices/{*}vertex')]
        faces = [tuple(int(f.attrib[k]) for k in ('v1', 'v2', 'v3')) for f in obj.findall('./{*}mesh/{*}triangles/{*}triangle')]
        triangles.update(tuple(c for i in face for c in points[i]) for face in faces)
        volume = sum(_tetrahedron(*(points[i] for i in face)) for face in faces)
        assert volume == pytest.approx(20 * math.pi, rel=0.005)
    assert triangles == stl_triangles


def _tetrahedron(a, b, c):
    return sum(a[i] * (b[i - 2] * c[i - 1] - b[i - 1] * c[i - 2]) for i in range(3)) / 6


def test_all_edge_fillet_exports_closed_matching_meshes_and_valid_step(run, tmp_path):
    recipe = [{'op': 'box', 'size': [20, 20, 10]}, {'op': 'fillet', 'radius': 2}]
    report = run('cad_export', {'recipe': recipe, 'formats': ['step', 'stl', '3mf']}, {}, tmp_path)

    box = cq.Solid.makeBox(20, 20, 10)
    exact_volume = box.fillet(2, box.Edges()).Volume()
    step = cq.importers.importStep(str(tmp_path / 'model.step')).val()
    assert step.isValid() and len(step.Solids()) == 1
    assert step.Volume() == pytest.approx(exact_volume, rel=1e-8)
    bb = step.BoundingBox()
    assert (bb.xlen, bb.ylen, bb.zlen) == pytest.approx((20, 20, 10))
    assert report['volume_mm3'] == pytest.approx(exact_volume)

    stl = (tmp_path / 'model.stl').read_bytes()
    count, = struct.unpack_from('<I', stl, 80)
    assert count == report['triangles'] > 12
    assert len(stl) == 84 + 50 * count
    stl_faces = [tuple(tuple(row[i:i + 3]) for i in (3, 6, 9))
                 for row in struct.iter_unpack('<12fH', stl[84:])]

    with zipfile.ZipFile(tmp_path / 'model.3mf') as archive:
        assert archive.testzip() is None
        model = ET.fromstring(archive.read('3D/3dmodel.model'))
    assert model.attrib['unit'] == 'millimeter'
    meshes = model.findall('./{*}resources/{*}object/{*}mesh')
    mesh, = meshes
    points = [tuple(float(v.attrib[k]) for k in 'xyz') for v in mesh.findall('./{*}vertices/{*}vertex')]
    mf_faces = [tuple(points[int(f.attrib[k])] for k in ('v1', 'v2', 'v3'))
                for f in mesh.findall('./{*}triangles/{*}triangle')]
    assert len(mf_faces) == count
    assert Counter(stl_faces) == Counter(mf_faces)
    assert all(math.isfinite(c) for f in mf_faces for v in f for c in v)
    for a, b, c in mf_faces:
        u, v = [q - p for p, q in zip(a, b)], [q - p for p, q in zip(a, c)]
        assert any(u[i - 2] * v[i - 1] != u[i - 1] * v[i - 2] for i in range(3))
    edges = Counter((f[i - 1], f[i]) for f in mf_faces for i in range(3))
    assert all(n == edges[(b, a)] == 1 for (a, b), n in edges.items())
    axes = tuple(zip(*(v for f in mf_faces for v in f)))
    assert [min(a) for a in axes] == pytest.approx([0, 0, 0], abs=1e-6)
    assert [max(a) for a in axes] == pytest.approx([20, 20, 10])
    assert sum(_tetrahedron(*f) for f in mf_faces) == pytest.approx(exact_volume, rel=0.001)


@pytest.mark.parametrize(('points', 'error'), [
    ([(1, 1, 1), (2, 2, 2), (3, 3, 3)], 'degenerate CAD mesh triangle'),
    ([(1, 1, 1), (2, 1, 1), (1, 2, 1)], 'open CAD mesh'),
])
def test_export_rejects_noncollapsed_invalid_triangles(run, tmp_path, monkeypatch, points, error):
    tessellate = cq.Solid.tessellate

    def with_invalid_triangle(self, *args):
        vertices, triangles = tessellate(self, *args)
        start = len(vertices)
        return vertices + [cq.Vector(*point) for point in points], triangles + [(start, start + 1, start + 2)]

    monkeypatch.setattr(cq.Solid, 'tessellate', with_invalid_triangle)
    with pytest.raises(ValueError, match=error):
        run('cad_export', {'recipe': [{'op': 'box', 'size': [20, 20, 10]}], 'formats': ['3mf']}, {}, tmp_path)
    assert not list(tmp_path.iterdir())


def test_collapsed_triangles_still_count_toward_raw_work_cap(run, tmp_path, monkeypatch):
    cad = importlib.import_module('geometry_worker.cad')
    tessellate = cq.Solid.tessellate

    def with_collapsed_triangle(self, *args):
        vertices, triangles = tessellate(self, *args)
        a, b, _ = triangles[0]
        return vertices + [vertices[a]], triangles + [(a, b, len(vertices))]

    monkeypatch.setattr(cq.Solid, 'tessellate', with_collapsed_triangle)
    monkeypatch.setattr(cad, 'MAX_TRIANGLES', 12)
    with pytest.raises(ValueError, match='CAD tessellation triangle limit'):
        run('cad_export', {'recipe': [{'op': 'box', 'size': [20, 20, 10]}], 'formats': ['stl']}, {}, tmp_path)
    assert not list(tmp_path.iterdir())


def test_export_never_overwrites_an_existing_result(run, tmp_path):
    output = tmp_path / 'model.step'
    output.write_bytes(b'existing result')
    with pytest.raises(ValueError):
        run('cad_export', {'recipe': [{'op': 'box', 'size': [10, 20, 3]}]}, {}, tmp_path)
    assert output.read_bytes() == b'existing result'
    assert list(tmp_path.iterdir()) == [output]
