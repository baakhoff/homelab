"""Bounded mesh readers for the mesh engine: STL, OBJ, GLB and 3MF.

Each reader turns one file into a Body: welded vertices in millimetres and
triangles, with every transform of the file applied. Parsing is strict and
bounded. Anything the readers do not understand is refused rather than
guessed, and nothing a file names is ever fetched: OBJ material libraries are
ignored, GLB buffers must live inside the file, and 3MF parts are read only
from inside the package.
"""

import io
import json
import math
import re
import struct
import zipfile
from dataclasses import dataclass, field
from xml.parsers import expat

import numpy as np

MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_TRIANGLES = 1_000_000
MAX_VERTICES = 3_000_000
MAX_GLB_JSON_BYTES = 8 * 1024 * 1024
MAX_GLB_NODES = 10_000
MAX_NESTING = 16
MAX_INSTANCES = 10_000
MAX_GLB_ELEMENTS = 2 * 3 * MAX_TRIANGLES  # accessor elements decoded per file
MAX_CONCAVE_CORNERS = 256
MAX_CONCAVE_WORK = 4_000_000  # sum of squared corner counts of concave polygons
MAX_ZIP_ENTRIES = 4096
MAX_ZIP_PART_BYTES = 192 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 256 * 1024 * 1024

FORMATS = {".stl": "stl", ".obj": "obj", ".glb": "glb", ".3mf": "3mf"}

UNITS = {"micron": 0.001, "mm": 1.0, "cm": 10.0, "m": 1000.0, "in": 25.4, "ft": 304.8}
_3MF_UNITS = {"micron": "micron", "millimeter": "mm", "centimeter": "cm",
              "inch": "in", "foot": "ft", "meter": "m"}
_DEFAULT_UNIT = {"stl": "mm", "obj": "mm", "glb": "m"}

NS_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
NS_PROD = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
NS_MATERIAL = "http://schemas.microsoft.com/3dmanufacturing/material/2015/02"
_3MF_REQUIRED_OK = {NS_PROD, NS_MATERIAL}
_REL_MODEL = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"
_NS_RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
_3MF_INCLUDED_TYPES = {"model", "solidsupport", "surface"}


@dataclass
class Body:
    """One input file as a triangle mesh in millimetres."""

    name: str
    fmt: str
    unit: str
    unit_source: str
    vertices: np.ndarray
    faces: np.ndarray
    objects: int
    notes: list = field(default_factory=list)
    parts: list = field(default_factory=list)  # (label, first face, end face)

    @property
    def triangles(self):
        return self.vertices[self.faces]

    def summary(self):
        return {
            "name": self.name,
            "format": self.fmt,
            "unit": self.unit,
            "unit_source": self.unit_source,
            "scale_to_mm": UNITS[self.unit],
            "objects": self.objects,
            "triangles": int(len(self.faces)),
            "notes": list(self.notes),
        }


def file_format(name):
    lower = name.lower()
    for ext, fmt in FORMATS.items():
        if lower.endswith(ext):
            return fmt
    return None


def load(name, path, unit_override=None):
    """Read one mesh file. Raises ValueError for anything not accepted."""
    fmt = file_format(name)
    if fmt is None:
        raise ValueError("unsupported mesh format (use .stl, .obj, .glb or .3mf)")
    size = path.stat().st_size
    if size > MAX_FILE_BYTES:
        raise ValueError("mesh file larger than 32 MiB")
    data = path.read_bytes()
    notes = []
    if fmt == "3mf":
        if unit_override is not None:
            raise ValueError("a 3MF declares its own unit; it cannot be overridden")
        unit, pieces, objects = _read_3mf(data, notes)
        unit_source = "3mf-declared"
    else:
        if unit_override is not None:
            if unit_override not in UNITS:
                raise ValueError("unknown unit")
            unit, unit_source = unit_override, "params"
        else:
            unit = _DEFAULT_UNIT[fmt]
            unit_source = "gltf-spec" if fmt == "glb" else "default-unitless"
        if fmt == "stl":
            pieces = [_soup(_read_stl(data)) + (1,)]
        elif fmt == "obj":
            pieces = [_read_obj(data, notes) + (1,)]
        else:
            pieces = _read_glb(data, notes)
        objects = len({p[2] for p in pieces})
    scale = UNITS[unit]
    verts, faces, off, nf = [], [], 0, 0
    parts = []
    for v, f, label in pieces:
        v, f = _weld(np.asarray(v, dtype=np.float64) * scale, f)
        verts.append(v)
        faces.append(f + off)
        off += len(v)
        if parts and parts[-1][0] == label:
            parts[-1] = (label, parts[-1][1], nf + len(f))
        else:
            parts.append((label, nf, nf + len(f)))
        nf += len(f)
    if not faces or nf == 0:
        raise ValueError("mesh has no triangles")
    v = np.vstack(verts)
    f = np.vstack(faces).astype(np.int64)
    if not np.all(np.isfinite(v)):
        raise ValueError("mesh has non-finite coordinates")
    if len(f) > MAX_TRIANGLES:
        raise ValueError("mesh has more than %d triangles" % MAX_TRIANGLES)
    parts = [("%s#%d" % (name, k + 1), a, b) for k, (_, a, b) in enumerate(parts) if b > a]
    return Body(name=name, fmt=fmt, unit=unit, unit_source=unit_source,
                vertices=v, faces=f, objects=objects, notes=notes, parts=parts)


def _soup(tris):
    n = len(tris)
    return tris.reshape(-1, 3), np.arange(3 * n, dtype=np.int64).reshape(n, 3)


def _weld(v, f):
    """Drop unused vertices and merge exactly equal coordinates (never nearby
    ones). Called per instance, so separate instances are never fused."""
    f = np.asarray(f, np.int64).reshape(-1, 3)
    if len(f) == 0:
        return np.zeros((0, 3)), f
    v, f = _compact(v, f)
    v = v + 0.0  # -0.0 and 0.0 must weld
    uniq, inverse = np.unique(v, axis=0, return_inverse=True)
    return uniq, inverse.reshape(-1)[f]


def _compact(v, f):
    """Keep only the vertices the triangles use, renumbered in order."""
    used, inverse = np.unique(f, return_inverse=True)
    return v[used], inverse.reshape(-1).reshape(f.shape).astype(np.int64)


def _finite(values, what):
    arr = np.asarray(values, dtype=np.float64)
    if not np.all(np.isfinite(arr)):
        raise ValueError("%s: non-finite number" % what)
    return arr


# --------------------------------------------------------------------- STL

_STL_RECORD = np.dtype([("normal", "<f4", (3,)), ("v", "<f4", (3, 3)), ("attr", "<u2")])


def _read_stl(data):
    if len(data) >= 84:
        count = struct.unpack_from("<I", data, 80)[0]
        if 84 + 50 * count == len(data):
            if count == 0:
                raise ValueError("stl: no triangles")
            if count > MAX_TRIANGLES:
                raise ValueError("stl: too many triangles")
            rec = np.frombuffer(data, dtype=_STL_RECORD, count=count, offset=84)
            return _finite(rec["v"].astype(np.float64), "stl")
    if data.lstrip()[:5].lower() == b"solid":
        return _read_stl_ascii(data)
    raise ValueError("stl: neither a complete binary STL nor an ASCII STL")


def _read_stl_ascii(data):
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        raise ValueError("stl: ASCII STL with non-ASCII bytes") from None
    coords = []
    state = "outside"  # outside, solid, facet, loop
    in_loop = 0
    for raw in text.splitlines():
        tok = raw.split()
        if not tok:
            continue
        kw = tok[0].lower()
        if kw == "solid" and state == "outside":
            state = "solid"
        elif kw == "endsolid" and state == "solid":
            state = "outside"
        elif kw == "facet" and state == "solid":
            if len(tok) != 5 or tok[1].lower() != "normal":
                raise ValueError("stl: malformed facet line")
            state = "facet"
        elif kw == "outer" and state == "facet":
            if len(tok) != 2 or tok[1].lower() != "loop":
                raise ValueError("stl: malformed loop line")
            state, in_loop = "loop", 0
        elif kw == "vertex" and state == "loop":
            if len(tok) != 4:
                raise ValueError("stl: vertex needs three numbers")
            try:
                coords.append((float(tok[1]), float(tok[2]), float(tok[3])))
            except ValueError:
                raise ValueError("stl: vertex is not a number") from None
            in_loop += 1
            if len(coords) > 3 * MAX_TRIANGLES:
                raise ValueError("stl: too many triangles")
        elif kw == "endloop" and state == "loop":
            if in_loop != 3:
                raise ValueError("stl: a facet loop must have three vertices")
            state = "facet"
        elif kw == "endfacet" and state == "facet":
            state = "solid"
        else:
            raise ValueError("stl: unexpected ASCII STL statement")
    if state != "outside" or not coords:
        raise ValueError("stl: incomplete ASCII STL")
    return _finite(coords, "stl").reshape(-1, 3, 3)


# --------------------------------------------------------------------- OBJ

_OBJ_IGNORED = {"vt", "vn", "o", "g", "s", "usemtl", "mg"}
_OBJ_SKIPPED = {"l", "p"}


def _read_obj(data, notes):
    text = data.decode("utf-8", errors="replace")
    verts = []
    faces = []
    polygons = []  # (position among the triangles, corner indices)
    ntris = 0
    mtllib = 0
    skipped = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            raise ValueError("obj: line continuation is not supported")
        tok = line.split()
        kw = tok[0]
        if kw == "v":
            if len(tok) < 4:
                raise ValueError("obj: vertex needs three numbers")
            try:
                verts.append((float(tok[1]), float(tok[2]), float(tok[3])))
            except ValueError:
                raise ValueError("obj: vertex is not a number") from None
            if len(verts) > MAX_VERTICES:
                raise ValueError("obj: too many vertices")
        elif kw == "f":
            if len(tok) < 4:
                raise ValueError("obj: a face needs at least three vertices")
            idx = []
            for t in tok[1:]:
                head = t.split("/", 1)[0]
                try:
                    i = int(head)
                except ValueError:
                    raise ValueError("obj: face index is not an integer") from None
                if i == 0:
                    raise ValueError("obj: face index 0 is invalid")
                idx.append(i - 1 if i > 0 else len(verts) + i)
            if len(idx) > 3:
                polygons.append((len(faces), idx))
            ntris += len(idx) - 2
            if ntris > MAX_TRIANGLES:
                raise ValueError("obj: too many triangles")
            if len(idx) == 3:
                faces.append(tuple(idx))
        elif kw in _OBJ_IGNORED or kw == "vp":
            continue
        elif kw == "mtllib":
            mtllib += 1
        elif kw in _OBJ_SKIPPED:
            skipped += 1
        else:
            raise ValueError("obj: unsupported statement (free-form, scripts or unknown)")
    if not ntris:
        raise ValueError("obj: no faces")
    v = _finite(verts, "obj").reshape(-1, 3)
    if any(min(i) < 0 or max(i) >= len(v) for _, i in polygons) or (
            faces and (min(map(min, faces)) < 0 or max(map(max, faces)) >= len(v))):
        raise ValueError("obj: face index out of range")
    if polygons:
        work = {"work": 0, "concave": 0}
        out, last = [], 0
        for at, idx in polygons:
            out.extend(faces[last:at])
            out.extend(_split_polygon(v, idx, work))
            last = at
        out.extend(faces[last:])
        faces = out
        notes.append("%d polygons with more than three corners were split into triangles "
                     "(%d concave, triangulated inside their outline)"
                     % (len(polygons), work["concave"]))
    f = np.asarray(faces, dtype=np.int64).reshape(-1, 3)
    if mtllib:
        notes.append("%d mtllib reference(s) ignored, not read" % mtllib)
    if skipped:
        notes.append("%d line/point elements ignored" % skipped)
    return v, f


def _split_polygon(v, idx, work):
    """Triangles of one OBJ polygon with more than three corners.

    A convex polygon (seen along its mean normal) is split as a fan, as
    before. A concave one must be simple and planar; it is triangulated
    inside its outline and the result is checked against the polygon's area.
    Anything else is refused rather than split into a wrong surface.
    """
    p = v[idx]
    n = len(idx)
    q = p - p.mean(axis=0)
    normal = 0.5 * np.cross(q, np.roll(q, -1, axis=0)).sum(axis=0)
    area = float(np.linalg.norm(normal))
    size = float(np.linalg.norm(p.max(axis=0) - p.min(axis=0)))
    if not area > 1e-12 * size * size:
        raise ValueError("obj: a polygon with more than three corners has no area")
    nh = normal / area
    u = np.cross(nh, np.eye(3)[int(np.argmin(np.abs(nh)))])
    u /= np.linalg.norm(u)
    w = np.cross(nh, u)
    xy = np.stack([q @ u, q @ w], axis=1)  # counter-clockwise: u x w = normal
    e = np.roll(xy, -1, axis=0) - xy
    ep = np.roll(e, 1, axis=0)
    cross = ep[:, 0] * e[:, 1] - ep[:, 1] * e[:, 0]
    turn = np.arctan2(cross, (ep * e).sum(axis=1)).sum()
    tol2 = 1e-12 * size * size
    if np.all(cross >= -tol2) and abs(turn - 2 * math.pi) < 1e-6:
        return [(idx[0], idx[k], idx[k + 1]) for k in range(1, n - 1)]
    if n > MAX_CONCAVE_CORNERS:
        raise ValueError("obj: a concave polygon has more than %d corners" % MAX_CONCAVE_CORNERS)
    work["work"] += n * n
    if work["work"] > MAX_CONCAVE_WORK:
        raise ValueError("obj: concave polygons need more work than allowed")
    work["concave"] += 1
    if len(set(idx)) < n:
        raise ValueError("obj: a concave polygon repeats a corner")
    flat = 1e-5 * (size + float(np.abs(p).max()))
    if float(np.abs(q @ nh).max()) > flat:
        raise ValueError("obj: a concave polygon is not planar")
    if _self_crossing(xy, tol2):
        raise ValueError("obj: a polygon crosses or touches itself")
    import manifold3d

    tris = np.asarray(manifold3d.triangulate([xy]), dtype=np.int64).reshape(-1, 3)
    if len(tris) != n - 2 or tris.min() < 0 or tris.max() >= n:
        raise ValueError("obj: a concave polygon could not be triangulated reliably")
    a, b, c = xy[tris[:, 0]], xy[tris[:, 1]], xy[tris[:, 2]]
    parts = 0.5 * ((b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1])
                   - (b[:, 1] - a[:, 1]) * (c[:, 0] - a[:, 0]))
    plane = 0.5 * float((xy[:, 0] * np.roll(xy[:, 1], -1)
                         - np.roll(xy[:, 0], -1) * xy[:, 1]).sum())
    if parts.min() < -tol2 or abs(parts.sum() - plane) > 1e-9 * plane + n * tol2:
        raise ValueError("obj: a concave polygon could not be triangulated reliably")
    ids = np.asarray(idx, dtype=np.int64)
    return [tuple(int(k) for k in ids[t]) for t in tris]


def _self_crossing(xy, tol2):
    """True if two edges that are not neighbours cross or touch."""
    n = len(xy)
    a, b = xy, np.roll(xy, -1, axis=0)
    i, j = np.triu_indices(n, k=2)
    keep = ~((i == 0) & (j == n - 1))
    i, j = i[keep], j[keep]

    def orient(p, q, r):
        return ((q[:, 0] - p[:, 0]) * (r[:, 1] - p[:, 1])
                - (q[:, 1] - p[:, 1]) * (r[:, 0] - p[:, 0]))

    def sign(x):
        return np.where(np.abs(x) <= tol2, 0, np.sign(x))

    o1, o2 = sign(orient(a[i], b[i], a[j])), sign(orient(a[i], b[i], b[j]))
    o3, o4 = sign(orient(a[j], b[j], a[i])), sign(orient(a[j], b[j], b[i]))
    hit = (o1 * o2 <= 0) & (o3 * o4 <= 0)
    line = (o1 == 0) & (o2 == 0) & (o3 == 0) & (o4 == 0)
    if line.any():
        # Collinear edges only meet if their extents overlap.
        lo_i, hi_i = np.minimum(a[i], b[i]), np.maximum(a[i], b[i])
        lo_j, hi_j = np.minimum(a[j], b[j]), np.maximum(a[j], b[j])
        slack = math.sqrt(tol2)
        overlap = np.all((lo_i <= hi_j + slack) & (lo_j <= hi_i + slack), axis=1)
        hit = np.where(line, overlap, hit)
    return bool(hit.any())


# --------------------------------------------------------------------- GLB

_GLB_COMPONENT = {5121: ("<u1", 1), 5123: ("<u2", 2), 5125: ("<u4", 4), 5126: ("<f4", 4)}


def _json_no_constants(text):
    def bad(_):
        raise ValueError("glb: non-finite JSON number")
    try:
        return json.loads(text, parse_constant=bad)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        raise ValueError("glb: invalid JSON chunk") from None


def _read_glb(data, notes):
    if len(data) < 20:
        raise ValueError("glb: too short")
    magic, version, length = struct.unpack_from("<4sII", data, 0)
    if magic != b"glTF" or version != 2:
        raise ValueError("glb: not a glTF 2.0 binary")
    if length != len(data):
        raise ValueError("glb: declared length does not match the file")
    off = 12
    chunks = []
    while off < length:
        if off + 8 > length:
            raise ValueError("glb: truncated chunk header")
        clen, ctype = struct.unpack_from("<II", data, off)
        off += 8
        if off + clen > length:
            raise ValueError("glb: chunk runs past the end of the file")
        chunks.append((ctype, data[off:off + clen]))
        off += clen
    if not chunks or chunks[0][0] != 0x4E4F534A:
        raise ValueError("glb: first chunk must be JSON")
    if len(chunks[0][1]) > MAX_GLB_JSON_BYTES:
        raise ValueError("glb: JSON chunk too large")
    gltf = _json_no_constants(chunks[0][1].decode("utf-8"))
    if not isinstance(gltf, dict):
        raise ValueError("glb: JSON is not an object")
    binary = chunks[1][1] if len(chunks) > 1 and chunks[1][0] == 0x004E4942 else b""
    asset = gltf.get("asset")
    if not isinstance(asset, dict) or not str(asset.get("version", "")).startswith("2."):
        raise ValueError("glb: asset version must be 2.x")
    if gltf.get("extensionsRequired"):
        raise ValueError("glb: a required extension is not supported")
    buffers = _glist(gltf, "buffers")
    for i, b in enumerate(buffers):
        if not isinstance(b, dict) or "uri" in b:
            raise ValueError("glb: buffers must be embedded (no URIs are fetched)")
        if i > 0:
            raise ValueError("glb: only the embedded binary buffer is supported")
        if not isinstance(b.get("byteLength"), int) or b["byteLength"] > len(binary):
            raise ValueError("glb: buffer length exceeds the binary chunk")
    nodes = _glist(gltf, "nodes")
    if len(nodes) > MAX_GLB_NODES:
        raise ValueError("glb: too many nodes")
    scenes = _glist(gltf, "scenes")
    if "scene" in gltf:
        scene = _gindex(scenes, gltf["scene"], "scene")
    elif scenes:
        scene = scenes[0]
    else:
        raise ValueError("glb: no scene")
    roots = scene.get("nodes", []) if isinstance(scene, dict) else None
    if not isinstance(roots, list):
        raise ValueError("glb: scene nodes must be a list")
    meshes = _glist(gltf, "meshes")
    ctx = {"gltf": gltf, "binary": binary, "pieces": [], "tris": 0,
           "skipped_modes": 0, "mirrored": 0, "skins": 0, "morph": 0, "instance": 0,
           "accessors": {}, "elements": 0, "meshes": {}}

    def visit(index, parent, path):
        node = _gindex(nodes, index, "node")
        if index in path:
            raise ValueError("glb: node hierarchy has a cycle")
        if len(path) >= MAX_NESTING * 4:
            raise ValueError("glb: node hierarchy too deep")
        world = parent @ _node_matrix(node)
        if "mesh" in node:
            m = _gindex(meshes, node["mesh"], "mesh")
            ctx["instance"] += 1
            if "skin" in node:
                ctx["skins"] += 1
            v, f = _mesh_welded(node["mesh"], m, ctx)
            if len(f):
                ctx["tris"] += len(f)
                if ctx["tris"] > MAX_TRIANGLES:
                    raise ValueError("glb: too many triangles")
                if len(ctx["pieces"]) >= MAX_INSTANCES:
                    raise ValueError("glb: too many mesh instances")
                ctx["pieces"].append(_apply(world, v, f, ctx) + (ctx["instance"],))
        children = node.get("children", [])
        if not isinstance(children, list):
            raise ValueError("glb: children must be a list")
        for c in children:
            visit(c, world, path | {index})

    for r in roots:
        visit(r, np.eye(4), frozenset())
    if ctx["skipped_modes"]:
        notes.append("%d point/line primitives ignored" % ctx["skipped_modes"])
    if ctx["skins"]:
        notes.append("skinned meshes read in their bind pose")
    if ctx["morph"]:
        notes.append("morph targets ignored; base geometry read")
    if ctx["mirrored"]:
        notes.append("%d mirrored instance(s); triangle order flipped to keep the volume sign"
                     % ctx["mirrored"])
    return ctx["pieces"]


def _glist(gltf, key):
    value = gltf.get(key, [])
    if not isinstance(value, list):
        raise ValueError("glb: %s must be a list" % key)
    return value


def _gindex(items, index, what):
    if not isinstance(index, int) or isinstance(index, bool) or not 0 <= index < len(items):
        raise ValueError("glb: %s index out of range" % what)
    item = items[index]
    if not isinstance(item, dict):
        raise ValueError("glb: %s is not an object" % what)
    return item


def _numbers(value, n, what):
    if (not isinstance(value, list) or len(value) != n
            or not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in value)):
        raise ValueError("glb: %s must be %d numbers" % (what, n))
    return _finite(value, "glb")


def _node_matrix(node):
    has_trs = any(k in node for k in ("translation", "rotation", "scale"))
    if "matrix" in node:
        if has_trs:
            raise ValueError("glb: node has both matrix and TRS")
        m = _numbers(node["matrix"], 16, "matrix").reshape(4, 4).T
        if not np.allclose(m[3], [0, 0, 0, 1]):
            raise ValueError("glb: node matrix is not affine")
        return m
    t = _numbers(node.get("translation", [0, 0, 0]), 3, "translation")
    q = _numbers(node.get("rotation", [0, 0, 0, 1]), 4, "rotation")
    s = _numbers(node.get("scale", [1, 1, 1]), 3, "scale")
    norm = np.linalg.norm(q)
    if norm < 1e-6:
        raise ValueError("glb: zero rotation quaternion")
    x, y, z, w = q / norm
    r = np.array([
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
    ])
    m = np.eye(4)
    m[:3, :3] = r * s[None, :]
    m[:3, 3] = t
    return m


def _apply(matrix, v, f, ctx):
    a = matrix[:3, :3]
    det = np.linalg.det(a)
    scale = max(np.abs(a).max(), 1e-300)
    if abs(det) <= 1e-12 * scale ** 3:
        raise ValueError("singular (zero-scale) transform")
    w = v @ a.T + matrix[:3, 3]
    if det < 0:
        ctx["mirrored"] += 1
        f = f[:, ::-1]
    return w, f


def _accessor(ctx, index, want_type, allowed_components):
    gltf, binary = ctx["gltf"], ctx["binary"]
    acc = _gindex(_glist(gltf, "accessors"), index, "accessor")
    if "sparse" in acc:
        raise ValueError("glb: sparse accessors are not supported")
    if acc.get("type") != want_type:
        raise ValueError("glb: accessor has the wrong type")
    comp = acc.get("componentType")
    if comp not in allowed_components:
        raise ValueError("glb: accessor component type not supported")
    dtype, size = _GLB_COMPONENT[comp]
    width = 3 if want_type == "VEC3" else 1
    count = acc.get("count")
    if not isinstance(count, int) or count < 0 or count > 3 * MAX_TRIANGLES:
        raise ValueError("glb: accessor count out of range")
    ctx["elements"] += count
    if ctx["elements"] > MAX_GLB_ELEMENTS:
        raise ValueError("glb: the accessors hold more elements than allowed")
    if "bufferView" not in acc:
        raise ValueError("glb: accessor without a buffer view")
    view = _gindex(_glist(gltf, "bufferViews"), acc["bufferView"], "bufferView")
    if view.get("buffer") != 0:
        raise ValueError("glb: buffer view must use the embedded buffer")
    v_off = view.get("byteOffset", 0)
    v_len = view.get("byteLength")
    a_off = acc.get("byteOffset", 0)
    for x in (v_off, v_len, a_off):
        if not isinstance(x, int) or isinstance(x, bool) or x < 0:
            raise ValueError("glb: invalid byte offset or length")
    if v_off + v_len > len(binary):
        raise ValueError("glb: buffer view runs past the buffer")
    elem = size * width
    stride = view.get("byteStride", elem)
    if not isinstance(stride, int) or stride < elem or stride > 252:
        raise ValueError("glb: invalid byte stride")
    if count == 0:
        return np.zeros((0, width))
    need = a_off + stride * (count - 1) + elem
    if need > v_len:
        raise ValueError("glb: accessor runs past its buffer view")
    region = binary[v_off + a_off: v_off + need]
    arr = np.ndarray(shape=(count, width), dtype=np.dtype(dtype), buffer=region,
                     offset=0, strides=(stride, size))
    return np.array(arr, dtype=np.float64 if comp == 5126 else np.int64)


def _decoded(ctx, index, want_type, allowed_components):
    """An accessor decoded once per file, however many primitives use it."""
    key = (index if isinstance(index, int) and not isinstance(index, bool) else repr(index),
           want_type)
    if key not in ctx["accessors"]:
        ctx["accessors"][key] = _accessor(ctx, index, want_type, allowed_components)
    return ctx["accessors"][key]


def _mesh_welded(index, mesh_obj, ctx):
    """All triangle primitives of one glTF mesh as one welded vertex set.

    Built once per mesh in the mesh's own frame: only the vertices the
    triangles use, and exactly equal positions of different primitives
    merged. Every node that uses the mesh is a separate instance of it.
    """
    if index not in ctx["meshes"]:
        vs, fs, off, tris = [], [], 0, 0
        for v, f in _mesh_triangles(mesh_obj, ctx):
            tris += len(f)
            if tris > MAX_TRIANGLES:
                raise ValueError("glb: too many triangles")
            if len(f) == 0:
                continue
            v, f = _compact(v, f)
            vs.append(v)
            fs.append(f + off)
            off += len(v)
        if fs:
            ctx["meshes"][index] = _weld(np.vstack(vs), np.vstack(fs))
        else:
            ctx["meshes"][index] = (np.zeros((0, 3)), np.zeros((0, 3), dtype=np.int64))
    return ctx["meshes"][index]


def _mesh_triangles(mesh_obj, ctx):
    prims = mesh_obj.get("primitives")
    if not isinstance(prims, list):
        raise ValueError("glb: mesh primitives must be a list")
    out = []
    for p in prims:
        if not isinstance(p, dict):
            raise ValueError("glb: primitive is not an object")
        mode = p.get("mode", 4)
        if mode in (0, 1, 2, 3):
            ctx["skipped_modes"] += 1
            continue
        if mode not in (4, 5, 6):
            raise ValueError("glb: unknown primitive mode")
        if p.get("targets"):
            ctx["morph"] += 1
        attrs = p.get("attributes")
        if not isinstance(attrs, dict) or "POSITION" not in attrs:
            raise ValueError("glb: primitive without POSITION")
        v = _finite(_decoded(ctx, attrs["POSITION"], "VEC3", (5126,)), "glb")
        if "indices" in p:
            idx = _decoded(ctx, p["indices"], "SCALAR", (5121, 5123, 5125)).reshape(-1)
        else:
            idx = np.arange(len(v), dtype=np.int64)
        if len(idx) and (idx.min() < 0 or idx.max() >= len(v)):
            raise ValueError("glb: index out of range")
        if mode == 4:
            if len(idx) % 3:
                raise ValueError("glb: triangle index count not a multiple of 3")
            f = idx.reshape(-1, 3)
        elif mode == 5:
            n = len(idx) - 2
            if n < 1:
                continue
            k = np.arange(n)
            even = (k % 2) == 0
            f = np.where(even[:, None],
                         np.stack([idx[k], idx[k + 1], idx[k + 2]], 1),
                         np.stack([idx[k + 1], idx[k], idx[k + 2]], 1))
        else:
            n = len(idx) - 2
            if n < 1:
                continue
            k = np.arange(n)
            f = np.stack([np.full(n, idx[0]), idx[k + 1], idx[k + 2]], 1)
        out.append((v, f.astype(np.int64)))
    return out


# --------------------------------------------------------------------- 3MF

def _zip_read(z, infos, name, notes_limit=MAX_ZIP_PART_BYTES):
    info = infos.get(name.lower())
    if info is None:
        raise ValueError("3mf: package part missing")
    if info.flag_bits & 0x1:
        raise ValueError("3mf: encrypted package parts are not supported")
    if info.file_size > notes_limit:
        raise ValueError("3mf: package part too large")
    try:
        with z.open(info) as fh:
            data = fh.read(notes_limit + 1)
    except (zipfile.BadZipFile, OSError, NotImplementedError, EOFError):
        raise ValueError("3mf: package part cannot be read") from None
    if len(data) > notes_limit:
        raise ValueError("3mf: package part too large")
    return data


def _xml_parser():
    p = expat.ParserCreate(namespace_separator=" ")

    def refuse(*_args):
        raise ValueError("3mf: DTDs and entities are not accepted")

    p.StartDoctypeDeclHandler = refuse
    p.EntityDeclHandler = refuse
    p.UnparsedEntityDeclHandler = refuse
    p.ExternalEntityRefHandler = refuse
    p.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    return p


def _xml_parse(parser, data):
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise ValueError("3mf: DTDs and entities are not accepted")
    try:
        parser.Parse(data, True)
    except expat.ExpatError:
        raise ValueError("3mf: malformed XML") from None


def _start_part(z, infos):
    if "_rels/.rels" not in infos:
        return "3d/3dmodel.model"
    data = _zip_read(z, infos, "_rels/.rels", 1024 * 1024)
    targets = []
    p = _xml_parser()

    def start(name, attrs):
        if name == _NS_RELS + " Relationship" and attrs.get("Type") == _REL_MODEL:
            targets.append(attrs.get("Target", ""))
    p.StartElementHandler = start
    _xml_parse(p, data)
    if len(targets) != 1:
        raise ValueError("3mf: package must name exactly one 3D model start part")
    return targets[0]


def _part_name(target):
    t = target.strip().lstrip("/")
    if ".." in t.split("/") or not t:
        raise ValueError("3mf: invalid part path")
    return t


def _matrix_3mf(text):
    if text is None:
        return np.eye(4)
    parts = text.split()
    if len(parts) != 12:
        raise ValueError("3mf: a transform needs 12 numbers")
    try:
        vals = _finite([float(x) for x in parts], "3mf")
    except ValueError:
        raise ValueError("3mf: transform is not numeric") from None
    a = vals[:9].reshape(3, 3)  # rows m0*, m1*, m2*; points are row vectors
    m = np.eye(4)
    m[:3, :3] = a.T
    m[:3, 3] = vals[9:]
    return m


class _Model:
    def __init__(self, path, is_root):
        self.path = path
        self.is_root = is_root
        self.unit = "mm"
        self.objects = {}
        self.items = []
        self.required = []


def _parse_model(data, path, is_root):
    model = _Model(path, is_root)
    p = _xml_parser()
    ns = {}
    state = {"obj": None, "verts": None, "tris": None, "depth": 0, "in_build": False,
             "seen_model": False, "nv": 0, "nt": 0}
    core = NS_CORE + " "

    def ns_start(prefix, uri):
        ns[prefix or ""] = uri

    def start(name, attrs):
        state["depth"] += 1
        if name == core + "model":
            if state["depth"] != 1:
                raise ValueError("3mf: nested model element")
            state["seen_model"] = True
            unit = attrs.get("unit", "millimeter")
            if unit not in _3MF_UNITS:
                raise ValueError("3mf: unknown unit")
            model.unit = _3MF_UNITS[unit]
            for prefix in attrs.get("requiredextensions", "").split():
                uri = ns.get(prefix)
                if uri is None:
                    raise ValueError("3mf: required extension prefix not declared")
                if uri not in _3MF_REQUIRED_OK:
                    raise ValueError("3mf: a required extension is not supported")
                model.required.append(uri)
            return
        if not state["seen_model"]:
            raise ValueError("3mf: root element is not a 3MF model")
        if name == core + "object":
            oid = attrs.get("id")
            if oid is None or oid in model.objects:
                raise ValueError("3mf: object id missing or repeated")
            state["obj"] = {"id": oid, "type": attrs.get("type", "model"),
                            "verts": [], "tris": [], "components": [], "has_mesh": False}
        elif name == core + "mesh" and state["obj"] is not None:
            state["obj"]["has_mesh"] = True
        elif name == core + "vertex" and state["obj"] is not None:
            try:
                state["obj"]["verts"].append(
                    (float(attrs["x"]), float(attrs["y"]), float(attrs["z"])))
            except (KeyError, ValueError):
                raise ValueError("3mf: vertex needs numeric x, y and z") from None
            state["nv"] += 1
            if state["nv"] > MAX_VERTICES:
                raise ValueError("3mf: too many vertices")
        elif name == core + "triangle" and state["obj"] is not None:
            try:
                state["obj"]["tris"].append(
                    (int(attrs["v1"]), int(attrs["v2"]), int(attrs["v3"])))
            except (KeyError, ValueError):
                raise ValueError("3mf: triangle needs integer v1, v2 and v3") from None
            state["nt"] += 1
            if state["nt"] > MAX_TRIANGLES:
                raise ValueError("3mf: too many triangles")
        elif name == core + "component" and state["obj"] is not None:
            ppath = attrs.get(NS_PROD + " path")
            if ppath is not None and not is_root:
                raise ValueError("3mf: only the root model may reference other parts")
            if "objectid" not in attrs:
                raise ValueError("3mf: component without objectid")
            state["obj"]["components"].append(
                (attrs["objectid"], _matrix_3mf(attrs.get("transform")),
                 _part_name(ppath) if ppath else None))
        elif name == core + "build":
            state["in_build"] = True
        elif name == core + "item" and state["in_build"]:
            ppath = attrs.get(NS_PROD + " path")
            if ppath is not None and not is_root:
                raise ValueError("3mf: only the root model may reference other parts")
            if "objectid" not in attrs:
                raise ValueError("3mf: build item without objectid")
            model.items.append((attrs["objectid"], _matrix_3mf(attrs.get("transform")),
                                _part_name(ppath) if ppath else None))

    def end(name):
        state["depth"] -= 1
        if name == core + "object" and state["obj"] is not None:
            o = state["obj"]
            if o["has_mesh"]:
                v = _finite(o["verts"], "3mf").reshape(-1, 3)
                f = np.asarray(o["tris"], dtype=np.int64).reshape(-1, 3)
                if len(f) and (f.min() < 0 or f.max() >= len(v)):
                    raise ValueError("3mf: triangle index out of range")
                o["mesh"] = (v, f)
            else:
                o["mesh"] = None
            del o["verts"], o["tris"]
            model.objects[o["id"]] = o
            state["obj"] = None
        elif name == core + "build":
            state["in_build"] = False

    p.StartNamespaceDeclHandler = ns_start
    p.StartElementHandler = start
    p.EndElementHandler = end
    _xml_parse(p, data)
    if not state["seen_model"]:
        raise ValueError("3mf: no model element")
    return model


def _read_3mf(data, notes):
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        infos_list = z.infolist()
    except (zipfile.BadZipFile, OSError, ValueError, EOFError):
        raise ValueError("3mf: not a readable ZIP package") from None
    with z:
        if len(infos_list) > MAX_ZIP_ENTRIES:
            raise ValueError("3mf: too many package parts")
        if sum(i.file_size for i in infos_list) > MAX_ZIP_TOTAL_BYTES:
            raise ValueError("3mf: package expands beyond the size limit")
        infos = {}
        for info in infos_list:
            infos[info.filename.lstrip("/").lower()] = info
        root_name = _part_name(_start_part(z, infos))
        models = {}

        def get_model(path):
            key = path.lower()
            if key not in models:
                models[key] = _parse_model(_zip_read(z, infos, path), path,
                                           is_root=(key == root_name.lower()))
            return models[key]

        root = get_model(root_name)
        if not root.items:
            raise ValueError("3mf: build has no items")
        pieces = []
        counters = {"tris": 0, "skipped": {}, "mirrored": 0}

        def instantiate(model, oid, matrix, chain, item):
            key = (model.path.lower(), oid)
            if key in chain:
                raise ValueError("3mf: component cycle")
            if len(chain) >= MAX_NESTING:
                raise ValueError("3mf: components nested too deeply")
            obj = model.objects.get(oid)
            if obj is None:
                raise ValueError("3mf: reference to a missing object")
            if obj["mesh"] is not None and len(obj["mesh"][1]):
                if not obj.get("compact"):
                    # Only the vertices the triangles use travel with each instance.
                    obj["mesh"] = _compact(np.asarray(obj["mesh"][0], dtype=np.float64),
                                           np.asarray(obj["mesh"][1], dtype=np.int64))
                    obj["compact"] = True
                v, f = obj["mesh"]
                counters["tris"] += len(f)
                if counters["tris"] > MAX_TRIANGLES:
                    raise ValueError("3mf: too many triangles after instancing")
                if len(pieces) >= MAX_INSTANCES:
                    raise ValueError("3mf: too many instances")
                pieces.append(_apply(matrix, v, f, counters) + (item,))
            for child_id, child_m, child_path in obj["components"]:
                target = get_model(child_path) if child_path else model
                if target.unit != root.unit:
                    raise ValueError("3mf: model parts declare different units")
                instantiate(target, child_id, matrix @ child_m, chain | {key}, item)

        for item, (oid, m, ppath) in enumerate(root.items):
            model = get_model(ppath) if ppath else root
            if model.unit != root.unit:
                raise ValueError("3mf: model parts declare different units")
            obj = model.objects.get(oid)
            if obj is None:
                raise ValueError("3mf: build item references a missing object")
            if obj["type"] not in _3MF_INCLUDED_TYPES:
                counters["skipped"][obj["type"]] = counters["skipped"].get(obj["type"], 0) + 1
                continue
            instantiate(model, oid, m, frozenset(), item)
    for kind, n in sorted(counters["skipped"].items()):
        notes.append("%d build item(s) of type %s skipped" % (n, re.sub(r"[^a-z]", "", kind)[:20]))
    if counters["mirrored"]:
        notes.append("%d mirrored instance(s); triangle order flipped to keep the volume sign"
                     % counters["mirrored"])
    if not pieces:
        raise ValueError("3mf: no printable mesh in the build")
    return root.unit, pieces, len({p[2] for p in pieces})


def unit_factor(unit):
    return UNITS[unit]


def is_finite_number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
