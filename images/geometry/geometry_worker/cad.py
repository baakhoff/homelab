"""Bounded declarative solid modeling with CadQuery and OCCT (millimeters)."""

import json
import math
import re
import struct
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

import cadquery as cq
from OCP.Bnd import Bnd_Box
from OCP.BRepBndLib import BRepBndLib
from OCP.BRepMesh import BRepMesh_IncrementalMesh
from OCP.IFSelect import IFSelect_RetDone
from OCP.Message import Message
from OCP.STEPControl import STEPControl_Reader

OPERATIONS = frozenset(('cad_evaluate', 'cad_import', 'cad_inspect', 'cad_parameters', 'cad_section', 'cad_export'))
FORMATS = ('step', 'stl', '3mf')
AXES = {'x': (1, 0, 0), 'y': (0, 1, 0), 'z': (0, 0, 1)}
NAME = re.compile(r'[A-Za-z][A-Za-z0-9_]{0,31}')
FILE_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,119}')
FEATURES = {
    'box': ({'size'}, {'origin'}),
    'cylinder': ({'radius', 'height'}, {'origin'}),
    'extrude': ({'points', 'height'}, {'origin'}),
    'union': ({'tool'}, {'target'}),
    'cut': ({'tool'}, {'target'}),
    'intersect': ({'tool'}, {'target'}),
    'hole': ({'center', 'radius'}, {'depth', 'target'}),
    'fillet': ({'radius'}, {'axis', 'target'}),
    'translate': ({'offset'}, {'target'}),
    'rotate': ({'axis', 'angle'}, {'origin', 'target'}),
}
PRIMITIVES = frozenset(('box', 'cylinder', 'extrude'))
MAX_STEPS = 64
MAX_PROFILE_POINTS = 64
MAX_SOLIDS = 32
MAX_FACES = 2048
MAX_EDGES = 8192
MAX_FEATURE_EDGES = 24000
MAX_STEP_BYTES = 16 * 1024 * 1024
MAX_STEP_RECORDS = 100000
MAX_TRIANGLES = 200000
MAX_COORD = 10000
MIN_LENGTH = 0.01
EPS = 1e-7

_STEP_TEXT_START = re.compile(rb"'|/\*")
_STEP_SECTION_END = re.compile(rb'\bENDSEC\s*;')
_STEP_INVALID_BYTE = re.compile(rb'[^A-Z0-9 \t\r\n.,;()+\-=$#*_\x22]')
_STEP_EXTERNAL = re.compile(rb'\b(?:REFERENCE|ANCHOR|SIGNATURE|EXTERNAL[A-Z0-9_]*|'
                            rb'APPLIED_EXTERNAL[A-Z0-9_]*|DOCUMENT_FILE)\b')


def _fields(obj, required, optional):
    if not isinstance(obj, dict) or not required <= obj.keys() or obj.keys() - required - optional:
        raise ValueError('invalid CAD fields')


def _number(value, parameters=None, minimum=-MAX_COORD, maximum=MAX_COORD):
    if isinstance(value, dict) and parameters is not None:
        _fields(value, {'param'}, set())
        key = value['param']
        if not isinstance(key, str) or key not in parameters:
            raise ValueError('unknown CAD parameter')
        value = parameters[key]
    # Check the range before float conversion, including for very large JSON integers.
    if type(value) not in (int, float) or not minimum <= value <= maximum:
        raise ValueError('invalid CAD number or range')
    return float(value)


def _vector(value, count, parameters, minimum=-MAX_COORD):
    if not isinstance(value, list) or len(value) != count:
        raise ValueError('invalid CAD vector')
    return tuple(_number(item, parameters, minimum=minimum) for item in value)


def _axis(axis):
    if not isinstance(axis, str) or axis not in AXES:
        raise ValueError('axis must be x, y or z')
    return AXES[axis]


def _finite(*values):
    if not all(math.isfinite(value) for value in values):
        raise ValueError('nonfinite CAD geometry')


def _bounds(shape):
    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(shape.wrapped, box, False, False)
    if box.IsVoid() or box.IsOpen():
        raise ValueError('unbounded CAD geometry')
    low_x, low_y, low_z, hi_x, hi_y, hi_z = box.Get()
    low, high = [low_x, low_y, low_z], [hi_x, hi_y, hi_z]
    _finite(*low, *high)
    if any(abs(v) > MAX_COORD + EPS for v in low + high):
        raise ValueError('CAD geometry exceeds coordinate limit')
    return {'min': low, 'max': high, 'size': [b - a for a, b in zip(low, high)]}


def _inspect(shape):
    solids, faces, edges = shape.Solids(), shape.Faces(), shape.Edges()
    if not 1 <= len(solids) <= MAX_SOLIDS or len(faces) > MAX_FACES or len(edges) > MAX_EDGES:
        raise ValueError('CAD solid or topology limit')
    # Reject mixed solid/surface input instead of silently dropping loose geometry in exports.
    for elements, accessor in ((faces, 'Faces'), (edges, 'Edges'), (shape.Vertices(), 'Vertices')):
        if set(elements) != {piece for solid in solids for piece in getattr(solid, accessor)()}:
            raise ValueError('CAD input must contain only solids')
    if not shape.isValid():
        raise ValueError('invalid CAD solid')
    volumes = [s.Volume() for s in solids]
    area = shape.Area()
    _finite(area, *volumes)
    if min(volumes) <= EPS or area <= EPS:
        raise ValueError('degenerate CAD solid')
    return {
        'units': 'mm', 'bounds_mm': _bounds(shape), 'volume_mm3': sum(volumes),
        'surface_area_mm2': area, 'solids': len(solids), 'faces': len(faces), 'edges': len(edges),
    }


def _step_contents(raw):
    # Linear scan; masking strings avoids confusing metadata with directives.
    clean = bytearray()
    pos = 0
    while start := _STEP_TEXT_START.search(raw, pos):
        clean.extend(raw[pos:start.start()])
        is_string = start[0] == b"'"
        end_token = b"'" if is_string else b'*/'
        end = raw.find(end_token, start.end())
        while is_string and end >= 0 and raw[end + 1:end + 2] == b"'":
            end = raw.find(end_token, end + 2)
        if end < 0:
            raise ValueError('unterminated STEP string or comment')
        clean.extend(b' ')
        pos = end + len(end_token)
    clean.extend(raw[pos:])
    body = clean.upper()
    sections = _STEP_SECTION_END.split(body, maxsplit=2)
    if (_STEP_INVALID_BYTE.search(body) or _STEP_EXTERNAL.search(body) or len(sections) != 3
            or not re.match(rb'\s*ISO-10303-21\s*;\s*HEADER\s*;', sections[0])
            or not re.match(rb'\s*DATA\s*;', sections[1])
            or not re.fullmatch(rb'\s*END-ISO-10303-21\s*;\s*', sections[2])):
        raise ValueError('expected self-contained STEP Part 21 with one DATA section')


@contextmanager
def _quiet_step_kernel():
    # The worker runs one job per subprocess. Do not send native input diagnostics to its logs.
    printers = Message.DefaultMessenger_s().ChangePrinters()
    saved = [printers.Value(i) for i in range(1, printers.Length() + 1)]
    printers.Clear()
    try:
        yield
    finally:
        for printer in saved:
            printers.Append(printer)


def _step(path):
    if not path.is_file() or path.is_symlink():
        raise ValueError('invalid STEP input')
    with path.open('rb') as stream:
        raw = stream.read(MAX_STEP_BYTES + 1)
    if len(raw) > MAX_STEP_BYTES or raw.count(b';') > MAX_STEP_RECORDS:
        raise ValueError('STEP input exceeds size or record limit')
    _step_contents(raw)
    with _quiet_step_kernel():
        reader = STEPControl_Reader()
        # Feed the same bytes that passed validation, without an external file base path.
        if reader.ReadStream('model.step', BytesIO(raw)) != IFSelect_RetDone:
            raise ValueError('unreadable STEP input')
        reader.SetSystemLengthUnit(1.0)
        roots = reader.NbRootsForTransfer()
        if not 1 <= roots <= MAX_SOLIDS or reader.TransferRoots() != roots:
            raise ValueError('invalid STEP roots')
        return cq.Shape.cast(reader.OneShape())


def _profiles_intersect(a, b, c, d):
    for i in (0, 1):
        if min(a[i], b[i]) > max(c[i], d[i]) or min(c[i], d[i]) > max(a[i], b[i]):
            return False

    def side(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

    return side(a, b, c) * side(a, b, d) <= 0 and side(c, d, a) * side(c, d, b) <= 0


def _extrude(step, parameters, origin, height):
    points = step['points']
    if not isinstance(points, list) or not 3 <= len(points) <= MAX_PROFILE_POINTS:
        raise ValueError('invalid CAD profile size')
    ring = [_vector(point, 2, parameters) for point in points]
    edges = list(zip(ring, ring[1:] + ring[:1]))
    for i, (a, b) in enumerate(edges):
        if math.dist(a, b) < MIN_LENGTH:
            raise ValueError('degenerate CAD profile edge')
        for j in range(i + 2, len(edges)):
            if (i != 0 or j != len(edges) - 1) and _profiles_intersect(a, b, *edges[j]):
                raise ValueError('CAD profile crosses or touches itself')
    x, y, z = origin
    wire = cq.Wire.makePolygon([cq.Vector(x + u, y + v, z) for u, v in ring], close=True)
    return cq.Solid.extrudeLinear(wire, [], (0, 0, height))


def _mechanical_feature(op, step, parameters, previous, named):
    def length(key):
        return _number(step[key], parameters, minimum=MIN_LENGTH)

    if op in PRIMITIVES:
        origin = _vector(step.get('origin', [0, 0, 0]), 3, parameters)
        if op == 'box':
            return cq.Solid.makeBox(*_vector(step['size'], 3, parameters, MIN_LENGTH), origin)
        if op == 'cylinder':
            return cq.Solid.makeCylinder(length('radius'), length('height'), origin)
        return _extrude(step, parameters, origin, length('height'))

    target = _named(step['target'], named) if 'target' in step else previous
    if target is None:
        raise ValueError('CAD feature needs a target solid')
    if op in ('union', 'cut', 'intersect'):
        tool = _named(step['tool'], named)
        if op == 'union':
            return target.fuse(tool).clean()
        if op == 'cut':
            return target.cut(tool).clean()
        return target.intersect(tool).clean()
    if op == 'hole':
        x, y = _vector(step['center'], 2, parameters)
        bb = _bounds(target)
        top, bottom = bb['max'][2], bb['min'][2]
        start = top + 0.001
        end = top - length('depth') if 'depth' in step else bottom - 0.001
        tool = cq.Solid.makeCylinder(length('radius'), start - end, (x, y, start), (0, 0, -1))
        result = target.cut(tool).clean()
        if target.Volume() - result.Volume() <= EPS:
            raise ValueError('CAD hole did not remove material')
        return result
    if op == 'fillet':
        solids = target.Solids()
        if len(solids) != 1:
            raise ValueError('CAD fillet needs exactly one solid')
        edges = solids[0].Edges()
        if 'axis' in step:
            normal = cq.Vector(*_axis(step['axis']))
            edges = [edge for edge in edges if edge.geomType() == 'LINE'
                     and abs(edge.tangentAt().dot(normal)) > 1 - EPS]
        if not 1 <= len(edges) <= 64:
            raise ValueError('CAD fillet edge selection is empty or too large')
        return solids[0].fillet(length('radius'), edges)
    if op == 'translate':
        return target.translate(_vector(step['offset'], 3, parameters))
    origin = cq.Vector(*_vector(step.get('origin', [0, 0, 0]), 3, parameters))
    axis = cq.Vector(*_vector(step['axis'], 3, parameters))
    if axis.Length < EPS:
        raise ValueError('CAD rotation axis must be nonzero')
    return target.rotate(origin, origin + axis, _number(step['angle'], parameters, -360, 360))


def _named(name, named):
    if not isinstance(name, str) or name not in named:
        raise ValueError('unknown or forward CAD feature reference')
    return named[name]


def _evaluate(recipe, parameters, path):
    previous = _step(path) if path is not None else None
    report = _inspect(previous) if previous is not None else None
    named = {'input': previous} if previous is not None else {}
    edge_budget = report['edges'] if report is not None else 0
    for step in recipe:
        if not isinstance(step, dict) or not isinstance(step.get('op'), str) or step['op'] not in FEATURES:
            raise ValueError('unknown CAD feature')
        op = step['op']
        required, optional = FEATURES[op]
        _fields(step, required | {'op'}, optional | {'id'})
        if 'id' in step:
            name = step['id']
            if not isinstance(name, str) or not NAME.fullmatch(name) or name == 'input' or name in named:
                raise ValueError('invalid or duplicate CAD feature id')
        previous = _mechanical_feature(op, step, parameters, previous, named)
        report = _inspect(previous)
        edge_budget += report['edges']
        if edge_budget > MAX_FEATURE_EDGES:
            raise ValueError('CAD recipe exceeds cumulative topology limit')
        if 'id' in step:
            named[step['id']] = previous
    if report is None:
        raise ValueError('CAD needs a recipe or STEP input')
    return previous, report


def _section(shape, axis, offset):
    normal = _axis(axis)
    plane = cq.Face.makePlane(basePnt=tuple(a * offset for a in normal), dir=normal)
    faces = shape.intersect(plane).Faces()
    if not faces:
        return {'units': 'mm', 'axis': axis, 'offset_mm': offset, 'faces': 0, 'wires': 0,
                'area_mm2': 0.0, 'perimeter_mm': 0.0, 'bounds_mm': None}
    wires = [wire for face in faces for wire in face.Wires()]
    area, perimeter = sum(face.Area() for face in faces), sum(wire.Length() for wire in wires)
    _finite(area, perimeter)
    return {'units': 'mm', 'axis': axis, 'offset_mm': offset, 'faces': len(faces), 'wires': len(wires),
            'area_mm2': area, 'perimeter_mm': perimeter, 'bounds_mm': _bounds(cq.Compound.makeCompound(faces))}


def _triangle_normal(a, b, c):
    u, v = [q - p for p, q in zip(a, b)], [q - p for p, q in zip(a, c)]
    return (u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0])


def _mesh(shape):
    # Both formats use the same float32 coordinates, winding, and normals' source triangles.
    triangulator = BRepMesh_IncrementalMesh(shape.wrapped, 0.05, False, 0.15, False)
    if not triangulator.IsDone():
        raise ValueError('CAD tessellation failed')
    meshes, raw_count, triangle_count = [], 0, 0
    for solid in shape.Solids():
        vertices, triangles = solid.tessellate(0.05, 0.15)
        raw_count += len(triangles)
        if not triangles or raw_count > MAX_TRIANGLES:
            raise ValueError('CAD tessellation triangle limit')
        # OCCT returns vertices per face. Weld seam noise before float32 conversion.
        unique, index, remap = [], {}, []
        for vertex in vertices:
            coords = vertex.toTuple()
            _finite(*coords)
            point = struct.unpack('<3f', struct.pack('<3f', *(round(c, 6) for c in coords)))
            if point not in index:
                index[point] = len(unique)
                unique.append(point)
            remap.append(index[point])
        faces, edges = [], set()
        signed_volume6 = 0.0
        pivot = unique[0]
        for triangle in triangles:
            face = tuple(remap[i] for i in triangle)
            # Welded pole triangles have no area or net oriented boundary.
            # Keep checking the remaining triangles for degeneracy and closure.
            if len(set(face)) != 3:
                continue
            a, b, c = (unique[i] for i in face)
            normal = _triangle_normal(a, b, c)
            if normal == (0, 0, 0):
                raise ValueError('degenerate CAD mesh triangle')
            signed_volume6 += sum((x - p) * n for x, p, n in zip(a, pivot, normal))
            for i in range(3):
                edge = face[i - 1], face[i]
                if edge in edges:
                    raise ValueError('inconsistent CAD mesh winding')
                edges.add(edge)
            faces.append(face)
        if any((b, a) not in edges for a, b in edges):
            raise ValueError('open CAD mesh')
        if signed_volume6 <= 0:
            raise ValueError('CAD mesh has nonpositive volume')
        meshes.append((unique, faces))
        triangle_count += len(faces)
    return meshes, triangle_count


def _write_stl(path, meshes, count):
    with path.open('xb') as f:
        f.write(b'CadQuery solid tessellation (millimeters)'.ljust(80, b'\0'))
        f.write(struct.pack('<I', count))
        for vertices, faces in meshes:
            for i, j, k in faces:
                a, b, c = vertices[i], vertices[j], vertices[k]
                normal = _triangle_normal(a, b, c)
                size = math.hypot(*normal)
                f.write(struct.pack('<12fH', *(n / size for n in normal), *a, *b, *c, 0))


def _write_3mf(path, meshes):
    with ZipFile(path, 'x', ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml',
                         '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                         '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                         '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
                         '</Types>')
        archive.writestr('_rels/.rels',
                         '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                         '<Relationship Id="model" Target="/3D/3dmodel.model" '
                         'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>')
        with archive.open('3D/3dmodel.model', 'w') as model:
            model.write(b'<?xml version="1.0" encoding="UTF-8"?>'
                        b'<model unit="millimeter" xml:lang="en-US" '
                        b'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources>')
            for i, (vertices, faces) in enumerate(meshes, 1):
                model.write(f'<object id="{i}" type="model"><mesh><vertices>'.encode())
                model.write(''.join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in vertices).encode())
                model.write(b'</vertices><triangles>')
                model.write(''.join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in faces).encode())
                model.write(b'</triangles></mesh></object>')
            model.write(b'</resources><build>')
            model.write(''.join(f'<item objectid="{i}"/>' for i in range(1, len(meshes) + 1)).encode())
            model.write(b'</build></model>')


def _export(shape, formats, source, out_dir):
    if any(out_dir.iterdir()):
        raise ValueError('CAD export destination must be empty')
    files = [f'model.{extension}' for extension in formats] + ['source.json', 'parameters.json']
    count = None
    with TemporaryDirectory(dir=out_dir) as temp:
        stage = Path(temp)
        if 'step' in formats:
            target = stage / 'model.step'
            with _quiet_step_kernel():
                status = shape.exportStep(str(target))
            if status != IFSelect_RetDone or not 0 < target.stat().st_size <= MAX_STEP_BYTES:
                raise ValueError('CAD STEP export failed or exceeded size limit')
        if 'stl' in formats or '3mf' in formats:
            mesh, count = _mesh(shape)
            if 'stl' in formats:
                _write_stl(stage / 'model.stl', mesh, count)
            if '3mf' in formats:
                _write_3mf(stage / 'model.3mf', mesh)
        for name, data in [('source.json', source), ('parameters.json', source['parameters'])]:
            (stage / name).write_text(json.dumps(data, allow_nan=False, indent=2) + '\n', encoding='utf-8')
        if sum((stage / name).stat().st_size for name in files) > 48 * 1024 * 1024:
            raise ValueError('CAD total export exceeds size limit')
        for name in files:
            (stage / name).rename(out_dir / name)
    return {'files': files, 'triangles': count}


def run(operation: str, params: dict, inputs: dict[str, Path], out_dir: Path) -> dict:
    """Execute one CAD operation using only staged inputs and fixed output names."""
    if not isinstance(operation, str) or operation not in OPERATIONS:
        raise ValueError('unknown CAD operation')
    optional = {'input'} if operation == 'cad_import' else {'recipe', 'parameters', 'input'}
    if operation == 'cad_export':
        optional.add('formats')
    if operation == 'cad_section':
        optional.update(('axis', 'offset'))
    _fields(params, set(), optional)
    recipe = params.get('recipe', [])
    if not isinstance(recipe, list) or len(recipe) > MAX_STEPS:
        raise ValueError('invalid CAD recipe size')
    parameters = params.get('parameters', {})
    if not isinstance(parameters, dict) or len(parameters) > 64:
        raise ValueError('invalid CAD parameter set')
    for key, value in parameters.items():
        if not isinstance(key, str) or not NAME.fullmatch(key):
            raise ValueError('invalid CAD parameter name')
        _number(value)
    if not isinstance(inputs, dict) or len(inputs) > 1 or (operation == 'cad_import' and not inputs):
        raise ValueError('CAD accepts one STEP input')
    name = next(iter(inputs), None)
    if inputs and (not isinstance(name, str) or not FILE_NAME.fullmatch(name) or '..' in name
                   or not name.lower().endswith(('.step', '.stp')) or not isinstance(inputs[name], Path)):
        raise ValueError('expected flat STEP input name')
    if 'input' in params and (name is None or params['input'] != name):
        raise ValueError('unknown STEP input name')
    formats = params.get('formats', ['step'])
    if (not isinstance(formats, list) or not 1 <= len(formats) <= len(FORMATS)
            or any(not isinstance(f, str) or f not in FORMATS for f in formats) or len(set(formats)) != len(formats)):
        raise ValueError('invalid CAD export formats')
    axis = params.get('axis', 'z')
    _axis(axis)
    offset = _number(params.get('offset', 0), parameters)
    source = {'recipe': recipe, 'parameters': parameters}
    if name is not None:
        source['input'] = name
    try:
        shape, report = _evaluate(recipe, parameters, inputs.get(name))
        if operation == 'cad_section':
            return _section(shape, axis, offset)
        if operation == 'cad_parameters':
            return {'units': 'mm', 'parameters': parameters}
        if operation == 'cad_export':
            report.update(_export(shape, formats, source, out_dir))
        return report
    except (KeyboardInterrupt, MemoryError):
        raise
    except ValueError:
        raise
    except Exception:
        # Native failures can include paths or data. Do not expose their diagnostics.
        raise ValueError('CAD kernel or file operation failed') from None
