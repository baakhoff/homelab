"""Check a running geometry worker over HTTP with the contract's minimal examples.

    python worker_checks.py http://127.0.0.1:8080 [--startup-timeout S] [--timeout S] [--job-timeout S]

CI runs it inside the geometry image, against the real worker, started with
no network, from inside the worker's network namespace. It needs the
standard library and, to reopen STEP files, the CAD kernel (OCP) the image
carries; without OCP the STEP check fails rather than passing on less.
Each check pins only what contract v1 fixes - the job protocol,
millimetres, the 10 x 20 x 3 mm box of the minimal examples, the 128 px
render - and opens the files and reports the worker really returned: STEP
through the CAD kernel, 3MF as a package from its root relationships on.
The run stops at the first failure and exits 1. It prints check names and
short findings, never a payload.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import http.client
import io
import json
import math
import posixpath
import re
import struct
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections import Counter
from contextlib import contextmanager

CHECK_NAMES = ("startup", "health", "missing-job", "cad-export", "mesh-inspect", "blender-render")

BOX = (10.0, 20.0, 3.0)
BOX_VOLUME = 600.0
LENGTH_TOL = 1e-3  # mm; STL and 3MF carry float32 coordinates
VOLUME_TOL = 1e-2  # mm3
RESOLUTION = 128
CAD_PARAMS = {"recipe": [{"op": "box", "size": [10, 20, 3]}], "formats": ["step", "stl", "3mf"]}
RENDER_PARAMS = {"objects": [{"type": "box", "size": [10, 20, 3]}], "resolution": RESOLUTION, "samples": 1}

STATES = {"running", "succeeded", "failed", "timed_out", "cancelled"}
JOB_ID = re.compile(r"[0-9a-f]{32}")
FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}")
MAX_RESPONSE = 68 * 1024 * 1024
THREEMF_NS = "{http://schemas.microsoft.com/3dmanufacturing/core/2015/02}"
OPC_TYPES_NS = "{http://schemas.openxmlformats.org/package/2006/content-types}"
OPC_RELS_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
START_PART = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"
MODEL_TYPE = "application/vnd.ms-package.3dmanufacturing-3dmodel+xml"
RELS_TYPE = "application/vnd.openxmlformats-package.relationships+xml"
THREEMF_UNITS = ("micron", "millimeter", "centimeter", "inch", "foot", "meter")


class CheckFailed(AssertionError):
    """A check saw something the worker should not have answered."""


def expect(condition, message):
    if not condition:
        raise CheckFailed(message)


# -- HTTP -------------------------------------------------------------------


def _finite_float(text):
    value = float(text)
    expect(math.isfinite(value), f"JSON number {text[:24]} is not finite as a double")
    return value


def _finite_int(text):
    value = int(text)
    try:
        float(value)
    except OverflowError:
        raise CheckFailed(f"JSON number {text[:24]}... is not finite as a double") from None
    return value


def _no_constant(name):
    raise CheckFailed(f"JSON constant {name} is not a finite number")


class Response:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = {k.lower(): v for k, v in headers}
        self.body = body

    @property
    def content_type(self):
        return self.headers.get("content-type", "")

    def json(self, what):
        """The body as JSON, refusing NaN, the infinities and any number a
        double cannot hold, as strict JSON does."""
        expect(self.content_type.startswith("application/json"), f"{what}: content type {self.content_type!r}, not JSON")
        try:
            return json.loads(self.body, parse_float=_finite_float, parse_int=_finite_int, parse_constant=_no_constant)
        except CheckFailed as e:
            raise CheckFailed(f"{what}: {e}") from None
        except ValueError as e:
            raise CheckFailed(f"{what}: body is not JSON ({e})") from None


class Worker:
    """One worker's base URL, and a timeout for every request to it."""

    def __init__(self, base_url, timeout=60.0):
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme != "http" or not parsed.hostname:
            raise ValueError(f"expected http://host:port, got {base_url!r}")
        self.host = parsed.hostname
        self.port = parsed.port or 80
        self.timeout = timeout

    def request(self, what, method, path, body=None):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
        try:
            headers = {"Content-Type": "application/json"} if body is not None else {}
            conn.request(method, path, body=body, headers=headers)
            resp = conn.getresponse()
            data = resp.read(MAX_RESPONSE + 1)
            expect(len(data) <= MAX_RESPONSE, f"{what}: response over {MAX_RESPONSE} bytes")
            return Response(resp.status, resp.getheaders(), data)
        except (OSError, http.client.HTTPException) as e:
            raise CheckFailed(f"{what}: {method} {path} failed: {type(e).__name__}: {e}") from None
        finally:
            conn.close()

    def post_json(self, what, path, payload):
        return self.request(what, "POST", path, json.dumps(payload).encode())


# -- STL, 3MF, STEP, PNG ------------------------------------------------------


def box_stl(size=BOX):
    """A binary STL of a box from the origin to `size`, wound outward: the
    mesh check's input, made here so it depends on no other engine."""
    sx, sy, sz = size

    def c(i, j, k):
        return (sx * i, sy * j, sz * k)

    quads = (
        (c(0, 0, 0), c(0, 1, 0), c(1, 1, 0), c(1, 0, 0)),  # z = 0
        (c(0, 0, 1), c(1, 0, 1), c(1, 1, 1), c(0, 1, 1)),  # z = sz
        (c(0, 0, 0), c(1, 0, 0), c(1, 0, 1), c(0, 0, 1)),  # y = 0
        (c(0, 1, 0), c(0, 1, 1), c(1, 1, 1), c(1, 1, 0)),  # y = sy
        (c(0, 0, 0), c(0, 0, 1), c(0, 1, 1), c(0, 1, 0)),  # x = 0
        (c(1, 0, 0), c(1, 1, 0), c(1, 1, 1), c(1, 0, 1)),  # x = sx
    )
    out = bytearray(b"geometry worker check: box".ljust(80, b" "))
    out += struct.pack("<I", 2 * len(quads))
    for a, b, cc, d in quads:
        for tri in ((a, b, cc), (a, cc, d)):
            out += struct.pack("<12fH", 0.0, 0.0, 0.0, *tri[0], *tri[1], *tri[2], 0)
    return bytes(out)


def stl_triangles(data):
    """The triangles of a binary or ASCII STL."""
    if len(data) >= 84:
        (count,) = struct.unpack_from("<I", data, 80)
        if count and len(data) == 84 + 50 * count:
            tris = []
            for i in range(count):
                v = struct.unpack_from("<12f", data, 84 + 50 * i)
                tris.append((v[3:6], v[6:9], v[9:12]))
            return tris
    if data.lstrip().startswith(b"solid") and b"facet" in data:
        try:
            verts = [tuple(float(n) for n in m.group(1).split())
                     for m in re.finditer(rb"vertex\s+(\S+\s+\S+\s+\S+)", data)]
        except ValueError:
            raise CheckFailed("stl: a vertex does not parse") from None
        expect(verts and len(verts) % 3 == 0, "stl: ASCII vertices do not make whole triangles")
        return [tuple(verts[i:i + 3]) for i in range(0, len(verts), 3)]
    raise CheckFailed(f"stl: length {len(data)} matches neither a binary STL nor an ASCII one")


def _matrix(text):
    """A 3MF transform: 12 numbers, rows of a 4x3 matrix, points as rows."""
    try:
        m = [float(v) for v in text.split()]
    except ValueError:
        raise CheckFailed("3mf: a transform does not parse") from None
    expect(len(m) == 12 and all(math.isfinite(v) for v in m), "3mf: a transform is not 12 finite numbers")
    expect(abs(_det(m)) > 1e-12, "3mf: a transform is singular")
    return m


def _det(m):
    return (m[0] * (m[4] * m[8] - m[5] * m[7]) - m[1] * (m[3] * m[8] - m[5] * m[6])
            + m[2] * (m[3] * m[7] - m[4] * m[6]))


def _compose(a, b):
    """a then b, both 3MF transforms."""
    out = []
    for row in range(4):
        r = a[row * 3:row * 3 + 3]
        for col in range(3):
            v = sum(r[k] * b[k * 3 + col] for k in range(3))
            out.append(v + (b[9 + col] if row == 3 else 0.0))
    return out


def _apply(m, p):
    x, y, z = p
    return (x * m[0] + y * m[3] + z * m[6] + m[9],
            x * m[1] + y * m[4] + z * m[7] + m[10],
            x * m[2] + y * m[5] + z * m[8] + m[11])


IDENTITY = [1.0, 0, 0, 0, 1.0, 0, 0, 0, 1.0, 0, 0, 0]


def _xml(what, data):
    try:
        return ET.fromstring(data)
    except ET.ParseError as e:
        raise CheckFailed(f"3mf: {what} does not parse ({e})") from None


def _part_name(target):
    """The part a relationship of the package root points at, resolved
    against the root as OPC resolves it: an absolute, case-insensitive
    name."""
    parsed = urllib.parse.urlsplit(target)
    expect(target and not (parsed.scheme or parsed.netloc or parsed.query or parsed.fragment),
           f"3mf: relationship target {target!r} is not a part of the package")
    name = posixpath.normpath(posixpath.join("/", urllib.parse.unquote(parsed.path)))
    expect(name not in ("/", "//") and not name.endswith("/"), f"3mf: relationship target {target!r} names no part")
    return name


def threemf_model(data):
    """The name and bytes of a 3MF package's model part, found as a consumer
    finds it: the root relationships' one StartPart relationship to a 3D
    model names it, wherever it is, and the content types say what it is."""
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise CheckFailed(f"3mf: not a ZIP package ({e})") from None
    with z:
        expect(z.testzip() is None, "3mf: a member fails its CRC")
        members = {urllib.parse.unquote(n).lower(): n for n in z.namelist() if not n.endswith("/")}

        def read(name):
            member = members.get(name.lstrip("/").lower())
            expect(member, f"3mf: {name} is not in the package")
            return z.read(member)

        expect("[content_types].xml" in members, "3mf: no [Content_Types].xml, so no part has a content type")
        types = _xml("[Content_Types].xml", read("[Content_Types].xml"))
        expect(types.tag == f"{OPC_TYPES_NS}Types", "3mf: [Content_Types].xml is not an OPC content types part")
        defaults = {d.get("Extension", "").lower(): d.get("ContentType", "") for d in types.findall(f"{OPC_TYPES_NS}Default")}
        overrides = {o.get("PartName", "").lower(): o.get("ContentType", "") for o in types.findall(f"{OPC_TYPES_NS}Override")}

        def content_type(name):
            # The extension is what follows the last dot of the last segment: "rels" for "/_rels/.rels".
            last = name.rsplit("/", 1)[-1]
            ext = last.rpartition(".")[2].lower() if "." in last else ""
            return overrides.get(name.lower(), defaults.get(ext, "")).lower()

        expect("_rels/.rels" in members, "3mf: no root relationships part (_rels/.rels), so nothing names the model")
        expect(content_type("/_rels/.rels") == RELS_TYPE,
               f"3mf: _rels/.rels has content type {content_type('/_rels/.rels')!r}, expected {RELS_TYPE}")
        rels = _xml("_rels/.rels", read("/_rels/.rels"))
        expect(rels.tag == f"{OPC_RELS_NS}Relationships", "3mf: _rels/.rels is not an OPC relationships part")
        starts = [r for r in rels.findall(f"{OPC_RELS_NS}Relationship") if r.get("Type") == START_PART]
        expect(len(starts) == 1, f"3mf: {len(starts)} StartPart relationships to a 3D model, expected exactly one")
        expect(starts[0].get("TargetMode", "Internal") == "Internal",
               "3mf: the StartPart relationship points outside the package")
        name = _part_name(starts[0].get("Target", ""))
        model = read(name)
        expect(content_type(name) == MODEL_TYPE,
               f"3mf: the model part {name} has content type {content_type(name)!r}, expected {MODEL_TYPE}")
        return name, model


def threemf_triangles(data):
    """The unit and the world-space triangles of every build item of a 3MF
    package's model part, components and transforms applied."""
    name, model = threemf_model(data)
    root = _xml(f"model part {name}", model)
    expect(root.tag == f"{THREEMF_NS}model", f"3mf: {name} is not a 3MF core model")
    required = root.get("requiredextensions", "").split()
    expect(not required, f"3mf: the model requires extensions {required}, which this check does not read")
    unit = root.get("unit", "millimeter")
    expect(unit in THREEMF_UNITS, f"3mf: unit {unit!r} is not a 3MF unit")
    resources = root.find(f"{THREEMF_NS}resources")
    build = root.find(f"{THREEMF_NS}build")
    expect(resources is not None and build is not None, "3mf: the model has no resources or no build")
    objects = {o.get("id"): o for o in resources.findall(f"{THREEMF_NS}object")}

    def flatten(obj_id, m, depth):
        expect(depth < 8 and obj_id in objects, f"3mf: object {obj_id!r} is missing or nested too deep")
        obj = objects[obj_id]
        mesh = obj.find(f"{THREEMF_NS}mesh")
        tris = []
        if mesh is not None:
            try:
                verts = [tuple(float(v.get(a, "")) for a in "xyz") for v in mesh.iter(f"{THREEMF_NS}vertex")]
                idx = [tuple(int(t.get(a, "")) for a in ("v1", "v2", "v3")) for t in mesh.iter(f"{THREEMF_NS}triangle")]
            except ValueError:
                raise CheckFailed("3mf: a vertex or triangle does not parse") from None
            expect(all(math.isfinite(c) for v in verts for c in v), "3mf: a vertex is not finite")
            expect(all(0 <= i < len(verts) for t in idx for i in t), "3mf: a triangle names a vertex that does not exist")
            expect(all(len(set(t)) == 3 for t in idx), "3mf: a triangle's three vertices are not distinct")
            world = [_apply(m, v) for v in verts]
            # A mirroring transform must not turn the shape inside out (3MF core 4.1).
            order = (0, 2, 1) if _det(m) < 0 else (0, 1, 2)
            tris += [tuple(world[t[k]] for k in order) for t in idx]
        components = obj.find(f"{THREEMF_NS}components")
        for comp in components.findall(f"{THREEMF_NS}component") if components is not None else ():
            local = _matrix(comp.get("transform")) if comp.get("transform") else IDENTITY
            tris += flatten(comp.get("objectid"), _compose(local, m), depth + 1)
        return tris

    tris = []
    for item in build.findall(f"{THREEMF_NS}item"):
        m = _matrix(item.get("transform")) if item.get("transform") else IDENTITY
        tris += flatten(item.get("objectid"), m, 0)
    expect(tris, "3mf: the build holds no triangles")
    return unit, tris


# Strings (with '' for a quote) and comments, where a '#' is not a reference.
STEP_TEXT = re.compile(r"'(?:[^']|'')*'|/\*.*?\*/", re.S)
STEP_ENTITY = re.compile(r"^\s*#(\d+)\s*=([^;]*);", re.M)


def step_references(data):
    """Check that a STEP file is one Part 21 exchange structure in which
    every entity is defined once and every reference names an entity."""
    text = data.decode("latin-1")
    expect(text.lstrip().startswith("ISO-10303-21;"), "step: no ISO-10303-21 header")
    expect(text.rstrip().endswith("END-ISO-10303-21;"), "step: no END-ISO-10303-21 trailer")
    text = STEP_TEXT.sub(lambda m: "''" if m.group(0).startswith("'") else " ", text)
    m = re.search(r"\bDATA\s*;(.*?)\bENDSEC\s*;", text, re.S)
    expect(m, "step: no DATA section")
    entities = STEP_ENTITY.findall(m.group(1))
    expect(entities, "step: the DATA section holds no entities")
    defined = Counter(int(i) for i, _ in entities)
    twice = sorted(i for i, n in defined.items() if n > 1)
    expect(not twice, f"step: #{twice[0] if twice else ''} is defined twice")
    for i, body in entities:
        for ref in re.findall(r"#(\d+)", body):
            expect(int(ref) in defined, f"step: #{i} references #{ref}, which is undefined")
    return len(entities)


@contextmanager
def _kernel_quiet(messenger):
    """Keep the kernel's own messages about a bad file off stdout."""
    printers = messenger.ChangePrinters()
    saved = [printers.Value(i) for i in range(1, printers.Length() + 1)]
    printers.Clear()
    try:
        yield
    finally:
        for printer in saved:
            printers.Append(printer)


def step_solid(data):
    """Reopen a STEP file with the CAD kernel and return the extents,
    volume and bounds, in millimetres, of the one closed, valid solid it
    has to hold."""
    try:
        from OCP.Bnd import Bnd_Box
        from OCP.BRep import BRep_Tool
        from OCP.BRepBndLib import BRepBndLib
        from OCP.BRepCheck import BRepCheck_Analyzer
        from OCP.BRepGProp import BRepGProp
        from OCP.GProp import GProp_GProps
        from OCP.IFSelect import IFSelect_RetDone
        from OCP.Message import Message
        from OCP.STEPControl import STEPControl_Reader
        from OCP.TColStd import TColStd_SequenceOfAsciiString
        from OCP.TopAbs import TopAbs_FACE, TopAbs_SHELL, TopAbs_SOLID
        from OCP.TopExp import TopExp_Explorer
    except ImportError as e:
        raise CheckFailed(f"step: the CAD kernel (OCP) is not importable here ({e}); run the checks in the image") from None

    def shapes(shape, kind):
        found, explorer = [], TopExp_Explorer(shape, kind)
        while explorer.More():
            found.append(explorer.Current())
            explorer.Next()
        return found

    with _kernel_quiet(Message.DefaultMessenger_s()):
        reader = STEPControl_Reader()
        status = reader.ReadStream("part.step", io.BytesIO(data))
        expect(status == IFSelect_RetDone, f"step: the CAD kernel cannot read it ({status})")
        # Read problems (a reference to nothing, a wrong type) are only reported,
        # and transferring past them is not safe: stop before that.
        expect(reader.WS().ModelCheckList(False).IsEmpty(True),
               "step: the CAD kernel's reader reports failures in the file (such as an undefined reference)")
        lengths, angles, solid_angles = (TColStd_SequenceOfAsciiString() for _ in range(3))
        reader.FileUnits(lengths, angles, solid_angles)
        units = {lengths.Value(i).ToCString().lower() for i in range(1, lengths.Length() + 1)}
        expect(units == {"millimetre"}, f"step: length unit is {', '.join(sorted(units)) or 'missing'}, expected millimetre")
        reader.SetSystemLengthUnit(1.0)
        roots = reader.NbRootsForTransfer()
        expect(roots >= 1 and reader.TransferRoots() == roots, f"step: the CAD kernel transferred no shape of {roots} roots")
        shape = reader.OneShape()
    expect(not shape.IsNull(), "step: the CAD kernel found no shape")
    solids = shapes(shape, TopAbs_SOLID)
    expect(len(solids) == 1, f"step: {len(solids)} solids, expected exactly one closed solid")
    solid = solids[0]
    expect(len(shapes(shape, TopAbs_FACE)) == len(shapes(solid, TopAbs_FACE)), "step: faces outside the solid")
    expect(all(BRep_Tool.IsClosed_s(s) for s in shapes(solid, TopAbs_SHELL)), "step: the solid's shell is not closed")
    expect(BRepCheck_Analyzer(shape).IsValid(), "step: the CAD kernel finds the solid invalid")
    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(solid, props)
    box = Bnd_Box()
    BRepBndLib.AddOptimal_s(solid, box, False, False)
    x0, y0, z0, x1, y1, z1 = box.Get()
    return (x1 - x0, y1 - y0, z1 - z0), props.Mass(), ((x0, y0, z0), (x1, y1, z1))


def _unfilter(kind, line, prior, bpp):
    out = bytearray(line)
    for i in range(len(out)):
        a = out[i - bpp] if i >= bpp else 0
        b = prior[i]
        c = prior[i - bpp] if i >= bpp else 0
        if kind == 1:
            pred = a
        elif kind == 2:
            pred = b
        elif kind == 3:
            pred = (a + b) // 2
        elif kind == 4:
            p = a + b - c
            pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
            pred = a if pa <= pb and pa <= pc else b if pb <= pc else c
        else:
            pred = 0
        out[i] = (out[i] + pred) % 256
    return bytes(out)


def png_pixels(data):
    """Width, height, bytes per pixel and unfiltered rows of an 8- or 16-bit
    PNG, after checking every chunk's CRC."""
    expect(data[:8] == b"\x89PNG\r\n\x1a\n", "png: no PNG signature")
    pos, kinds, idat, header = 8, [], b"", None
    while pos < len(data):
        expect(pos + 12 <= len(data), "png: truncated chunk")
        (length,) = struct.unpack_from(">I", data, pos)
        kind = data[pos + 4:pos + 8]
        payload = data[pos + 8:pos + 8 + length]
        expect(len(payload) == length and pos + 12 + length <= len(data), "png: truncated chunk")
        (crc,) = struct.unpack_from(">I", data, pos + 8 + length)
        expect(zlib.crc32(kind + payload) & 0xFFFFFFFF == crc, f"png: bad CRC in {kind!r}")
        kinds.append(kind)
        if kind == b"IHDR":
            header = struct.unpack_from(">IIBBBBB", payload)
        elif kind == b"IDAT":
            idat += payload
        pos += 12 + length
    expect(kinds[:1] == [b"IHDR"] and kinds[-1:] == [b"IEND"] and header, f"png: chunk order {kinds}")
    width, height, depth, colour, _, _, interlace = header or (0, 0, 0, 0, 0, 0, 0)
    channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(colour)
    expect(depth in (8, 16) and channels and interlace == 0,
           f"png: unexpected depth {depth} / colour type {colour} / interlace {interlace}")
    pixel_size = channels * depth // 8
    try:
        raw = zlib.decompress(idat)
    except zlib.error as e:
        raise CheckFailed(f"png: pixel data does not inflate ({e})") from None
    stride = width * pixel_size
    expect(len(raw) == height * (1 + stride), "png: pixel data does not match the header")
    rows, prior = [], bytes(stride)
    for y in range(height):
        kind = raw[y * (stride + 1)]
        expect(kind <= 4, f"png: unknown filter {kind}")
        prior = _unfilter(kind, raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)], prior, pixel_size)
        rows.append(prior)
    return width, height, pixel_size, rows


# -- geometry --------------------------------------------------------------


def point_bounds(pts):
    return (tuple(min(p[i] for p in pts) for i in range(3)), tuple(max(p[i] for p in pts) for i in range(3)))


def bounds(tris):
    return point_bounds([p for t in tris for p in t])


def solid_summary(what, tris):
    """Extents and volume of a triangle soup, after checking it is closed
    (every edge used once in each direction) and wound outward."""
    expect(tris, f"{what}: no triangles")
    directed = Counter()
    for t in tris:
        for i in range(3):
            directed[(t[i], t[(i + 1) % 3])] += 1
    open_edges = [e for e, n in directed.items() if n != 1 or directed[(e[1], e[0])] != 1]
    expect(not open_edges, f"{what}: not a closed, consistently wound surface ({len(open_edges)} bad edges)")
    volume = sum(
        a[0] * (b[1] * c[2] - b[2] * c[1]) - a[1] * (b[0] * c[2] - b[2] * c[0]) + a[2] * (b[0] * c[1] - b[1] * c[0])
        for a, b, c in tris
    ) / 6.0
    expect(volume > 0, f"{what}: the surface is wound inside out (volume {volume:.3f} mm3)")
    lo, hi = bounds(tris)
    return tuple(hi[i] - lo[i] for i in range(3)), volume


def close(a, b, tol):
    return len(a) == len(b) and all(abs(x - y) <= tol for x, y in zip(a, b, strict=True))


def expect_box(what, extents, volume=None):
    expect(close(extents, BOX, LENGTH_TOL),
           f"{what}: extents {tuple(round(v, 4) for v in extents)}, expected 10, 20, 3 mm")
    if volume is not None:
        expect(abs(volume - BOX_VOLUME) <= VOLUME_TOL, f"{what}: volume {volume:.4f} mm3, expected 600")


def expect_same_place(what, tris, step_bounds):
    got = bounds(tris)
    expect(all(close(a, b, LENGTH_TOL) for a, b in zip(got, step_bounds, strict=True)),
           f"{what}: bounds {got} differ from the STEP's {step_bounds}")


def _walk(node):
    yield node
    if isinstance(node, dict):
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def _number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def has_number(report, value, tol):
    return any(_number(n) and abs(n - value) <= tol for n in _walk(report))


def has_vector(report, value, tol):
    for n in _walk(report):
        vec = None
        if isinstance(n, list) and len(n) == 3 and all(_number(v) for v in n):
            vec = n
        elif isinstance(n, dict) and all(_number(n.get(k)) for k in "xyz"):
            vec = [n[k] for k in "xyz"]
        if vec is not None and close(vec, value, tol):
            return True
    return False


# -- the job protocol --------------------------------------------------------


def job_info(what, resp, status, operation, job=None):
    """A job answer: the expected HTTP status, a well-formed id (the job's
    own, once it has one) and the operation it was submitted with."""
    expect(resp.status == status, f"{what}: HTTP {resp.status}, expected {status}")
    info = resp.json(what)
    expect(isinstance(info, dict), f"{what}: answer is not a JSON object")
    expect(isinstance(info.get("id"), str) and JOB_ID.fullmatch(info["id"]), f"{what}: id {info.get('id')!r} is not 32 lowercase hex")
    expect(job is None or info["id"] == job, f"{what}: answered for another job")
    expect(info.get("state") in STATES, f"{what}: unknown state {info.get('state')!r}")
    expect(info.get("operation") == operation, f"{what}: operation {info.get('operation')!r}, expected {operation!r}")
    return info


def run_job(worker, operation, params, files, job_timeout, poll=0.25):
    """Submit one job, wait for it to leave running, and return its report
    and decoded output files."""
    payload = {"operation": operation, "params": params,
               "files": {name: base64.b64encode(data).decode("ascii") for name, data in files.items()}}
    info = job_info(f"{operation} submit", worker.post_json(f"{operation} submit", "/v1/jobs", payload), 202, operation)
    job = info["id"]
    deadline = time.monotonic() + job_timeout
    while info["state"] == "running":
        expect(time.monotonic() < deadline, f"{operation}: job still running after {job_timeout:g}s")
        time.sleep(poll)
        info = job_info(f"{operation} status", worker.request(f"{operation} status", "GET", f"/v1/jobs/{job}"), 200,
                        operation, job)
    expect(info["state"] == "succeeded", f"{operation}: job ended {info['state']} ({info.get('error', 'no error code')})")
    result = job_info(f"{operation} result", worker.request(f"{operation} result", "GET", f"/v1/jobs/{job}/result"), 200,
                      operation, job)
    expect(result["state"] == "succeeded", f"{operation} result: state {result['state']}")
    report, encoded = result.get("report"), result.get("files")
    expect(isinstance(report, dict), f"{operation} result: report is not a JSON object")
    expect(isinstance(encoded, dict), f"{operation} result: files is not a JSON object")
    outputs = {}
    for name, data in encoded.items():
        expect(FILE_NAME.fullmatch(name) and ".." not in name, f"{operation} result: unsafe file name {name!r}")
        expect(isinstance(data, str), f"{operation} result: {name} is not a base64 string")
        try:
            outputs[name] = base64.b64decode(data, validate=True)
        except (binascii.Error, ValueError):
            raise CheckFailed(f"{operation} result: {name} is not valid base64") from None
    return report, outputs


def one_file(what, outputs, suffixes):
    names = [n for n in outputs if n.lower().endswith(suffixes)]
    expect(len(names) == 1, f"{what}: expected one {'/'.join(suffixes)} file, got {sorted(outputs)}")
    return outputs[names[0]]


# -- the checks -------------------------------------------------------------


def wait_ready(worker, timeout):
    deadline = time.monotonic() + timeout
    last = "no answer"
    while time.monotonic() < deadline:
        try:
            resp = worker.request("startup", "GET", "/health")
            if resp.status == 200:
                return
            last = f"HTTP {resp.status}"
        except CheckFailed as e:
            last = str(e)
        time.sleep(0.25)
    raise CheckFailed(f"startup: worker not ready after {timeout:g}s ({last})")


def check_health(worker):
    resp = worker.request("health", "GET", "/health")
    expect(resp.status == 200, f"health: HTTP {resp.status}, expected 200")
    # The contract fixes the status, not the body; a body that says it is
    # JSON has to be JSON.
    if resp.content_type.startswith("application/json"):
        resp.json("health")
    return "200"


def check_missing_job(worker):
    resp = worker.request("missing-job", "GET", f"/v1/jobs/{'0' * 32}")
    expect(resp.status == 404, f"missing-job: HTTP {resp.status} for a job that never existed, expected 404")
    body = resp.json("missing-job")
    expect(isinstance(body, dict) and isinstance(body.get("error"), str) and body["error"],
           "missing-job: 404 without an error code")
    return f"404 {body['error']}"


def check_cad_export(worker, job_timeout):
    _, outputs = run_job(worker, "cad_export", CAD_PARAMS, {}, job_timeout)
    step = one_file("cad_export", outputs, (".step", ".stp"))
    step_references(step)
    extents, volume, (lo, hi) = step_solid(step)
    expect_box("step", extents, volume)
    stl = stl_triangles(one_file("cad_export", outputs, (".stl",)))
    extents, volume = solid_summary("stl", stl)
    expect_box("stl", extents, volume)
    expect_same_place("stl", stl, (lo, hi))
    unit, threemf = threemf_triangles(one_file("cad_export", outputs, (".3mf",)))
    expect(unit == "millimeter", f"3mf: unit {unit!r}, expected millimeter")
    extents, volume = solid_summary("3mf", threemf)
    expect_box("3mf", extents, volume)
    expect_same_place("3mf", threemf, (lo, hi))
    return f"STEP, STL and 3MF of one 10 x 20 x 3 mm, 600 mm3 box ({len(stl)} STL triangles)"


def check_mesh_inspect(worker, job_timeout):
    report, _ = run_job(worker, "geometry_inspect", {}, {"box.stl": box_stl()}, job_timeout)
    expect(has_number(report, BOX_VOLUME, VOLUME_TOL), "mesh report: no volume of 600 mm3 anywhere")
    expect(has_vector(report, BOX, LENGTH_TOL), "mesh report: no extents 10, 20, 3 mm anywhere")
    flags = [v for n in _walk(report) if isinstance(n, dict) for k, v in n.items()
             if "watertight" in str(k).lower() and isinstance(v, bool)]
    expect(all(flags), "mesh report: the closed box is reported not watertight")
    return "volume 600 mm3 and extents 10, 20, 3 mm"


def check_blender_render(worker, job_timeout):
    _, outputs = run_job(worker, "blender_render", RENDER_PARAMS, {}, job_timeout)
    width, height, pixel_size, rows = png_pixels(one_file("blender_render", outputs, (".png",)))
    expect(max(width, height) == RESOLUTION, f"png: {width}x{height}, expected {RESOLUTION} px on the long side")
    pixels = Counter(row[i:i + pixel_size] for row in rows for i in range(0, len(row), pixel_size))
    _, background = pixels.most_common(1)[0]
    drawn = width * height - background
    expect(drawn >= 0.01 * width * height, f"png: blank ({drawn} of {width * height} pixels differ from the background)")
    return f"{width}x{height}, {drawn} pixels drawn"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("url")
    ap.add_argument("--startup-timeout", type=float, default=60.0)
    ap.add_argument("--timeout", type=float, default=60.0, help="seconds for each HTTP request")
    ap.add_argument("--job-timeout", type=float, default=600.0, help="seconds for each job to finish")
    args = ap.parse_args(argv)
    worker = Worker(args.url, timeout=args.timeout)
    steps = (
        ("startup", lambda: wait_ready(worker, args.startup_timeout)),
        ("health", lambda: check_health(worker)),
        ("missing-job", lambda: check_missing_job(worker)),
        ("cad-export", lambda: check_cad_export(worker, args.job_timeout)),
        ("mesh-inspect", lambda: check_mesh_inspect(worker, args.job_timeout)),
        ("blender-render", lambda: check_blender_render(worker, args.job_timeout)),
    )
    assert tuple(name for name, _ in steps) == CHECK_NAMES
    for name, step in steps:
        try:
            detail = step()
        except CheckFailed as e:
            print(f"FAIL  {name}: {e}", flush=True)
            return 1
        print(f"ok    {name}{f' ({detail})' if detail else ''}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
