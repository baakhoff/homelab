"""A stand-in for the v0.4.6 worker on loopback, for testing worker_checks.py.

It answers the worker's routes with the worker's shapes (crates/forma-server/
src/main.rs at v0.4.6), and can be told to get one thing wrong at a time, so
each check can be shown to fail when it should. The geometry is a plain box
with the plate's outline: enough for the file formats, which carry no holes
the checks look at.
"""

from __future__ import annotations

import base64
import io
import json
import struct
import threading
import time
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import worker_checks as wc

BODY_LIMIT = 16 * 1024 * 1024

SPEC_PIPE = "Forma-Pipe (Z-up, watertight, default m; scalars persist):\nbox(sx,sy,sz) cyl(r,h,segs=32)\n"
SPEC_COMPACT = "Forma-DSL (Z-up, default meters, watertight 3D line DSL; last modified part exports):\n"
SPEC_GBNF = "# Formal GBNF\nroot       ::= ws-nl (stmt (nl stmt)*)? ws-nl\n"
SPEC_DEFORM = "Forma-Pipe // Deform & Solidify:\n"

UNIT_SCALE = {"m": 0.001, "mm": 1.0}
THREEMF_NAME = {"m": "meter", "mm": "millimeter"}


def box_triangles(lo, hi):
    """Twelve triangles of an axis-aligned box."""
    (x0, y0, z0), (x1, y1, z1) = lo, hi
    v = [
        (x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
        (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1),
    ]
    faces = [
        (0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
        (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7),
    ]
    return [tuple(v[i] for i in f) for f in faces]


def stl_bytes(tris, count=None):
    out = bytearray(b"forma-core 0.4 binary STL".ljust(80, b"\0"))
    out += struct.pack("<I", len(tris) if count is None else count)
    for a, b, c in tris:
        out += struct.pack("<3f", 0.0, 0.0, 0.0)
        for p in (a, b, c):
            out += struct.pack("<3f", *p)
        out += b"\0\0"
    return bytes(out)


def stl_triangles(data):
    (n,) = struct.unpack_from("<I", data, 80)
    tris = []
    for i in range(n):
        vals = struct.unpack_from("<12f", data, 84 + 50 * i)
        tris.append((vals[3:6], vals[6:9], vals[9:12]))
    return tris


def threemf_bytes(tris, unit_name):
    verts, index, faces = [], {}, []
    for tri in tris:
        ids = []
        for p in tri:
            if p not in index:
                index[p] = len(verts)
                verts.append(p)
            ids.append(index[p])
        faces.append(ids)
    model = [
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="{unit_name}" xml:lang="en-US" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
        '<resources><object id="1" type="model"><mesh><vertices>'
    ]
    model += [f'<vertex x="{x:.6f}" y="{y:.6f}" z="{z:.6f}"/>' for x, y, z in verts]
    model.append("</vertices><triangles>")
    model += [f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in faces]
    model.append('</triangles></mesh></object></resources><build><item objectid="1"/></build></model>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("_rels/.rels", "<Relationships/>")
        z.writestr("3D/3dmodel.model", "".join(model))
    return buf.getvalue()


def png_bytes(width, height, bad_crc=False):
    def chunk(kind, data, crc_delta=0):
        crc = (zlib.crc32(kind + data) + crc_delta) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", crc)

    raw = b"".join(b"\0" + b"\x80" * (width * 3) for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw), 1 if bad_crc else 0)
        + chunk(b"IEND", b"")
    )


def plate_invariants(unit, faults):
    k = UNIT_SCALE[unit]
    if "metres" in faults:
        k = 0.001
    inv = {
        "verts": 400, "edges": 600, "faces": 210, "tris": 420, "euler": -10,
        "genus": 5 if "genus" in faults else wc.PLATE_HOLES,
        "watertight": "not-watertight" not in faults,
        "consistent_winding": True, "non_manifold_edges": 0, "non_manifold_verts": 0,
        "boundary_edges": 0, "degenerate_faces": 0, "nan_verts": 0, "components": 1,
        "signed_volume": 0.0, "volume": 0.0, "surface_area": 0.0,
        "bbox_min": [c * k for c in wc.PLATE_MIN],
        "bbox_max": [(lo + s) * k for lo, s in zip(wc.PLATE_MIN, wc.PLATE_SIZE)],
        "size": [s * k for s in wc.PLATE_SIZE],
        "tags": {},
    }
    volume = 7200.0 if "volume" in faults else wc.PLATE_VOLUME
    inv["volume"] = inv["signed_volume"] = volume * k ** 3
    return inv


def plate_box(unit):
    k = UNIT_SCALE[unit]
    lo = tuple(c * k for c in wc.PLATE_MIN)
    hi = tuple((c + s) * k for c, s in zip(wc.PLATE_MIN, wc.PLATE_SIZE))
    return box_triangles(lo, hi)


class FakeWorker:
    """forma-server's routes on 127.0.0.1, with optional faults."""

    def __init__(self, faults=(), version="0.4.6", workers=1, delay=0.0, ready_after=0.0):
        self.faults = set(faults)
        self.version = version
        self.workers = workers
        self.delay = delay
        self.ready_at = time.monotonic() + ready_after
        self.requests = []
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self):
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                pass

            def _send(self, status, body, content_type, headers=None):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)
                self.close_connection = True

            def _json(self, status, value):
                self._send(status, json.dumps(value).encode(), "application/json; charset=utf-8")

            def _text(self, body):
                self._send(200, body.encode(), "text/plain; charset=utf-8")

            def _gate(self):
                fake.requests.append((self.command, self.path))
                if fake.delay:
                    time.sleep(fake.delay)
                if time.monotonic() < fake.ready_at:
                    self.close_connection = True
                    self.connection.close()
                    return False
                return True

            def do_GET(self):
                if not self._gate():
                    return
                path, _, query = self.path.partition("?")
                if path == "/health":
                    version = "0.4.5" if "version" in fake.faults else fake.version
                    workers = fake.workers + 3 if "workers" in fake.faults else fake.workers
                    return self._json(200, {"status": "ok", "version": version, "workers": workers})
                if path == "/spec":
                    if "spec" in fake.faults:
                        return self._text("hello")
                    if query.startswith("topic="):
                        topic = query[len("topic="):]
                        if topic == "deform":
                            return self._text(SPEC_DEFORM)
                        if "topic-ok" in fake.faults:
                            return self._text("anything")
                        return self._json(400, {"ok": False, "error": f"unknown topic '{topic}'"})
                    if query == "gbnf=1":
                        return self._text(SPEC_GBNF)
                    if query == "dialect=compact":
                        return self._text(SPEC_COMPACT)
                    return self._text(SPEC_PIPE)
                return self._json(404, {"ok": False, "error": f"unknown route GET {self.path}"})

            def do_POST(self):
                if not self._gate():
                    return
                length = int(self.headers.get("Content-Length", "0"))
                if length > BODY_LIMIT and "no-body-limit" not in fake.faults:
                    return self._json(413, {"error": f"payload exceeds {BODY_LIMIT} bytes"})
                if length > BODY_LIMIT:
                    return self._json(200, {"ok": True})
                body = self.rfile.read(length)
                try:
                    req = json.loads(body)
                except ValueError:
                    if "invalid-json-200" in fake.faults:
                        return self._json(200, {"ok": True})
                    return self._json(400, {"ok": False, "error": "invalid JSON: expected value"})
                if self.path == "/v1/eval":
                    return self._eval(req)
                if self.path == "/v1/process":
                    return self._process(req)
                return self._json(404, {"ok": False, "error": f"unknown route POST {self.path}"})

            def _mesh_reply(self, fmt, tris, unit, size, watertight=True):
                headers = {"X-Forma-Watertight": "true" if watertight else "false", "X-Forma-Exec-Ms": "1.00"}
                if fmt == "png":
                    if "png-size" in fake.faults:
                        size = 128
                    return self._send(200, png_bytes(size, size, "png-crc" in fake.faults), "image/png", headers)
                if fmt == "3mf":
                    name = "meter" if "3mf-unit" in fake.faults else THREEMF_NAME[unit]
                    if "3mf-size" in fake.faults:
                        tris = [tuple(tuple(c * 2 for c in p) for p in t) for t in tris]
                    return self._send(200, threemf_bytes(tris, name), "model/3mf", headers)
                if fmt == "stl":
                    count = len(tris) + 1 if "stl-length" in fake.faults else None
                    return self._send(200, stl_bytes(tris, count), "model/stl", headers)
                return self._json(400, {"ok": False, "error": f"unsupported export extension '.{fmt}'"})

            def _eval(self, req):
                code = req.get("code")
                if not isinstance(code, str):
                    return self._json(400, {"ok": False, "error": "missing 'code' string"})
                unit = req.get("unit", "m")
                if unit not in UNIT_SCALE:
                    return self._json(400, {"ok": False, "error": f"unknown unit '{unit}'"})
                fmt = req.get("format", "json")
                if code.count("(") != code.count(")"):
                    if "syntax-200" in fake.faults:
                        return self._json(200, {"ok": True, "parts": {}})
                    return self._json(422, {"ok": False, "error": "line 1: expected ')'"})
                if code == wc.PLATE_CODE:
                    inv = plate_invariants(unit, fake.faults)
                    if fmt == "json":
                        return self._json(200, {"ok": True, "elapsed_ms": 1.0, "text": "ok", "parts": {"plate": inv},
                                                "diff": "", "warnings": []})
                    return self._mesh_reply(fmt, plate_box(unit), unit, req.get("size", 512), inv["watertight"])
                if code.startswith("item = load(") and fmt == "json":
                    if "import-broken" in fake.faults:
                        return self._json(422, {"ok": False, "error": "import failed"})
                    data = base64.b64decode(req["assets"]["plate.stl"])
                    pts = [p for t in stl_triangles(data) for p in t]
                    lo = [min(p[i] for p in pts) for i in range(3)]
                    hi = [max(p[i] for p in pts) for i in range(3)]
                    inv = plate_invariants("mm", set())
                    inv.update(bbox_min=lo, bbox_max=hi, size=[h - l for l, h in zip(lo, hi)])
                    return self._json(200, {"ok": True, "elapsed_ms": 1.0, "text": "ok", "parts": {"item": inv},
                                            "diff": "", "warnings": []})
                return self._json(422, {"ok": False, "error": "unexpected script in fake"})

            def _process(self, req):
                if "asset_base64" not in req:
                    return self._json(400, {"ok": False, "error": "missing 'asset_base64'"})
                tris = stl_triangles(base64.b64decode(req["asset_base64"]))
                if req.get("center_z0") and "process-center" not in fake.faults:
                    pts = [p for t in tris for p in t]
                    lo = [min(p[i] for p in pts) for i in range(3)]
                    hi = [max(p[i] for p in pts) for i in range(3)]
                    shift = (-(lo[0] + hi[0]) / 2, -(lo[1] + hi[1]) / 2, -lo[2])
                    tris = [tuple(tuple(c + d for c, d in zip(p, shift)) for p in t) for t in tris]
                return self._mesh_reply(req.get("output_format", "glb"), tris, req.get("unit", "m"), req.get("size", 512))

        return Handler
