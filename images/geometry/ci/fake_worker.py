"""A stand-in geometry worker on loopback, for testing worker_checks.py.

It keeps the job protocol of contract v1 for the three operations the
checks use and answers with real files for the contract's minimal
examples: a 10 x 20 x 3 mm box as STEP, STL and 3MF, a report on an
uploaded STL, and a 128 px PNG. Each fault makes it get exactly one thing
wrong, so a test can show the check that exists for it notices.
"""

from __future__ import annotations

import base64
import http.server
import io
import json
import re
import struct
import threading
import time
import uuid
import zipfile
import zlib

FAULTS = frozenset({
    "health-500", "health-not-json", "missing-200", "missing-no-error", "accepted-200",
    "id-format", "operation-echo", "job-failed", "bad-base64", "bad-name", "no-step",
    "step-header", "step-inch", "step-faces", "step-size", "stl-size", "stl-open",
    "stl-flipped", "stl-moved", "3mf-unit", "3mf-size", "3mf-crc", "mesh-volume",
    "mesh-size", "mesh-not-watertight", "mesh-report-list", "no-png", "png-size",
    "png-crc", "png-blank", "stuck",
})
OPERATIONS = ("cad_export", "geometry_inspect", "blender_render")


# -- files ----------------------------------------------------------------


def box_triangles(lo, hi):
    """The 12 triangles of an axis-aligned box, wound outward."""
    def c(i, j, k):
        return (hi[0] if i else lo[0], hi[1] if j else lo[1], hi[2] if k else lo[2])

    faces = [
        ((0, 0, 0), (0, 1, 0), (1, 1, 0), (1, 0, 0)),
        ((0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1)),
        ((0, 0, 0), (1, 0, 0), (1, 0, 1), (0, 0, 1)),
        ((0, 1, 0), (0, 1, 1), (1, 1, 1), (1, 1, 0)),
        ((0, 0, 0), (0, 0, 1), (0, 1, 1), (0, 1, 0)),
        ((1, 0, 0), (1, 1, 0), (1, 1, 1), (1, 0, 1)),
    ]
    tris = []
    for a, b, cc, d in faces:
        tris += [(c(*a), c(*b), c(*cc)), (c(*a), c(*cc), c(*d))]
    return tris


def stl_bytes(tris):
    out = bytearray(b"fixture".ljust(80, b" "))
    out += struct.pack("<I", len(tris))
    for t in tris:
        out += struct.pack("<12fH", 0, 0, 0, *t[0], *t[1], *t[2], 0)
    return bytes(out)


def read_stl(data):
    (count,) = struct.unpack_from("<I", data, 80)
    tris = []
    for i in range(count):
        v = struct.unpack_from("<12f", data, 84 + 50 * i)
        tris.append((v[3:6], v[6:9], v[9:12]))
    return tris


def threemf_bytes(tris, unit, item_transform=None, component=False, bad_index=False, corrupt=False):
    index, verts, faces = {}, [], []
    for t in tris:
        face = []
        for v in t:
            if v not in index:
                index[v] = len(verts)
                verts.append(v)
            face.append(index[v])
        faces.append(face)
    if bad_index:
        faces[-1][2] = len(verts) + 5
    unit_attr = f' unit="{unit}"' if unit else ""
    vx = "".join(f'<vertex x="{x!r}" y="{y!r}" z="{z!r}"/>' for x, y, z in verts)
    tx = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in faces)
    objects = f'<object id="1" type="model"><mesh><vertices>{vx}</vertices><triangles>{tx}</triangles></mesh></object>'
    item_id = 1
    if component:
        objects += ('<object id="2" type="model"><components>'
                    '<component objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>')
        item_id = 2
    transform = f' transform="{" ".join(str(v) for v in item_transform)}"' if item_transform else ""
    model = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<model{unit_attr} xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
        f"<resources>{objects}</resources>"
        f'<build><item objectid="{item_id}"{transform}/></build></model>'
    ).encode()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        z.writestr("3D/3dmodel.model", model)
    data = buf.getvalue()
    if corrupt:
        # Same length, different bytes: the member's CRC no longer matches.
        data = data.replace(b'xml:lang="en-US"', b'xml:lang="en-GB"', 1)
    return data


def step_text(lo, hi, unit="mm", faces=6, header=True):
    corners = sorted({v for t in box_triangles(lo, hi) for v in t})
    lines = []
    if header:
        lines.append("ISO-10303-21;")
    lines += [
        "HEADER;",
        "FILE_DESCRIPTION(('fixture; a box'),'2;1');",
        "FILE_NAME('part.step','2026-01-01T00:00:00',(''),(''),'','','');",
        "FILE_SCHEMA(('AUTOMOTIVE_DESIGN { 1 0 10303 214 1 1 1 1 }'));",
        "ENDSEC;",
        "DATA;",
    ]
    for i, (x, y, z) in enumerate(corners, start=1):
        lines.append(f"#{i} = CARTESIAN_POINT('',({x!r},{y!r},{z!r}));")
    for i in range(1, len(corners) + 1):
        lines.append(f"#{100 + i} = VERTEX_POINT('',#{i});")
    for i in range(faces):
        lines.append(f"#{200 + i} = ADVANCED_FACE('',(#300),#301,.T.);")
    # A placement point well away from the box, which is not a vertex.
    lines.append("#300 = CARTESIAN_POINT('',(1.E+02,1.E+02,1.E+02));")
    if unit == "mm":
        lines.append("#400 = ( LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.) );")
    else:
        lines.append("#400 = ( CONVERSION_BASED_UNIT('INCH',#401)\n LENGTH_UNIT() NAMED_UNIT(#402) );")
    lines.append("#403 = ( NAMED_UNIT(*) PLANE_ANGLE_UNIT() SI_UNIT($,.RADIAN.) );")
    lines += ["ENDSEC;", "END-ISO-10303-21;"]
    return ("\n".join(lines) + "\n").encode()


def pattern_rows(width, height):
    """RGBA rows: a varied rectangle in the middle on a transparent ground."""
    rows = []
    for y in range(height):
        row = bytearray()
        for x in range(width):
            inside = width // 4 <= x < 3 * width // 4 and height // 4 <= y < 3 * height // 4
            row += bytes(((x * 7) % 256, (y * 11) % 256, ((x + y) * 5) % 256, 255)) if inside else bytes(4)
        rows.append(bytes(row))
    return rows


def _paeth(a, b, c):
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    return a if pa <= pb and pa <= pc else b if pb <= pc else c


def _filter(kind, row, prior, bpp=4):
    out = bytearray()
    for i, x in enumerate(row):
        a = row[i - bpp] if i >= bpp else 0
        b = prior[i]
        c = prior[i - bpp] if i >= bpp else 0
        pred = (0, a, b, (a + b) // 2, _paeth(a, b, c))[kind]
        out.append((x - pred) % 256)
    return bytes(out)


def png_bytes(width, height, filter_type=0, rows=None, depth=8):
    """An RGBA PNG; at depth 16 each byte of `rows` becomes a 16-bit sample."""
    rows = rows if rows is not None else pattern_rows(width, height)
    if depth == 16:
        rows = [bytes(b for v in row for b in (v, v)) for row in rows]
    pixel_size = 4 * depth // 8
    raw, prior = bytearray(), bytes(width * pixel_size)
    for row in rows:
        raw += bytes((filter_type,)) + _filter(filter_type, row, prior, pixel_size)
        prior = row

    def chunk(kind, payload):
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, depth, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw)))
            + chunk(b"IEND", b""))


# -- the worker -------------------------------------------------------------


def _b64(data):
    return base64.b64encode(data).decode("ascii")


class FakeWorker:
    def __init__(self, faults=(), ready_after=0.0, running_polls=1, plain_health=False):
        unknown = set(faults) - FAULTS
        if unknown:
            raise ValueError(f"unknown faults {sorted(unknown)}")
        self.faults = set(faults)
        self.ready_at = time.monotonic() + ready_after
        self.running_polls = running_polls
        self.plain_health = plain_health
        self.jobs = {}
        self.operations, self.params, self.inputs = [], {}, {}
        self.polls = 0
        self.lock = threading.Lock()

    def __enter__(self):
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def send(self, status, payload, content_type="application/json"):
                body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                fake.get(self)

            def do_POST(self):
                fake.post(self)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    # -- routes

    def get(self, h):
        if h.path == "/health":
            if time.monotonic() < self.ready_at:
                return h.send(503, {"error": "starting"})
            if "health-500" in self.faults:
                return h.send(500, {"error": "internal"})
            if "health-not-json" in self.faults:
                return h.send(200, b"ok")
            if self.plain_health:
                return h.send(200, b"ok", content_type="text/plain")
            return h.send(200, {"status": "ok"})
        m = re.fullmatch(r"/v1/jobs/([0-9a-fA-F]{32})(/result)?", h.path)
        job = self.jobs.get(m.group(1)) if m else None
        if job is None:
            if "missing-200" in self.faults:
                return h.send(200, {"id": "0" * 32, "state": "running", "operation": "cad_export"})
            if "missing-no-error" in self.faults:
                return h.send(404, {})
            return h.send(404, {"error": "not_found"})
        with self.lock:
            if not m.group(2):
                self.polls += 1
                job["polls"] += 1
                if job["polls"] >= self.running_polls and "stuck" not in self.faults:
                    job["state"] = job["final"]
        info = {"id": job["id"], "state": job["state"], "operation": job["echo"]}
        if job["state"] == "failed":
            info["error"] = "engine_error"
        if m.group(2):
            if job["state"] != "succeeded":
                return h.send(409, {"error": "not_finished", **info})
            return h.send(200, {**info, "report": job["report"], "files": job["files"]})
        return h.send(200, info)

    def post(self, h):
        if h.path != "/v1/jobs":
            return h.send(404, {"error": "not_found"})
        try:
            req = json.loads(h.rfile.read(int(h.headers.get("Content-Length", "0"))))
            op, params, files = req["operation"], req["params"], req["files"]
            assert op in OPERATIONS and isinstance(params, dict) and isinstance(files, dict)
            inputs = {name: base64.b64decode(data, validate=True) for name, data in files.items()}
        except (ValueError, KeyError, TypeError, AssertionError):
            return h.send(400, {"error": "invalid_request"})
        self.operations.append(op)
        self.params[op], self.inputs[op] = params, inputs
        report, outputs = getattr(self, op.replace("geometry_", "mesh_"))(inputs)
        files = {name: _b64(data) for name, data in outputs.items()}
        if "bad-base64" in self.faults:
            files[next(iter(files))] = "not base64!"
        if "bad-name" in self.faults:
            files["../" + next(iter(files))] = files.pop(next(iter(files)))
        job_id = uuid.uuid4().hex.upper() if "id-format" in self.faults else uuid.uuid4().hex
        job = {
            "id": job_id, "state": "running", "polls": 0, "report": report, "files": files,
            "echo": "other" if "operation-echo" in self.faults else op,
            "final": "failed" if "job-failed" in self.faults else "succeeded",
        }
        self.jobs[job_id.lower() if "id-format" not in self.faults else job_id] = job
        status = 200 if "accepted-200" in self.faults else 202
        return h.send(status, {"id": job_id, "state": "running", "operation": job["echo"]})

    # -- operations

    def cad_export(self, inputs):
        lo, hi = (-5.0, -10.0, -1.5), (5.0, 10.0, 1.5)
        tall = (5.0, 10.0, 2.5)
        f = self.faults
        step = step_text(lo, tall if "step-size" in f else hi, unit="inch" if "step-inch" in f else "mm",
                         faces=5 if "step-faces" in f else 6, header="step-header" not in f)
        tris = box_triangles(lo, tall if "stl-size" in f else hi)
        if "stl-open" in f:
            tris = tris[:-1]
        if "stl-flipped" in f:
            tris = [(a, c, b) for a, b, c in tris]
        if "stl-moved" in f:
            tris = [tuple((x + 1.0, y, z) for x, y, z in t) for t in tris]
        threemf = threemf_bytes(box_triangles(lo, tall if "3mf-size" in f else hi),
                                "inch" if "3mf-unit" in f else "millimeter", corrupt="3mf-crc" in f)
        files = {"part.stl": stl_bytes(tris), "part.3mf": threemf,
                 "part.json": json.dumps({"recipe": [{"op": "box", "size": [10, 20, 3]}]}).encode()}
        if "no-step" not in f:
            files = {"part.step": step, **files}
        return {"formats": ["step", "stl", "3mf"], "bodies": 1}, files

    def mesh_inspect(self, inputs):
        (name, data), = inputs.items()
        tris = read_stl(data)
        lo = [min(v[i] for t in tris for v in t) for i in range(3)]
        hi = [max(v[i] for t in tris for v in t) for i in range(3)]
        volume = sum(
            a[0] * (b[1] * c[2] - b[2] * c[1]) - a[1] * (b[0] * c[2] - b[2] * c[0]) + a[2] * (b[0] * c[1] - b[1] * c[0])
            for a, b, c in tris
        ) / 6.0
        size = [hi[i] - lo[i] for i in range(3)]
        if "mesh-volume" in self.faults:
            volume /= 1000.0
        if "mesh-size" in self.faults:
            size, hi = [size[1], size[0], size[2]], [hi[1], hi[0], hi[2]]
        item = {"name": name, "triangles": len(tris), "bounds": {"min": lo, "max": hi},
                "size": size, "volume": volume, "watertight": "mesh-not-watertight" not in self.faults}
        report = [item] if "mesh-report-list" in self.faults else {"files": [item], "units": "mm"}
        return report, {}

    def blender_render(self, inputs):
        f = self.faults
        side = 64 if "png-size" in f else 128
        rows = [bytes((40, 40, 40, 255)) * side] * side if "png-blank" in f else None
        png = png_bytes(side, side, filter_type=4, rows=rows)
        if "png-crc" in f:
            png = png[:-5] + bytes((png[-5] ^ 0xFF,)) + png[-4:]
        files = {} if "no-png" in f else {"render.png": png}
        return {"resolution": [side, side], "samples": 1, "engine": "CYCLES", "device": "CPU"}, files
