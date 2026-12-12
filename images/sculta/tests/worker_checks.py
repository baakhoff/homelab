#!/usr/bin/env python3
"""HTTP checks for Sculta's worker, forma-server, as released in v0.4.6.

Runs against any worker that answers HTTP, using only the standard library:

    python3 worker_checks.py http://127.0.0.1:8080 --version 0.4.6

CI runs it against the image it just built (.github/workflows/
sculta-image.yml); the owner can run it against the cluster's worker through
`kubectl port-forward` (clusters/lab/sculta/README.md). It sends one known
part, a 60 x 40 x 3 mm plate with six 5 mm holes, and checks what comes back
against what that part has to be: its invariants, its size in millimetres in
every format, a well-formed PNG, 3MF and STL, the STL read back in, and the
errors for bad input.

The wire format is v0.4.6's, read from crates/forma-server/src/main.rs at
that tag: routes /health, /spec, /v1/eval, /v1/process, the unit defaulting
to metres, X-Forma-* headers, a 16 MiB body limit. A new upstream version
means reading that file again before trusting these checks.
"""

from __future__ import annotations

import argparse
import base64
import http.client
import io
import json
import math
import struct
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
import zlib

# The part: a 60 x 40 x 3 mm plate, centred on the origin as box() is, with
# six holes of radius 2.5 cut right through it. 64 segments, so the expected
# volume can be worked out exactly: cyl() puts its vertices on the circle.
PLATE_CODE = (
    "plate = box(60, 40, 3) | cut(cyl(2.5, 5, segs=64), at=[(-20, -10, 0), (0, -10, 0),"
    " (20, -10, 0), (-20, 10, 0), (0, 10, 0), (20, 10, 0)])\n"
)
PLATE_SIZE = (60.0, 40.0, 3.0)
PLATE_MIN = (-30.0, -20.0, -1.5)
PLATE_HOLES = 6
PLATE_VOLUME = 60 * 40 * 3 - PLATE_HOLES * 3 * (64 / 2 * 2.5**2 * math.sin(2 * math.pi / 64))

BODY_LIMIT = 16 * 1024 * 1024
PNG_SIZE = 256

CHECK_NAMES = (
    "startup",
    "health",
    "spec",
    "plate-json",
    "png",
    "3mf",
    "stl",
    "inspect-import",
    "process-import",
    "malformed",
    "body-limit",
)


class CheckFailed(AssertionError):
    """A check saw something the worker should not have answered."""


def expect(condition, message):
    if not condition:
        raise CheckFailed(message)


class Response:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = {k.lower(): v for k, v in headers}
        self.body = body

    @property
    def content_type(self):
        return self.headers.get("content-type", "")

    def json(self, what):
        expect(self.content_type.startswith("application/json"), f"{what}: content type {self.content_type!r}, not JSON")
        try:
            return json.loads(self.body)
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
            return Response(resp.status, resp.getheaders(), resp.read())
        except (OSError, http.client.HTTPException) as e:
            raise CheckFailed(f"{what}: {method} {path} failed: {type(e).__name__}: {e}") from None
        finally:
            conn.close()

    def post_json(self, what, path, payload):
        return self.request(what, "POST", path, json.dumps(payload).encode())


# -- parsers -------------------------------------------------------------


def png_size(data):
    """Width and height of a PNG, after checking every chunk's CRC and that
    the pixel data inflates to exactly what the header promises."""
    expect(data[:8] == b"\x89PNG\r\n\x1a\n", "png: no PNG signature")
    pos, chunks, idat = 8, [], b""
    while pos < len(data):
        expect(pos + 12 <= len(data), "png: truncated chunk")
        (length,) = struct.unpack_from(">I", data, pos)
        kind = data[pos + 4 : pos + 8]
        payload = data[pos + 8 : pos + 8 + length]
        expect(len(payload) == length and pos + 12 + length <= len(data), "png: truncated chunk")
        (crc,) = struct.unpack_from(">I", data, pos + 8 + length)
        expect(zlib.crc32(kind + payload) & 0xFFFFFFFF == crc, f"png: bad CRC in {kind!r}")
        chunks.append(kind)
        if kind == b"IHDR":
            width, height, depth, colour = struct.unpack_from(">IIBB", payload)
        if kind == b"IDAT":
            idat += payload
        pos += 12 + length
    expect(chunks[:1] == [b"IHDR"] and chunks[-1:] == [b"IEND"], f"png: chunk order {chunks}")
    channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(colour)
    expect(depth == 8 and channels, f"png: unexpected depth {depth} / colour type {colour}")
    try:
        raw = zlib.decompress(idat)
    except zlib.error as e:
        raise CheckFailed(f"png: pixel data does not inflate ({e})") from None
    expect(len(raw) == height * (1 + width * channels), "png: pixel data does not match the header")
    return width, height


def stl_vertices(data):
    """The vertices of a binary STL, after checking its length is exactly
    the 84-byte header plus 50 bytes per triangle the header counts."""
    expect(len(data) >= 84, f"stl: length {len(data)} is shorter than the header")
    (count,) = struct.unpack_from("<I", data, 80)
    expect(count > 0, "stl: no triangles")
    expect(len(data) == 84 + 50 * count, f"stl: length {len(data)} does not match {count} triangles")
    verts = []
    for i in range(count):
        vals = struct.unpack_from("<12f", data, 84 + 50 * i)
        verts += [vals[3:6], vals[6:9], vals[9:12]]
    return verts


def threemf_mesh(data):
    """The model unit and the vertices of a 3MF package's model."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            expect(z.testzip() is None, "3mf: a member fails its CRC")
            model = z.read("3D/3dmodel.model")
    except (zipfile.BadZipFile, KeyError) as e:
        raise CheckFailed(f"3mf: not a 3MF package ({e})") from None
    try:
        root = ET.fromstring(model)
        ns = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
        verts = [tuple(float(v.get(a, "")) for a in "xyz") for v in root.iterfind(".//m:vertex", ns)]
        tris = [tuple(int(t.get(a, "")) for a in ("v1", "v2", "v3")) for t in root.iterfind(".//m:triangle", ns)]
    except (ET.ParseError, ValueError) as e:
        raise CheckFailed(f"3mf: model does not parse ({e})") from None
    expect(verts and tris, "3mf: no mesh")
    expect(all(0 <= i < len(verts) for t in tris for i in t), "3mf: a triangle names a vertex that does not exist")
    return root.get("unit"), verts


def bounds(verts):
    return (
        tuple(min(v[i] for v in verts) for i in range(3)),
        tuple(max(v[i] for v in verts) for i in range(3)),
    )


def expect_bounds(what, verts, lo, hi, tol):
    got_lo, got_hi = bounds(verts)
    ok = all(abs(a - b) <= tol for a, b in zip(got_lo + got_hi, tuple(lo) + tuple(hi)))
    expect(ok, f"{what}: bounds {got_lo}..{got_hi}, expected {tuple(lo)}..{tuple(hi)}")


def plate_hi(lo=PLATE_MIN):
    return tuple(a + s for a, s in zip(lo, PLATE_SIZE))


def expect_plate_invariants(what, inv, tol):
    expect(inv.get("watertight") is True, f"{what}: not watertight")
    for key in ("non_manifold_edges", "boundary_edges", "nan_verts"):
        expect(inv.get(key) == 0, f"{what}: {key} = {inv.get(key)}")
    expect(inv.get("components") == 1, f"{what}: {inv.get('components')} components, expected 1")
    expect(inv.get("genus") == PLATE_HOLES, f"{what}: genus {inv.get('genus')}, expected {PLATE_HOLES} (one per hole)")
    size = inv.get("size") or []
    expect(
        len(size) == 3 and all(abs(a - b) <= tol for a, b in zip(size, PLATE_SIZE)),
        f"{what}: size {size}, expected {list(PLATE_SIZE)} mm",
    )
    volume = inv.get("volume")
    expect(
        isinstance(volume, (int, float)) and abs(volume - PLATE_VOLUME) <= 0.05,
        f"{what}: volume {volume}, expected {PLATE_VOLUME:.3f} mm3",
    )


def expect_mesh_reply(what, resp, content_type):
    expect(resp.status == 200, f"{what}: HTTP {resp.status}: {resp.body[:200]!r}")
    expect(resp.content_type == content_type, f"{what}: content type {resp.content_type!r}, expected {content_type!r}")
    expect(resp.headers.get("x-forma-watertight") == "true", f"{what}: X-Forma-Watertight is {resp.headers.get('x-forma-watertight')!r}")


# -- checks --------------------------------------------------------------


def wait_ready(worker, timeout):
    """Poll /health until it answers 200, for at most `timeout` seconds."""
    deadline = time.monotonic() + timeout
    probe = Worker(f"http://{worker.host}:{worker.port}", timeout=min(worker.timeout, 2.0))
    last = "no answer"
    while time.monotonic() < deadline:
        try:
            resp = probe.request("startup", "GET", "/health")
            if resp.status == 200:
                return resp.json("startup")
            last = f"HTTP {resp.status}"
        except CheckFailed as e:
            last = str(e)
        time.sleep(0.2)
    raise CheckFailed(f"startup: worker not ready after {timeout:g}s ({last})")


def check_health(worker, version=None, workers=None):
    resp = worker.request("health", "GET", "/health")
    expect(resp.status == 200, f"health: HTTP {resp.status}")
    body = resp.json("health")
    expect(body.get("status") == "ok", f"health: status {body.get('status')!r}")
    if version is not None:
        expect(body.get("version") == version, f"health: version {body.get('version')!r}, expected {version!r}")
    expect(isinstance(body.get("workers"), int) and body["workers"] >= 1, f"health: workers {body.get('workers')!r}")
    if workers is not None:
        expect(body["workers"] == workers, f"health: workers {body['workers']}, expected {workers}")
    return body


def check_spec(worker):
    wants = {
        "/spec": "Forma-Pipe (",
        "/spec?dialect=compact": "Forma-DSL (",
        "/spec?topic=deform": "Forma-Pipe // Deform",
    }
    for path, start in wants.items():
        resp = worker.request("spec", "GET", path)
        expect(resp.status == 200, f"spec: {path} answered HTTP {resp.status}")
        expect(resp.content_type.startswith("text/plain"), f"spec: {path} content type {resp.content_type!r}")
        expect(resp.body.decode("utf-8", "replace").startswith(start), f"spec: {path} does not start with {start!r}")
    resp = worker.request("spec", "GET", "/spec?gbnf=1")
    expect(resp.status == 200 and b"root" in resp.body and b"::=" in resp.body, "spec: ?gbnf=1 is not a grammar")
    resp = worker.request("spec", "GET", "/spec?topic=no-such-topic")
    expect(resp.status == 400, f"spec: an unknown topic answered HTTP {resp.status}, expected 400")
    expect(resp.json("spec").get("ok") is False, "spec: an unknown topic did not say ok: false")


def eval_plate(worker, what, fmt, **extra):
    return worker.post_json(what, "/v1/eval", {"code": PLATE_CODE, "unit": "mm", "format": fmt, **extra})


def check_plate_json(worker):
    resp = eval_plate(worker, "plate-json", "json")
    expect(resp.status == 200, f"plate-json: HTTP {resp.status}: {resp.body[:200]!r}")
    body = resp.json("plate-json")
    expect(body.get("ok") is True, f"plate-json: ok is {body.get('ok')!r}: {body.get('warnings')}")
    parts = body.get("parts") or {}
    expect(list(parts) == ["plate"], f"plate-json: parts {list(parts)}, expected ['plate']")
    inv = parts["plate"]
    expect_plate_invariants("plate-json", inv, tol=1e-6)
    lo = tuple(inv.get("bbox_min") or ())
    expect(
        len(lo) == 3 and all(abs(a - b) <= 1e-6 for a, b in zip(lo, PLATE_MIN)),
        f"plate-json: bbox_min {lo}, expected {PLATE_MIN}",
    )
    return inv


def check_png(worker):
    resp = eval_plate(worker, "png", "png", size=PNG_SIZE)
    expect_mesh_reply("png", resp, "image/png")
    size = png_size(resp.body)
    expect(size == (PNG_SIZE, PNG_SIZE), f"png: {size[0]}x{size[1]}, expected {PNG_SIZE}x{PNG_SIZE}")


def check_3mf(worker):
    resp = eval_plate(worker, "3mf", "3mf")
    expect_mesh_reply("3mf", resp, "model/3mf")
    unit, verts = threemf_mesh(resp.body)
    expect(unit == "millimeter", f"3mf: model unit {unit!r}, expected 'millimeter'")
    expect_bounds("3mf", verts, PLATE_MIN, plate_hi(), tol=1e-5)


def check_stl(worker):
    resp = eval_plate(worker, "stl", "stl")
    expect_mesh_reply("stl", resp, "model/stl")
    expect_bounds("stl", stl_vertices(resp.body), PLATE_MIN, plate_hi(), tol=1e-4)
    return resp.body


def check_inspect_import(worker, stl):
    """The STL back in through load(), as an inspection would read a file."""
    payload = {
        "code": 'item = load("plate.stl")',
        "unit": "mm",
        "format": "json",
        "assets": {"plate.stl": base64.b64encode(stl).decode()},
    }
    resp = worker.post_json("inspect-import", "/v1/eval", payload)
    expect(resp.status == 200, f"inspect-import: HTTP {resp.status}: {resp.body[:200]!r}")
    body = resp.json("inspect-import")
    expect(body.get("ok") is True, f"inspect-import: ok is {body.get('ok')!r}")
    inv = (body.get("parts") or {}).get("item")
    expect(isinstance(inv, dict), "inspect-import: no part 'item'")
    expect_plate_invariants("inspect-import", inv, tol=1e-4)


def check_process_import(worker, stl):
    """The STL through /v1/process: centred and set on z = 0, out as 3MF."""
    payload = {
        "asset_base64": base64.b64encode(stl).decode(),
        "input_format": "stl",
        "output_format": "3mf",
        "unit": "mm",
        "center_z0": True,
    }
    resp = worker.post_json("process-import", "/v1/process", payload)
    expect_mesh_reply("process-import", resp, "model/3mf")
    unit, verts = threemf_mesh(resp.body)
    expect(unit == "millimeter", f"process-import: model unit {unit!r}, expected 'millimeter'")
    lo = (-30.0, -20.0, 0.0)
    expect_bounds("process-import", verts, lo, plate_hi(lo), tol=1e-4)


def expect_error(what, resp, status):
    expect(resp.status == status, f"malformed: {what} answered HTTP {resp.status}, expected {status}")
    body = resp.json("malformed")
    expect(body.get("ok") is False and isinstance(body.get("error"), str) and body["error"], f"malformed: {what} gave no error")


def check_malformed(worker):
    expect_error("invalid JSON", worker.request("malformed", "POST", "/v1/eval", b"{not json"), 400)
    expect_error("a body without code", worker.post_json("malformed", "/v1/eval", {"unit": "mm"}), 400)
    expect_error("an unknown unit", worker.post_json("malformed", "/v1/eval", {"code": "a = box(1, 1, 1)", "unit": "furlong"}), 400)
    expect_error("a syntax error", worker.post_json("malformed", "/v1/eval", {"code": "plate = box(60, 40", "unit": "mm"}), 422)
    expect_error("an unknown route", worker.request("malformed", "GET", "/v1/eval"), 404)


def check_body_limit(worker):
    """A body over 16 MiB is refused from its Content-Length, before it is sent."""
    conn = http.client.HTTPConnection(worker.host, worker.port, timeout=worker.timeout)
    try:
        conn.putrequest("POST", "/v1/eval")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(BODY_LIMIT + 1))
        conn.endheaders()
        resp = conn.getresponse()
        status = resp.status
        resp.read()
    except (OSError, http.client.HTTPException) as e:
        raise CheckFailed(f"body-limit: {type(e).__name__}: {e}") from None
    finally:
        conn.close()
    expect(status == 413, f"body-limit: an oversized body answered HTTP {status}, expected 413")


def run(base_url, version=None, workers=None, startup_timeout=30.0, timeout=60.0, out=None):
    out = out or sys.stdout
    worker = Worker(base_url, timeout=timeout)
    stl = None

    def stl_check(w):
        nonlocal stl
        stl = check_stl(w)

    steps = [
        ("startup", lambda w: wait_ready(w, startup_timeout)),
        ("health", lambda w: check_health(w, version, workers)),
        ("spec", check_spec),
        ("plate-json", check_plate_json),
        ("png", check_png),
        ("3mf", check_3mf),
        ("stl", stl_check),
        ("inspect-import", lambda w: check_inspect_import(w, stl)),
        ("process-import", lambda w: check_process_import(w, stl)),
        ("malformed", check_malformed),
        ("body-limit", check_body_limit),
    ]
    assert tuple(name for name, _ in steps) == CHECK_NAMES
    for name, step in steps:
        started = time.monotonic()
        try:
            step(worker)
        except CheckFailed as e:
            print(f"FAIL  {name}: {e}", file=out, flush=True)
            return False
        print(f"ok    {name} ({(time.monotonic() - started) * 1000:.0f} ms)", file=out, flush=True)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description="HTTP checks for Sculta's worker (forma-server v0.4.6).")
    parser.add_argument("url", help="the worker's base URL, e.g. http://127.0.0.1:8080")
    parser.add_argument("--version", help="the version /health must report")
    parser.add_argument("--workers", type=int, help="the worker count /health must report")
    parser.add_argument("--startup-timeout", type=float, default=30.0, help="seconds to wait for /health (default 30)")
    parser.add_argument("--timeout", type=float, default=60.0, help="seconds per request (default 60)")
    args = parser.parse_args(argv)
    ok = run(args.url, args.version, args.workers, args.startup_timeout, args.timeout)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
