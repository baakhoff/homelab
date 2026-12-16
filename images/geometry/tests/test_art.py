import json
import struct

import bpy
import pytest

from geometry_worker.art import run


def test_build_saves_editable_blend_and_json(tmp_path):
    params = {'objects': [{'type': 'box', 'name': 'Body', 'size': [10, 20, 3]}]}
    result = run('blender_build', params, {}, tmp_path)
    assert result['dimensions_mm'] == pytest.approx([10, 20, 3])
    assert result['triangles'] == 12
    assert json.loads((tmp_path / 'scene.json').read_text()) == params
    # Open only a file this test just built; the worker must never load a .blend.
    assert bpy.ops.wm.open_mainfile(filepath=str(tmp_path / 'scene.blend'), use_scripts=False) == {'FINISHED'}
    assert bpy.data.objects['Body'].type == 'MESH'
    assert bpy.context.scene.cycles.device == 'CPU'
    assert bpy.context.scene.unit_settings.scale_length == pytest.approx(.001)
    render = bpy.context.scene.render
    assert (render.resolution_x, render.resolution_y, render.film_transparent) == (256, 256, True)


def test_inspect_json_evaluates_a_transformed_authored_mesh(tmp_path):
    src = tmp_path / 'revision.json'
    src.write_text(json.dumps({'objects': [{
        'type': 'mesh', 'name': 'Plate',
        'vertices': [[0, 0, 0], [1, 0, 0], [1, 2, 0], [0, 2, 0]], 'faces': [[0, 1, 2, 3]],
        'location': [10, 20, 30], 'rotation_deg': [0, 0, 90], 'scale': [2, 3, 4],
        'modifiers': [{'type': 'solidify', 'thickness': 1}],
    }]}))
    out = tmp_path / 'out'
    out.mkdir()
    result = run('blender_inspect', {}, {'revision.json': src}, out)
    assert result['bounds_mm'][0] == pytest.approx([4, 20, 28])
    assert result['bounds_mm'][1] == pytest.approx([10, 22, 32])
    assert result['triangles'] == 12
    assert list(out.iterdir()) == []


def test_build_preserves_spline_material_camera_and_lights(tmp_path):
    params = {
        'objects': [{'type': 'curve', 'name': 'Rail', 'spline': 'bezier', 'radius': 0.5,
                     'points': [[0, 0, 0], [3, 2, 0], [6, 0, 2]], 'material': 'Glaze'}],
        'materials': {'Glaze': {'color': [.6, .1, .2], 'roughness': .4, 'metallic': .2}},
        'camera': {'location': [25, -25, 20], 'target': [3, 0, 0], 'ortho_scale': 14},
        'lights': [{'location': [10, 5, 12], 'target': [0, 0, 0], 'power': 5000, 'size': 5}],
    }
    result = run('blender_build', params, {}, tmp_path)
    assert result['triangles'] > 12
    assert bpy.ops.wm.open_mainfile(filepath=str(tmp_path / 'scene.blend'), use_scripts=False) == {'FINISHED'}
    rail = bpy.data.objects['Rail']
    assert rail.type == 'CURVE'
    assert len(rail.data.splines[0].bezier_points) == 3
    assert rail.data.materials[0].diffuse_color[:] == pytest.approx([.6, .1, .2, 1])
    assert bpy.context.scene.camera.data.ortho_scale == pytest.approx(14)
    assert [o.data.energy for o in bpy.context.scene.objects if o.type == 'LIGHT'] == [5000]


@pytest.mark.parametrize('param_patch', [
    {'camera': {'location': [0, 0, 0], 'target': [0, 0, 0]}},
    {'lights': [{'type': 'IES', 'location': [0, 0, 1]}]},
    {'materials': {'Paint': {'texture': '/malicious.png'}}},
    {'objects': [{'type': 'box', 'size': [1, True, 3]}]},
    {'objects': [{'type': 'box', 'size': [1, float('nan'), 3]}]},
    {'objects': [{'type': 'box', 'size': [1, 2, 3], 'modifiers': [{'type': 'subdivision', 'levels': 3}]}]},
    {'objects': [{'type': 'box', 'size': [1, 2, 3], 'material': 'Undefined'}]},
    {'objects': [{'type': 'box', 'size': [1, 2, 3], 'scale': [1, 0, 1]}]},
    {'objects': [{'type': 'curve', 'points': [[0, 0, 0], [0, 0, 0]], 'radius': .3}]},
    {'objects': [{'type': 'mesh', 'vertices': [[0, 0, 0], [1, 0, 0], [0, 1, 0]],
                  'faces': [[0, 1, True]]}]},
    {'objects': [{'type': 'mesh', 'vertices': [[0, 0, 0], [1, 0, 0], [2, 0, 0]],
                  'faces': [[0, 1, 2]]}]},
    {'objects': [{'type': 'box', 'size': [1, 2, 3], 'name': 'same'}] * 2},
])
def test_invalid_scene_produces_no_outputs(tmp_path, param_patch):
    params = {'objects': [{'type': 'box', 'size': [1, 2, 3]}], **param_patch}
    with pytest.raises(ValueError):
        run('blender_build', params, {}, tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(('name', 'contents'), [
    ('scene.blend', b'BLENDER'), ('scene.py', b'assert False'),
    ('scene.json', b'{"objects":[],"objects":[{"type":"box","size":[1,2,3]}]}'),
    ('scene.json', b'{"objects":[{"type":"box","size":[1,2,3]}]}' + b' ' * 1048576),
    ('scene.json', b'{"objects":[{"type":"box","size":[1,2,3]}],"extra":1}')
])
def test_only_one_strict_bounded_json_source_is_read(tmp_path, name, contents):
    src = tmp_path / name
    src.write_bytes(contents)
    out = tmp_path / 'out'
    out.mkdir()
    with pytest.raises(ValueError):
        run('blender_inspect', {}, {name: src}, out)
    assert list(out.iterdir()) == []


def png_pixels(path, resolution):
    assert path.read_bytes().startswith(b'\x89PNG\r\n\x1a\n')
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        assert tuple(image.size) == (resolution, resolution)
        assert image.channels == 4
        rgba = iter(image.pixels[:])
        return tuple(zip(rgba, rgba, rgba, rgba, strict=True))
    finally:
        bpy.data.images.remove(image)


def test_cpu_render_edits_actual_geometry_from_json(tmp_path):
    src = tmp_path / 'scene.json'
    out = [tmp_path / 'first', tmp_path / 'revision']
    for directory in out:
        directory.mkdir()
    coverage = []
    common = {'materials': {'Red': {'color': [.5, .02, .03]}},
              'camera': {'location': [0, -25, 0], 'ortho_scale': 16}}
    for index, width in enumerate((2, 8)):
        src.write_text(json.dumps({**common, 'objects': [
            {'type': 'box', 'size': [width, 2, 6], 'material': 'Red'},
        ]}))
        result = run('blender_render', {'resolution': 128, 'samples': 1}, {src.name: src}, out[index])
        assert result['files'] == ['render.png']
        assert result['dimensions_mm'] == pytest.approx([width, 2, 6])
        coverage.append(result['coverage']['render.png'])
    first, revised = (png_pixels(directory / 'render.png', 128) for directory in out)
    assert coverage == pytest.approx([sum(a > 0 for _, _, _, a in pixels) / len(pixels)
                                      for pixels in (first, revised)])
    assert any(r > g + .08 and r > b + .08 and a > .95 for r, g, b, a in revised)
    assert sum(a > .95 for _, _, _, a in revised) > 3 * sum(a > .95 for _, _, _, a in first) > 0


def test_off_target_camera_rejects_fully_transparent_png(tmp_path):
    scene = {'objects': [{'type': 'box', 'size': [2, 2, 2]}],
             'camera': {'location': [1000, -25, 0], 'target': [1000, 0, 0], 'ortho_scale': 10}}
    with pytest.raises(ValueError, match='render contains no visible geometry'):
        run('blender_render', {**scene, 'resolution': 64, 'samples': 1}, {}, tmp_path)
    assert not any(image.source == 'FILE' for image in bpy.data.images)


def test_multiview_renders_distinct_actual_views_and_styles(tmp_path):
    scene = {'objects': [{'type': 'box', 'size': [3, 9, 5], 'material': 'Blue'}],
             'materials': {'Blue': {'color': [.01, .02, .6]}}}
    result = run('blender_multiview', {**scene, 'resolution': 64, 'samples': 1,
                                      'views': ['front', 'right']}, {}, tmp_path)
    expected = [f'{view}-{mode}.png' for view in ('front', 'right') for mode in ('color', 'clay', 'wireframe')]
    assert result['files'] == expected
    assert not any(image.source == 'FILE' for image in bpy.data.images)
    pix = {name: png_pixels(tmp_path / name, 64) for name in expected}
    assert result['coverage'] == pytest.approx({name: sum(a > 0 for _, _, _, a in pixels) / len(pixels)
                                                for name, pixels in pix.items()})
    assert pix['front-color.png'] != pix['right-color.png']
    assert any(b > r + .1 and a > .95 for r, _, b, a in pix['front-color.png'])
    assert all(abs(r - b) < .02 for r, _, b, a in pix['front-clay.png'] if a > .95)
    assert pix['front-clay.png'] != pix['front-wireframe.png']
    opaque = [r for r, _, _, a in pix['front-wireframe.png'] if a > .95]
    assert max(opaque) - min(opaque) > .2


def test_wireframe_also_shows_edges_on_unpainted_box(tmp_path):
    run('blender_render', {'objects': [{'type': 'box', 'size': [10, 20, 3]}],
                           'resolution': 128, 'samples': 1, 'mode': 'wireframe'}, {}, tmp_path)
    opaque = [r for r, _, _, a in png_pixels(tmp_path / 'render.png', 128) if a > .95]
    assert min(opaque) < .25 and max(opaque) > .55


def test_turntable_renders_unique_frames_in_orbit_order(tmp_path):
    scene = {'objects': [{'type': 'box', 'size': [3, 9, 5]},
                         {'type': 'box', 'size': [1, 1, 4], 'location': [1, -3, 4]}]}
    result = run('blender_turntable', {**scene, 'resolution': 64, 'samples': 1, 'frames': 4}, {}, tmp_path)
    assert result['files'] == ['frame-001.png', 'frame-002.png', 'frame-003.png', 'frame-004.png']
    assert result['azimuth_degrees'] == [0, 90, 180, 270]
    assert list(result['coverage']) == result['files']
    assert all(0 < v < 1 for v in result['coverage'].values())
    silhouettes = {tuple(a > .5 for _, _, _, a in png_pixels(tmp_path / name, 64))
                   for name in result['files']}
    assert len(silhouettes) == 4


@pytest.mark.parametrize(('operation', 'options'), [
    ('blender_render', {'resolution': 1025}),
    ('blender_render', {'samples': True}),
    ('blender_render', {'device': 'GPU'}),
    ('blender_render', {'mode': []}),
    ('blender_multiview', {'views': ['front', 'front']}),
    ('blender_multiview', {'views': ['../../out']}),
    ('blender_turntable', {'frames': 17}),
    ('blender_turntable', {'frames': 16, 'resolution': 1024, 'samples': 32}),
])
def test_render_limits_fail_before_writing(tmp_path, operation, options):
    with pytest.raises(ValueError):
        run(operation, {'objects': [{'type': 'box', 'size': [10, 20, 3]}], **options}, {}, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_export_formats_reopen_with_evaluated_geometry_and_correct_units(tmp_path):
    params = {'formats': ['glb', 'obj', 'stl', 'blend'],
              'materials': {'Green': {'color': [.1, .5, .04]}},
              'objects': [{'type': 'box', 'name': 'Block', 'size': [10, 20, 3], 'material': 'Green',
                           'location': [3, 2, 1], 'modifiers': [{'type': 'subdivision', 'levels': 1}]},
                          {'type': 'curve', 'name': 'Rail', 'points': [[0, 0, 0], [21, 0, 0]], 'radius': 1}]}
    result = run('blender_export', params, {}, tmp_path)
    assert result['files'] == ['scene.glb', 'scene.obj', 'scene.stl', 'scene.blend']
    assert {path.name for path in tmp_path.iterdir()} == set(result['files'])
    assert result['objects'][0]['triangles'] == 48

    data = (tmp_path / 'scene.stl').read_bytes()
    count, = struct.unpack_from('<I', data, 80)
    assert count == result['triangles']
    assert len(data) == 84 + 50 * count
    vertices = [tri[i:i + 3] for tri in struct.iter_unpack('<12fH', data[84:]) for i in (3, 6, 9)]
    assert_bounds(vertices, result, 1)

    for kind in ('glb', 'obj'):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        path = str(tmp_path / f'scene.{kind}')
        if kind == 'glb':
            assert bpy.ops.import_scene.gltf(filepath=path) == {'FINISHED'}
            shader = bpy.data.materials['Green'].node_tree.nodes['Principled BSDF']
            assert shader.inputs['Base Color'].default_value[:] == pytest.approx([.1, .5, .04, 1])
        else:
            assert bpy.ops.wm.obj_import(filepath=path, forward_axis='Y', up_axis='Z') == {'FINISHED'}
        bpy.context.view_layer.update()
        imported = [obj for obj in bpy.context.scene.objects if obj.type == 'MESH']
        assert {obj.name for obj in imported} == {'Block', 'Rail'}
        for obj in imported:
            obj.data.calc_loop_triangles()
        assert sum(len(obj.data.loop_triangles) for obj in imported) == count
        assert_bounds([obj.matrix_world @ vertex.co for obj in imported for vertex in obj.data.vertices],
                      result, .001 if kind == 'glb' else 1)

    assert bpy.ops.wm.open_mainfile(filepath=str(tmp_path / 'scene.blend'), use_scripts=False) == {'FINISHED'}
    assert bpy.data.objects['Rail'].type == 'CURVE'
    assert bpy.data.objects['Block'].modifiers[0].type == 'SUBSURF'


def test_glb_position_accessor_and_applied_node_scale(tmp_path):
    box = {'type': 'box', 'size': [10, 20, 30], 'location': [15, 30, 45]}
    run('blender_export', {'objects': [box], 'formats': ['glb']}, {}, tmp_path)
    data = (tmp_path / 'scene.glb').read_bytes()
    assert struct.unpack_from('<4sII', data) == (b'glTF', 2, len(data))
    json_size, kind = struct.unpack_from('<I4s', data, 12)
    assert kind == b'JSON'
    bin_header = 20 + json_size
    doc = json.loads(data[20:bin_header])
    assert struct.unpack_from('<I4s', data, bin_header)[1] == b'BIN\0'
    node_index, = doc['scenes'][doc['scene']]['nodes']
    node = doc['nodes'][node_index]
    primitive, = doc['meshes'][node['mesh']]['primitives']
    accessor = doc['accessors'][primitive['attributes']['POSITION']]
    assert (accessor['type'], accessor['componentType']) == ('VEC3', 5126)
    view = doc['bufferViews'][accessor['bufferView']]
    offset = bin_header + 8 + view.get('byteOffset', 0) + accessor.get('byteOffset', 0)
    stride = view.get('byteStride', 12)
    raw = [struct.unpack_from('<3f', data, offset + i * stride) for i in range(accessor['count'])]
    # Blender (x, y, z) maps to glTF (x, z, -y); only the node changes mm to m.
    assert_bounds(raw, {'bounds_mm': [[10, 30, -40], [20, 60, -20]]}, 1)
    assert node['scale'] == pytest.approx([.001, .001, .001])
    assert 'matrix' not in node and 'rotation' not in node and 'translation' not in node
    transformed = [tuple(co * factor for co, factor in zip(point, node['scale'])) for point in raw]
    assert_bounds(transformed, {'bounds_mm': [[.01, .03, -.04], [.02, .06, -.02]]}, 1)


def assert_bounds(vertices, result, scale):
    for extreme, expected in zip((min, max), result['bounds_mm']):
        assert [extreme(vertex[i] for vertex in vertices) for i in range(3)] == pytest.approx(
            [value * scale for value in expected], abs=2e-5 * scale)


@pytest.mark.parametrize('formats', [['stl', 'stl'], [], ['script'], ['../scene.obj'], ['GLB']])
def test_export_rejects_unknown_duplicate_and_path_formats(tmp_path, formats):
    with pytest.raises(ValueError):
        run('blender_export', {'objects': [{'type': 'box', 'size': [1, 2, 3]}],
                              'formats': formats}, {}, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_geometry_budget_rejects_aggregate_curve_cost(tmp_path):
    rail = {'type': 'curve', 'spline': 'bezier', 'radius': 1, 'points': [[i, i % 2, 0] for i in range(96)]}
    with pytest.raises(ValueError, match='geometry budget'):
        run('blender_build', {'objects': [rail] * 6}, {}, tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('sign', [1, -1])
def test_transformed_world_geometry_rejects_bounds_overflow(tmp_path, sign):
    box = {'type': 'box', 'size': [2, 4, 6], 'scale': [2, 1, 1], 'location': [sign * 9999, 0, 0]}
    with pytest.raises(ValueError, match='evaluated coordinates exceed world bounds'):
        run('blender_build', {'objects': [box]}, {}, tmp_path)
    assert list(tmp_path.iterdir()) == []


def test_world_geometry_allows_vertices_at_inclusive_limit(tmp_path):
    box = {'type': 'box', 'size': [2, 4, 6], 'scale': [2, 1, 1], 'location': [9998, 0, 0]}
    report = run('blender_inspect', {'objects': [box]}, {}, tmp_path)
    assert report['bounds_mm'][1] == pytest.approx([10000, 2, 3])


@pytest.mark.parametrize(('second_face', 'conflicts'), [([0, 2, 3], 0), ([0, 3, 2], 1)],
                         ids=['consistent-open', 'mixed-winding'])
def test_inspect_reports_shared_edge_winding(tmp_path, second_face, conflicts):
    plate = {'type': 'mesh', 'vertices': [[0, 0, 0], [1, 0, 0], [1, 2, 0], [0, 2, 0]],
             'faces': [[0, 1, 2], second_face]}
    box = {'type': 'box', 'size': [1, 1, 1], 'location': [2, 0, 0]}
    report = run('blender_inspect', {'objects': [plate, box]}, {}, tmp_path)
    assert report['triangles'] == 14
    assert report['winding_conflict_edges'] == conflicts
    assert [row['winding_conflict_edges'] for row in report['objects']] == [conflicts, 0]


def test_existing_output_is_not_overwritten(tmp_path):
    path = tmp_path / 'scene.blend'
    path.write_bytes(b'original')
    with pytest.raises(ValueError, match='empty output directory'):
        run('blender_build', {'objects': [{'type': 'box', 'size': [1, 2, 3]}]}, {}, tmp_path)
    assert path.read_bytes() == b'original'


def test_inline_scene_and_json_input_cannot_be_combined(tmp_path):
    out = tmp_path / 'out'
    out.mkdir()
    scene = {'objects': [{'type': 'box', 'size': [10, 20, 3]}]}
    src = tmp_path / 'scene.json'
    src.write_text(json.dumps(scene))
    with pytest.raises(ValueError, match='either inline scene or one JSON'):
        run('blender_build', scene, {src.name: src}, out)
    assert list(out.iterdir()) == []
