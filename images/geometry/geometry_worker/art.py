"""Build a Blender scene in a disposable, single-job process."""

import json
import math
import re
from array import array
from pathlib import Path
from typing import TypedDict

import bpy
from mathutils import Vector

_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9 _.-]{0,47}', re.ASCII)
_SCENE_FIELDS = {'objects', 'materials', 'camera', 'lights'}
_MAX_SOURCE = 1024 * 1024
_MAX_GEOMETRY = 150_000
_LIMIT_MM = 10_000
_DEFAULT_RESOLUTION = 256
_DEFAULT_SAMPLES = 8
_ZERO = [0, 0, 0]
_MODES = ('color', 'clay', 'wireframe')
_VIEWS = {'front': (0, -1, 0), 'right': (1, 0, 0), 'top': (0, 0, 1),
          'iso': (1, -1.5, 1.1), 'back': (0, 1, 0), 'left': (-1, 0, 0)}
_RENDER_FIELDS = {'resolution', 'samples'}
_OPTIONS = {'blender_build': set(), 'blender_inspect': set(),
            'blender_render': _RENDER_FIELDS | {'mode'},
            'blender_multiview': _RENDER_FIELDS | {'views', 'modes'},
            'blender_turntable': _RENDER_FIELDS | {'frames', 'mode'},
            'blender_export': {'formats'}}
_FORMATS = ('blend', 'glb', 'obj', 'stl')


class _ObjectReport(TypedDict):
    name: str
    vertices: int
    faces: int
    triangles: int
    winding_conflict_edges: int
    bounds_mm: list[list[float]]


def _fields(value, allowed, label):
    if type(value) is not dict or value.keys() - allowed:
        raise ValueError(f'invalid {label} fields')
    return value


def _items(value, minimum, maximum, label):
    if type(value) is not list or not minimum <= len(value) <= maximum:
        raise ValueError(f'invalid {label} list length')
    return value


def _number(value, minimum, maximum, label):
    if type(value) not in (int, float) or not minimum <= value <= maximum:
        raise ValueError(f'invalid {label} number')
    return float(value)


def _vector(value, minimum, maximum, label):
    return tuple(_number(x, minimum, maximum, label) for x in _items(value, 3, 3, label))


def _integer(value, minimum, maximum, label):
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f'invalid {label} integer')
    return value


def _boolean(value, label):
    if type(value) is not bool:
        raise ValueError(f'invalid {label} boolean')
    return value


def _position(value, label):
    return _vector(value, -_LIMIT_MM, _LIMIT_MM, label)


def _name(value):
    if type(value) is not str or not _NAME.fullmatch(value):
        raise ValueError('invalid scene name')
    return value


def _choice(value, allowed, label):
    if type(value) is not str or value not in allowed:
        raise ValueError(f'invalid {label}')
    return value


def _choices(value, allowed, label):
    names = [_choice(choice, allowed, label) for choice in _items(value, 1, len(allowed), label)]
    if len(set(names)) != len(names):
        raise ValueError(f'duplicate {label}')
    return names


def _unique_fields(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError('duplicate JSON field')
    return value


def _source(params, inputs, options):
    _fields(params, _SCENE_FIELDS | options, 'parameters')
    scene = {key: value for key, value in params.items() if key in _SCENE_FIELDS}
    if not inputs:
        return scene
    if len(inputs) != 1 or scene:
        raise ValueError('supply either inline scene or one JSON source')
    name, path = next(iter(inputs.items()))
    if not name.endswith('.json'):
        raise ValueError('only JSON scene files are accepted')
    with path.open('rb') as source_file:
        data = source_file.read(_MAX_SOURCE + 1)
    if len(data) > _MAX_SOURCE:
        raise ValueError('JSON source too large')
    try:
        return json.loads(data.decode('utf-8'), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise ValueError('invalid JSON source') from None


def _validate_mesh(spec):
    verts = _items(spec.get('vertices'), 3, 16_000, 'vertices')
    for point in verts:
        _position(point, 'vertex')
    faces = _items(spec.get('faces'), 1, 24_000, 'faces')
    used, corners = set(), 0
    for face in faces:
        _items(face, 3, 16, 'face')
        indices = {_integer(index, 0, len(verts) - 1, 'vertex index') for index in face}
        if len(indices) != len(face):
            raise ValueError('repeated vertex in face')
        corners += len(face)
        used.update(indices)
    if len(used) != len(verts):
        raise ValueError('unused mesh vertices')
    return corners


def _validate_curve(spec):
    spline = _choice(spec.get('spline', 'poly'), {'poly', 'bezier'}, 'spline')
    cyclic = _boolean(spec.get('cyclic', False), 'cyclic')
    raw_points = _items(spec.get('points'), 3 if cyclic else 2, 96, 'curve points')
    points = [_position(point, 'control point') for point in raw_points]
    if any(math.dist(a, b) < .001 for a, b in zip(points, points[1:] + ([points[0]] if cyclic else []))):
        raise ValueError('coincident consecutive control points')
    _number(spec.get('radius'), .01, 500, 'curve radius')
    # Every control span can tessellate to 12 strips with 12 sides each.
    return (len(points) * (12 if spline == 'bezier' else 1) + 2) * 24


def _modifier_cost(spec, cost):
    mods = _items(spec.get('modifiers', []), 0, 2, 'modifiers')
    seen = set()
    for mod in mods:
        _fields(mod, {'type', 'levels', 'thickness'}, 'modifier')
        kind = _choice(mod.get('type'), {'subdivision', 'solidify'}, 'modifier type')
        if kind in seen:
            raise ValueError('duplicate modifier type')
        seen.add(kind)
        if kind == 'subdivision':
            _fields(mod, {'type', 'levels'}, 'subdivision modifier')
            cost *= 4 ** _integer(mod.get('levels', 1), 1, 2, 'subdivision levels')
        else:
            _fields(mod, {'type', 'thickness'}, 'solidify modifier')
            _number(mod.get('thickness'), .01, 100, 'solidify thickness')
            cost *= 6  # both skins and up to one rim per input face edge
    return cost


def _validate_object(spec, materials):
    common = {'type', 'name', 'location', 'rotation_deg', 'scale', 'material'}
    _fields(spec, common | {'size', 'vertices', 'faces', 'modifiers', 'points', 'radius', 'spline', 'cyclic'},
            'object')
    kind = _choice(spec.get('type'), {'box', 'mesh', 'curve'}, 'object type')
    extra = {'box': {'size', 'modifiers'}, 'mesh': {'vertices', 'faces', 'modifiers'},
             'curve': {'points', 'radius', 'spline', 'cyclic'}}
    _fields(spec, common | extra[kind], 'object')
    _position(spec.get('location', _ZERO), 'location')
    _vector(spec.get('rotation_deg', _ZERO), -360, 360, 'rotation_deg')
    _vector(spec.get('scale', [1, 1, 1]), .01, 10, 'scale')
    if 'material' in spec:
        _choice(spec['material'], materials, 'material reference')
    if kind == 'curve':
        return _validate_curve(spec)
    if kind == 'box':
        _vector(spec.get('size'), .01, _LIMIT_MM, 'box size')
        return _modifier_cost(spec, 24)
    return _modifier_cost(spec, _validate_mesh(spec))


def _validate_aim(spec, label):
    location = _position(spec.get('location'), f'{label} location')
    target = _position(spec.get('target', _ZERO), f'{label} target')
    if math.dist(location, target) < .01:
        raise ValueError(f'{label} aims at its location')


def _validate_scene(source):
    _fields(source, _SCENE_FIELDS, 'scene')
    materials = source.get('materials', {})
    if type(materials) is not dict or len(materials) > 24:
        raise ValueError('invalid materials')
    for name, material in materials.items():
        _name(name)
        _fields(material, {'color', 'roughness', 'metallic'}, 'material')
        _vector(material.get('color'), 0, 1, 'material color')
        _number(material.get('roughness', .5), 0, 1, 'roughness')
        _number(material.get('metallic', 0), 0, 1, 'metallic')
    if 'camera' in source:
        camera = _fields(source['camera'], {'location', 'target', 'ortho_scale'}, 'camera')
        _validate_aim(camera, 'camera')
        _number(camera.get('ortho_scale'), .01, 2 * _LIMIT_MM, 'ortho_scale')
    if 'lights' in source:
        for light in _items(source['lights'], 0, 8, 'lights'):
            _fields(light, {'location', 'target', 'power', 'size', 'color'}, 'area light')
            _validate_aim(light, 'light')
            _number(light.get('power', 3000), 0, 10_000_000, 'light power')
            _number(light.get('size', 5), .01, _LIMIT_MM, 'light size')
            _vector(light.get('color', [1, 1, 1]), 0, 1, 'light color')
    names, cost = set(), 0
    for index, spec in enumerate(_items(source.get('objects'), 1, 24, 'objects'), 1):
        cost += _validate_object(spec, materials)
        if cost > _MAX_GEOMETRY:
            raise ValueError('scene exceeds geometry budget')
        name = _name(spec.get('name', f'Object {index:02d}'))
        if name in names:
            raise ValueError('duplicate object name')
        names.add(name)


def _fresh_scene():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.context.preferences.filepaths.save_version = 0
    bpy.context.preferences.filepaths.use_scripts_auto_execute = False
    scene = bpy.context.scene
    scene.unit_settings.system = 'METRIC'
    scene.unit_settings.length_unit = 'MILLIMETERS'
    scene.unit_settings.scale_length = .001
    scene.render.engine = 'CYCLES'
    scene.cycles.device = 'CPU'
    scene.render.resolution_x = scene.render.resolution_y = _DEFAULT_RESOLUTION
    scene.render.resolution_percentage = 100
    scene.render.threads_mode = 'FIXED'
    scene.render.threads = 2
    scene.render.film_transparent = True
    scene.render.image_settings.file_format = 'PNG'
    scene.render.image_settings.color_mode = 'RGBA'
    scene.cycles.samples = _DEFAULT_SAMPLES
    scene.cycles.use_adaptive_sampling = False
    scene.cycles.use_denoising = False
    scene.cycles.max_bounces = 4
    scene.cycles.diffuse_bounces = 2
    scene.cycles.glossy_bounces = 2
    return scene


def _box(size):
    x, y, z = (v / 2 for v in size)
    vertices = [(-x, -y, -z), (x, -y, -z), (x, y, -z), (-x, y, -z),
                (-x, -y, z), (x, -y, z), (x, y, z), (-x, y, z)]
    faces = [(3, 2, 1, 0), (4, 5, 6, 7), (0, 1, 5, 4),
             (1, 2, 6, 5), (2, 3, 7, 6), (3, 0, 4, 7)]
    return vertices, faces


def _material(name, spec):
    material = bpy.data.materials.new(name)
    material.use_nodes = True
    shader = material.node_tree.nodes.get('Principled BSDF')
    material.diffuse_color = shader.inputs['Base Color'].default_value = (*spec['color'], 1)
    material.roughness = shader.inputs['Roughness'].default_value = spec.get('roughness', .5)
    material.metallic = shader.inputs['Metallic'].default_value = spec.get('metallic', 0)
    return material


def _mesh(name, spec):
    if spec['type'] == 'box':
        vertices, faces = _box(spec['size'])
    else:
        vertices, faces = spec['vertices'], spec['faces']
    mesh = bpy.data.meshes.new(name)
    mesh.from_pydata(vertices, [], faces)
    if mesh.validate(verbose=False):
        raise ValueError('invalid mesh topology')
    mesh.update()
    mesh.calc_loop_triangles()
    if any(face.area <= 1e-12 for face in mesh.loop_triangles):
        raise ValueError('degenerate mesh triangle')
    return mesh


def _curve(name, spec):
    curve = bpy.data.curves.new(name, 'CURVE')
    curve.dimensions = '3D'
    curve.resolution_u = curve.render_resolution_u = 12
    curve.bevel_depth = spec['radius']
    curve.bevel_resolution = 2
    curve.use_fill_caps = True
    kind = spec.get('spline', 'poly').upper()
    spline = curve.splines.new(kind)
    spline.use_cyclic_u = spec.get('cyclic', False)
    points = spline.bezier_points if kind == 'BEZIER' else spline.points
    points.add(len(spec['points']) - 1)
    for point, co in zip(points, spec['points']):
        if kind == 'BEZIER':
            point.co = co
            point.handle_left_type = point.handle_right_type = 'AUTO'
        else:
            point.co = (*co, 1)
    return curve


def _make_objects(scene, source):
    materials = {name: _material(name, spec) for name, spec in source.get('materials', {}).items()}
    objects = []
    for index, spec in enumerate(source['objects'], 1):
        name = spec.get('name', f'Object {index:02d}')
        data = _curve(name, spec) if spec['type'] == 'curve' else _mesh(name, spec)
        obj = bpy.data.objects.new(name, data)
        scene.collection.objects.link(obj)
        obj.location = spec.get('location', _ZERO)
        obj.rotation_euler = tuple(math.radians(v) for v in spec.get('rotation_deg', _ZERO))
        obj.scale = spec.get('scale', [1, 1, 1])
        if 'material' in spec:
            data.materials.append(materials[spec['material']])
        for mod in spec.get('modifiers', []):
            if mod['type'] == 'solidify':
                solid = obj.modifiers.new('Solidify', 'SOLIDIFY')
                solid.thickness = mod['thickness']
                solid.offset = 0
            else:
                subdiv = obj.modifiers.new('Subdivision', 'SUBSURF')
                subdiv.levels = subdiv.render_levels = mod.get('levels', 1)
        objects.append(obj)
    return objects


def _winding_conflicts(mesh):
    # One byte per evaluated edge: each direction gets a bit, plus a repeated-use bit.
    directions = bytearray(len(mesh.edges))
    loops = mesh.loops
    for polygon in mesh.polygons:
        vertices = polygon.vertices[:]
        for i, start in enumerate(vertices):
            end = vertices[(i + 1) % len(vertices)]
            index = loops[polygon.loop_start + i].edge_index
            direction = 1 if start < end else 2
            previous = directions[index]
            directions[index] = previous | direction | (4 if previous & direction else 0)
    return sum(state >= 4 for state in directions)


def _geometry(objects):
    bpy.context.view_layer.update()
    depsgraph = bpy.context.evaluated_depsgraph_get()
    rows: list[_ObjectReport] = []
    cost = 0
    for obj in objects:
        evaluated = obj.evaluated_get(depsgraph)
        mesh = evaluated.to_mesh()
        try:
            mesh.calc_loop_triangles()
            cost += max(len(mesh.vertices), len(mesh.loop_triangles))
            if cost > _MAX_GEOMETRY:
                raise ValueError('evaluated geometry exceeds scene budget')
            lo, hi = [math.inf] * 3, [-math.inf] * 3
            matrix = evaluated.matrix_world
            for vert in mesh.vertices:
                for axis, value in enumerate(matrix @ vert.co):
                    if not math.isfinite(value):
                        raise ValueError('nonfinite evaluated coordinates')
                    if abs(value) > _LIMIT_MM:
                        raise ValueError('evaluated coordinates exceed world bounds')
                    lo[axis] = min(lo[axis], value)
                    hi[axis] = max(hi[axis], value)
            if not mesh.loop_triangles:
                raise ValueError('no evaluated triangles')
            rows.append({'name': obj.name, 'vertices': len(mesh.vertices), 'faces': len(mesh.polygons),
                         'triangles': len(mesh.loop_triangles), 'bounds_mm': [lo, hi],
                         'winding_conflict_edges': _winding_conflicts(mesh)})
        finally:
            evaluated.to_mesh_clear()
    lo = [min(row['bounds_mm'][0][axis] for row in rows) for axis in range(3)]
    hi = [max(row['bounds_mm'][1][axis] for row in rows) for axis in range(3)]
    return {'units': 'mm', 'bounds_mm': [lo, hi], 'dimensions_mm': [b - a for a, b in zip(lo, hi)],
            'vertices': sum(row['vertices'] for row in rows), 'faces': sum(row['faces'] for row in rows),
            'triangles': sum(row['triangles'] for row in rows),
            'winding_conflict_edges': sum(row['winding_conflict_edges'] for row in rows),
            'objects': rows}


def _aim(obj, location, target):
    obj.location = location
    obj.rotation_euler = (Vector(target) - Vector(location)).to_track_quat('-Z', 'Y').to_euler()


def _framing(report):
    lo, hi = map(Vector, report['bounds_mm'])
    return (lo + hi) / 2, max((hi - lo).length / 2, .01)


def _stage(scene, source, report):
    center, radius = _framing(report)
    data = bpy.data.cameras.new('Scene Camera')
    data.type = 'ORTHO'
    data.clip_start = .001
    data.clip_end = 1_000_000
    camera = bpy.data.objects.new('Scene Camera', data)
    scene.collection.objects.link(camera)
    scene.camera = camera
    if 'camera' in source:
        spec = source['camera']
        camera.data.ortho_scale = spec['ortho_scale']
        _aim(camera, spec['location'], spec.get('target', _ZERO))
    else:
        _frame(camera, center, radius, (1, -1.5, 1.1))
    lighting = source.get('lights')
    if lighting is None:
        lighting = [
            {'location': center + Vector(offset) * radius, 'target': center,
             'power': gain * radius**2, 'size': size * radius}
            for offset, gain, size in [((2, -3, 4), 160, 4), ((-3, -1, 2), 85, 4), ((0, 3, 3), 130, 3)]
        ]
    for index, spec in enumerate(lighting, 1):
        data = bpy.data.lights.new(f'Area {index}', 'AREA')
        data.energy = spec.get('power', 3000)
        data.size = spec.get('size', 5)
        data.color = spec.get('color', [1, 1, 1])
        light = bpy.data.objects.new(data.name, data)
        scene.collection.objects.link(light)
        _aim(light, spec['location'], spec.get('target', _ZERO))
    scene.world = bpy.data.worlds.new('Studio World')
    scene.world.use_nodes = True
    background = scene.world.node_tree.nodes.get('Background')
    background.inputs['Color'].default_value = (.17, .17, .17, 1)
    background.inputs['Strength'].default_value = .35


def _frame(camera, center, radius, direction):
    camera.data.ortho_scale = 2.3 * radius
    _aim(camera, center + Vector(direction).normalized() * (3 * radius), center)


def _render_plan(operation, params):
    resolution = _integer(params.get('resolution', _DEFAULT_RESOLUTION), 64, 1024, 'resolution')
    samples = _integer(params.get('samples', _DEFAULT_SAMPLES), 1, 32, 'samples')
    azimuth = []
    if operation == 'blender_multiview':
        views = _choices(params.get('views', ['front', 'right', 'top', 'iso']), _VIEWS, 'views')
        modes = _choices(params.get('modes', list(_MODES)), _MODES, 'modes')
        shots = [(f'{view}-{mode}.png', mode, _VIEWS[view]) for view in views for mode in modes]
    else:
        mode = _choice(params.get('mode', 'color'), _MODES, 'mode')
        if operation == 'blender_turntable':
            frames = _integer(params.get('frames', 8), 2, 16, 'frames')
            azimuth = [360 * frame / frames for frame in range(frames)]
            shots = [(f'frame-{index:03d}.png', mode,
                      (math.sin(math.radians(angle)), -math.cos(math.radians(angle)), .6))
                     for index, angle in enumerate(azimuth, 1)]
        else:
            shots = [('render.png', mode, None)]
    if len(shots) * (resolution**2) * samples > 8_388_608:
        raise ValueError('render exceeds pixel-sample budget')
    return resolution, samples, shots, azimuth


def _wire_material():
    material = bpy.data.materials.new('Wireframe Preview')
    material.use_nodes = True
    tree = material.node_tree
    tree.nodes.clear()
    output = tree.nodes.new('ShaderNodeOutputMaterial')
    emission = tree.nodes.new('ShaderNodeEmission')
    edge = tree.nodes.new('ShaderNodeWireframe')
    edge.use_pixel_size = True
    edge.inputs['Size'].default_value = 1.8
    mix = tree.nodes.new('ShaderNodeMixRGB')
    mix.inputs[1].default_value = (.55, .55, .55, 1)
    mix.inputs[2].default_value = (.012, .012, .012, 1)
    tree.links.new(edge.outputs['Fac'], mix.inputs[0])
    tree.links.new(mix.outputs[0], emission.inputs['Color'])
    tree.links.new(emission.outputs[0], output.inputs['Surface'])
    return material


def _png_coverage(path, resolution):
    """Read one generated PNG; the checked resolution bounds the float buffer to 16 MiB."""
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        count = resolution * resolution
        if tuple(image.size) != (resolution, resolution) or image.channels != 4 or len(image.pixels) != 4 * count:
            raise RuntimeError('unexpected Blender PNG dimensions or channels')
        pixels = array('f', [0]) * (4 * count)
        image.pixels.foreach_get(pixels)
        visible = sum(alpha > 0 for alpha in memoryview(pixels)[3::4])
        if not visible:
            raise ValueError('render contains no visible geometry')
        return visible / count
    finally:
        bpy.data.images.remove(image)


def _render(scene, report, plan, out_dir):
    resolution, samples, shots, azimuth = plan
    render = scene.render
    render.resolution_x = render.resolution_y = resolution
    scene.cycles.samples = samples
    center, radius = _framing(report)
    layer = bpy.context.view_layer
    materials = {'color': None}
    coverage = {}
    for name, mode, direction in shots:
        if direction is not None:
            _frame(scene.camera, center, radius, direction)
        if mode not in materials:
            materials[mode] = (_wire_material() if mode == 'wireframe'
                               else _material('Clay Preview', {'color': [.55] * 3, 'roughness': .8}))
        layer.material_override = materials[mode]
        path = out_dir / name
        render.filepath = str(path)
        if bpy.ops.render.render(write_still=True) != {'FINISHED'}:
            raise RuntimeError('Blender render failed')
        _check_output(path)
        coverage[name] = _png_coverage(path, resolution)
    return {**report, 'files': list(coverage), 'resolution': resolution, 'samples': samples, 'coverage': coverage,
            **({'azimuth_degrees': azimuth} if azimuth else {})}


def _check_output(path):
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError('missing Blender output')


def _save_blend(path):
    if bpy.ops.wm.save_as_mainfile(filepath=str(path), check_existing=False, copy=True) != {'FINISHED'}:
        raise RuntimeError('Blender save failed')
    _check_output(path)


def _bake_geometry(scene, objects):
    """Freeze Blender's evaluated triangles, in world-space mm, for interchange."""
    bpy.context.view_layer.update()
    depsgraph = bpy.context.evaluated_depsgraph_get()
    baked = []
    for obj in objects:
        evaluated = obj.evaluated_get(depsgraph)
        source = evaluated.to_mesh()
        try:
            source.calc_loop_triangles()
            verts = [evaluated.matrix_world @ vert.co for vert in source.vertices]
            faces = [triangle.vertices[:] for triangle in source.loop_triangles]
            mesh = bpy.data.meshes.new(obj.name)
            mesh.from_pydata(verts, [], faces)
            # Evaluated materials belong to the dependency graph and may be freed on update.
            for mat in obj.data.materials:
                mesh.materials.append(mat)
            for face, triangle in zip(mesh.polygons, source.loop_triangles):
                polygon = source.polygons[triangle.polygon_index]
                face.material_index = polygon.material_index
                face.use_smooth = polygon.use_smooth
            mesh.update()
            baked.append((obj.name, mesh))
        finally:
            evaluated.to_mesh_clear()
    for obj in objects:
        bpy.data.objects.remove(obj, do_unlink=True)
    selected = []
    for name, mesh in baked:
        obj = bpy.data.objects.new(name, mesh)
        scene.collection.objects.link(obj)
        obj.select_set(True)
        selected.append(obj)
    return selected


def _save_interchange(kind, path, objects):
    common = {'filepath': str(path), 'check_existing': False}
    axes = {'forward_axis': 'Y', 'up_axis': 'Z'}
    if kind == 'stl':
        status = bpy.ops.wm.stl_export(**common, **axes, export_selected_objects=True,
                                      use_scene_unit=False, ascii_format=False, apply_modifiers=False)
    elif kind == 'obj':
        status = bpy.ops.wm.obj_export(**common, **axes, export_selected_objects=True,
                                      export_materials=False, apply_modifiers=False)
    else:
        for obj in objects:
            obj.scale = (.001, .001, .001)  # native glTF units are metres
        try:
            bpy.context.view_layer.update()
            status = bpy.ops.export_scene.gltf(**common, export_format='GLB', use_selection=True,
                                               export_cameras=False, export_lights=False,
                                               export_animations=False, export_yup=True)
        finally:
            for obj in objects:
                obj.scale = (1, 1, 1)
            bpy.context.view_layer.update()
    if status != {'FINISHED'}:
        raise RuntimeError('Blender export failed')
    _check_output(path)


def _export(scene, objects, formats, out_dir, report):
    # Always write the native file before freezing the scene for the other formats.
    if 'blend' in formats:
        _save_blend(out_dir / 'scene.blend')
    interchange = [kind for kind in formats if kind != 'blend']
    if interchange:
        baked = _bake_geometry(scene, objects)
        for kind in interchange:
            _save_interchange(kind, out_dir / f'scene.{kind}', baked)
    return {**report, 'files': [f'scene.{kind}' for kind in formats]}


def run(operation: str, params: dict, inputs: dict[str, Path], out_dir: Path) -> dict:
    """Run an art operation. The supervisor owns path isolation and process lifetime."""
    _choice(operation, _OPTIONS, 'Blender operation')
    if not out_dir.is_dir() or any(out_dir.iterdir()):
        raise ValueError('Blender needs an empty output directory')
    source = _source(params, inputs, _OPTIONS[operation])
    _validate_scene(source)
    formats = _choices(params.get('formats', ['blend']), _FORMATS, 'formats') if operation == 'blender_export' else []
    plan = _render_plan(operation, params) if operation in {
        'blender_render', 'blender_multiview', 'blender_turntable'} else None
    scene = _fresh_scene()
    objects = _make_objects(scene, source)
    report = _geometry(objects)
    if operation == 'blender_inspect':
        return {**report, 'files': []}
    _stage(scene, source, report)
    if plan is not None:
        return _render(scene, report, plan, out_dir)
    if formats:
        return _export(scene, objects, formats, out_dir, report)
    editable_json = (json.dumps(source, allow_nan=False, separators=(',', ':')) + '\n').encode('utf-8')
    if len(editable_json) > _MAX_SOURCE:
        raise ValueError('editable JSON source too large')
    _save_blend(out_dir / 'scene.blend')
    (out_dir / 'scene.json').write_bytes(editable_json)
    return {**report, 'files': ['scene.blend', 'scene.json']}
