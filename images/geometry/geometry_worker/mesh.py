"""Mesh engine of the geometry worker.

run(operation, params, inputs, out_dir) reads STL, OBJ, GLB and 3MF meshes,
measures them and returns a JSON-safe report in millimetres. Operations:

    geometry_inspect      topology, volume, shells, genus, self-intersections
    geometry_measure      bounds, volume, area, centroid, sections, distances
    geometry_clearance    gap, contact, overlap volume and containment of two parts
    geometry_collision    first contact along a sampled move or rotation
    geometry_assembly     pairwise gaps, contacts and interferences of many parts
    geometry_thickness    wall thickness samples
    geometry_printability bed contact, overhangs, thin walls, size, manifoldness
    geometry_compare      revision delta: volume, bounds, surface deviation
    geometry_reference    silhouette comparison against an image or another mesh

Bad input raises ValueError. Output files (PNG images) are written only
into out_dir, which must exist and be empty.
"""

import hashlib
import json
import math
import pathlib
import re
import warnings

import numpy as np

from geometry_worker import mesh_geom as geom
from geometry_worker import mesh_io

OPERATIONS = (
    "geometry_inspect",
    "geometry_measure",
    "geometry_clearance",
    "geometry_collision",
    "geometry_assembly",
    "geometry_thickness",
    "geometry_printability",
    "geometry_compare",
    "geometry_reference",
)

MAX_INPUT_FILES = 16
MAX_INPUT_BYTES = 32 * 1024 * 1024
MAX_REPORT_BYTES = 256 * 1024
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\Z")


def run(operation, params, inputs, out_dir):
    if operation not in OPERATIONS:
        raise ValueError("unknown mesh operation")
    if not isinstance(params, dict):
        raise ValueError("params must be an object")
    if not isinstance(inputs, dict):
        raise ValueError("inputs must be a mapping of names to paths")
    out_dir = pathlib.Path(out_dir)
    if not out_dir.is_dir():
        raise ValueError("out_dir must be an existing directory")
    if any(out_dir.iterdir()):
        raise ValueError("out_dir must be empty")
    names = list(inputs)
    if len(names) > MAX_INPUT_FILES:
        raise ValueError("at most 16 input files")
    total = 0
    for name in names:
        if not isinstance(name, str) or not _NAME.match(name) or ".." in name:
            raise ValueError("invalid input file name")
        path = pathlib.Path(inputs[name])
        if not path.is_file():
            raise ValueError("input file missing")
        total += path.stat().st_size
    if total > MAX_INPUT_BYTES:
        raise ValueError("input files larger than 32 MiB in total")
    handler = _HANDLERS[operation]
    ctx = _Context(operation, params, inputs, names, out_dir)
    try:
        report = handler(ctx)
    except geom.TooComplex:
        raise ValueError("the request needs more work than the engine allows; "
                         "send a smaller mesh or fewer samples") from None
    report = {"operation": operation, "units": "mm", **report}
    if ctx.limits:
        report["limits"] = report.get("limits", []) + ctx.limits
    report = _clean(report)
    if len(json.dumps(report, allow_nan=False).encode()) > MAX_REPORT_BYTES:
        raise ValueError("report would exceed 256 KiB; reduce the request")
    return report


# ----------------------------------------------------------------- context

class _Context:
    def __init__(self, operation, params, inputs, names, out_dir):
        self.operation = operation
        self.params = params
        self.inputs = inputs
        self.names = names
        self.out_dir = out_dir
        self.limits = []
        self._bodies = {}
        self._solids = {}
        self._allowed = {"units"}
        units = params.get("units", {})
        if not isinstance(units, dict):
            raise ValueError("units must map file names to a unit")
        for k, u in units.items():
            if k not in inputs:
                raise ValueError("units names a file that was not sent")
            if u not in mesh_io.UNITS:
                raise ValueError("unknown unit (use micron, mm, cm, m, in or ft)")
        self.units = units

    def allow(self, *keys):
        self._allowed.update(keys)
        unknown = sorted(set(self.params) - self._allowed)
        if unknown:
            raise ValueError("unknown parameter: %s" % unknown[0][:40])

    def body(self, name):
        if name not in self._bodies:
            self._bodies[name] = mesh_io.load(name, pathlib.Path(self.inputs[name]),
                                              self.units.get(name))
        return self._bodies[name]

    def solid(self, name):
        if name not in self._solids:
            b = self.body(name)
            self._solids[name] = _Solid(name, b.vertices, b.faces)
        return self._solids[name]

    def mesh_names(self):
        return [n for n in self.names if mesh_io.file_format(n) is not None]

    def note(self, text):
        if text not in self.limits:
            self.limits.append(text)

    def one_mesh(self):
        if len(self.names) != 1:
            raise ValueError("this operation takes exactly one mesh file")
        return self.body(self.names[0])

    def pair(self, key_a="a", key_b="b"):
        """Two mesh files: explicit names in params, otherwise file order."""
        a = self.params.get(key_a)
        b = self.params.get(key_b)
        meshes = self.mesh_names()
        if a is None and b is None:
            if len(meshes) != 2:
                raise ValueError("send exactly two mesh files or name them in params")
            a, b = meshes
        if a not in self.inputs or b not in self.inputs or a == b:
            raise ValueError("pair names must be two different files that were sent")
        if mesh_io.file_format(a) is None or mesh_io.file_format(b) is None:
            raise ValueError("pair names must be mesh files")
        return self.solid(a), self.solid(b)


class _Solid:
    """One part in millimetres with lazily built search structures."""

    def __init__(self, name, v, f):
        used, f = np.unique(f, return_inverse=True)
        self.name = name
        self.v = v[used]
        self.f = f.reshape(-1, 3).astype(np.int64)
        self.tris = self.v[self.f]
        self.topo = geom.topology(self.v, self.f)
        t = self.topo
        self.closed = bool(t["watertight"] and t["winding_consistent"]
                           and t["orientation"] != "undetermined")
        self.sign = -1.0 if t["orientation"] == "inward" else 1.0
        self.scale = geom.scale_of(self.v)
        self.coord = float(np.abs(self.v).max())
        self._set = None
        self._mf = None
        self._mf_done = False
        self._shell_points = None

    @property
    def shell_points(self):
        """One vertex of every connected shell (edge-connected faces)."""
        if self._shell_points is None:
            t = self.topo
            faces = self.f[t["_good"]]
            _, first = np.unique(t["_face_shell"], return_index=True)
            self._shell_points = self.v[faces[first, 0]].reshape(-1, 3)
        return self._shell_points

    @property
    def tset(self):
        if self._set is None:
            self._set = geom.TriSet(self.tris)
        return self._set

    @property
    def manifold(self):
        """manifold3d solid of a closed mesh (outward), else None."""
        if not self._mf_done:
            self._mf_done = True
            if self.closed:
                f = self.f if self.sign > 0 else self.f[:, ::-1]
                self._mf = geom.to_manifold(self.v, f)
        return self._mf

    def outward_tris(self):
        return self.tris if self.sign > 0 else self.tris[:, ::-1]

    def bounds(self):
        return geom.bounds(self.v)


# ------------------------------------------------------------------ params

def _num(params, key, default, lo, hi, integer=False):
    value = params.get(key, default)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("%s must be a number" % key)
    if integer and int(value) != value:
        raise ValueError("%s must be an integer" % key)
    if not math.isfinite(value) or not lo <= value <= hi:
        raise ValueError("%s must be between %g and %g" % (key, lo, hi))
    return int(value) if integer else float(value)


def _bool(params, key, default):
    value = params.get(key, default)
    if not isinstance(value, bool):
        raise ValueError("%s must be true or false" % key)
    return value


def _vec3(value, key, nonzero=False):
    if (not isinstance(value, list) or len(value) != 3
            or not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in value)):
        raise ValueError("%s must be three numbers" % key)
    arr = np.asarray(value, dtype=np.float64)
    if not np.all(np.isfinite(arr)) or np.abs(arr).max() > 1e7:
        raise ValueError("%s must be finite and within 1e7" % key)
    if nonzero and np.linalg.norm(arr) < 1e-12:
        raise ValueError("%s must not be zero" % key)
    return arr


# ------------------------------------------------------------------ report

MAX_SHELLS_LISTED = 100


def _public(topo):
    out = {k: v for k, v in topo.items() if not k.startswith("_")}
    if len(out["shell_details"]) > MAX_SHELLS_LISTED:
        out["shell_details"] = out["shell_details"][:MAX_SHELLS_LISTED]
        out["shell_details_truncated"] = True
    return out


def _clean(value):
    if isinstance(value, dict):
        return {str(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        f = float(value)
        if not math.isfinite(f):
            raise ValueError("computed a non-finite value; the mesh is degenerate")
        return round(f, 9) if abs(f) >= 1e-300 else 0.0
    if isinstance(value, np.ndarray):
        return _clean(value.tolist())
    if value is None or isinstance(value, str):
        return value
    raise ValueError("internal: value not JSON-safe")


# --------------------------------------------------------------- operations

def _inspect(ctx):
    ctx.allow("self_intersections")
    check_si = _bool(ctx.params, "self_intersections", True)
    body = ctx.one_mesh()
    topo = geom.topology(body.vertices, body.faces)
    report = _public(topo)
    if check_si:
        report["self_intersections"] = geom.self_intersections(body.vertices, body.faces)
    else:
        report["self_intersections"] = {"checked": False, "reason": "switched off",
                                        "pairs": None, "examples": []}
    limits = [
        "vertices are welded only where coordinates are exactly equal",
        "self-intersections count touching or crossing triangle pairs that share at most "
        "one vertex; coplanar faces of separate shells that touch are included",
    ]
    return {"inputs": [body.summary()], "mesh": report, "limits": limits}


def _tolerance(*solids):
    coord = max(x.coord for x in solids)
    scale = max(x.scale for x in solids)
    return 1e-12 * coord + 1e-9 * scale, scale


def _list_of(params, key, cap):
    value = params.get(key, [])
    if not isinstance(value, list) or len(value) > cap:
        raise ValueError("%s must be a list of at most %d entries" % (key, cap))
    return value


MAX_SECTIONS = 64
MAX_POINTS = 1000
_AXES = {
    "x": np.array([[0, 1, 0, 0], [0, 0, 1, 0], [1, 0, 0, 0]], dtype=np.float64),
    "y": np.array([[0, 0, 1, 0], [1, 0, 0, 0], [0, 1, 0, 0]], dtype=np.float64),
    "z": np.array([[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0]], dtype=np.float64),
}


def _measure(ctx):
    ctx.allow("sections", "points")
    sections = []
    for sec in _list_of(ctx.params, "sections", MAX_SECTIONS):
        if (not isinstance(sec, dict) or set(sec) != {"axis", "at"} or sec["axis"] not in _AXES
                or not mesh_io.is_finite_number(sec["at"])):
            raise ValueError("each section needs axis (x, y or z) and at (mm)")
        sections.append((sec["axis"], _num(sec, "at", None, -1e7, 1e7)))
    points = [_vec3(p, "point") for p in _list_of(ctx.params, "points", MAX_POINTS)]
    if len(ctx.names) != 1:
        raise ValueError("this operation takes exactly one mesh file")
    body = ctx.body(ctx.names[0])
    solid = ctx.solid(ctx.names[0])
    report = _public(solid.topo)
    report["convex_hull_volume_mm3"] = _hull_volume(solid.v)
    out = {"inputs": [body.summary()], "mesh": report}
    if sections:
        m = solid.manifold
        if m is None:
            raise ValueError("sections need a closed, consistently oriented mesh")
        out["sections"] = [_section(m, axis, at) for axis, at in sections]
    if points:
        out["points"] = _point_report(ctx, solid, np.array(points))
    out["limits"] = [
        "sections come from manifold3d slices of the closed mesh",
        "point distances are exact distances to the triangles",
    ]
    return out


def _hull_volume(v):
    from scipy.spatial import ConvexHull, QhullError

    try:
        return float(ConvexHull(v).volume)
    except (QhullError, ValueError):
        return None


def _section(m, axis, at):
    cs = m.transform(_AXES[axis]).slice(at)
    polys = [np.asarray(p, dtype=np.float64) for p in cs.to_polygons()]
    perimeter = 0.0
    holes = 0
    for poly in polys:
        if len(poly) < 2:
            continue
        perimeter += float(np.linalg.norm(np.roll(poly, -1, 0) - poly, axis=1).sum())
        x, y = poly[:, 0], poly[:, 1]
        if np.dot(x, np.roll(y, -1)) - np.dot(np.roll(x, -1), y) < 0:
            holes += 1
    return {"axis": axis, "at": at, "area_mm2": float(cs.area()), "perimeter_mm": perimeter,
            "contours": len(polys), "holes": holes}


def _point_report(ctx, solid, points):
    dist, near, _ = geom.points_to_mesh(points, solid.tset)
    eps, _ = _tolerance(solid)
    inside = [None] * len(points)
    if solid.closed:
        try:
            w = geom.winding_numbers(points, solid.tris)
            inside = [bool(abs(x) > 0.5) for x in w]
        except geom.TooComplex:
            ctx.note("inside/outside was not decided: too many points times triangles")
    else:
        ctx.note("the mesh is open, so inside/outside is undefined")
    return [{"point": points[i].tolist(), "distance_mm": float(dist[i]),
             "nearest": near[i].tolist(), "on_surface": bool(dist[i] <= eps),
             "inside": None if dist[i] <= eps else inside[i]} for i in range(len(points))]


# --------------------------------------------------------- pair analysis

MAX_INSIDE_WORK = 500_000_000  # point-triangle winding terms per request


class _Budget:
    """Work allowance shared by the inside checks of one request."""

    def __init__(self, limit):
        self.left = limit

    def take(self, n):
        self.left -= n
        if self.left < 0:
            raise geom.TooComplex()


def _inside(points, closed_tris, budget):
    """Which points lie inside the material bounded by closed_tris (outward).

    Generalised winding numbers, so inward cavity shells count as holes.
    Points outside the surface's bounding box are outside without a test.
    """
    flags = np.zeros(len(points), dtype=bool)
    flat = closed_tris.reshape(-1, 3)
    lo, hi = flat.min(0), flat.max(0)
    sel = np.flatnonzero(np.all((points >= lo) & (points <= hi), axis=1))
    if len(sel):
        budget.take(len(sel) * len(closed_tris))
        w = geom.winding_numbers(points[sel], closed_tris, max_work=math.inf)
        flags[sel] = np.abs(w) > 0.5
    return flags


def _encloses(solid):
    """True if closed (inside is known), None if it may enclose but has no
    usable orientation, False for an open surface, which encloses nothing."""
    if solid.closed:
        return True
    return None if solid.topo["boundary_edges"] == 0 else False


def _shells_inside(inner, outer, work):
    """Flags of inner's shells lying inside outer (surfaces apart), or None."""
    enc = _encloses(outer)
    if enc is None:
        return None
    if not enc:
        return np.zeros(len(inner.shell_points), dtype=bool)
    return _inside(inner.shell_points, outer.outward_tris(), work)


# Triangles fed to the Booleans and ray tests of one overlap or containment check.
MAX_SHAVE_WORK = 40_000_000


def _found(points, X, Y, eps, in_y, work):
    """Whether a point lies strictly inside X and, with in_y, strictly inside
    Y and more than eps from either surface; without it, outside Y and more
    than eps from Y. Distances are exact; the inside tests run in small
    batches on the points that pass them, stopping at the first witness."""
    if not len(points):
        return False
    dx, _, _ = geom.points_to_mesh(points, X.tset)
    dy, _, _ = geom.points_to_mesh(points, Y.tset)
    if in_y:
        keep = (dx > 0) & (dy > 0) & (np.maximum(dx, dy) > eps)
    else:
        keep = (dx > 0) & (dy > eps)
    points = points[keep]
    for s in range(0, len(points), 16):
        p = points[s:s + 16]
        ok = _inside(p, X.outward_tris(), work)
        ok[ok] = _inside(p[ok], Y.outward_tris(), work) == in_y
        if ok.any():
            return True
    return False


def _deep_overlap(A, B, eps):
    """Whether A and B share material deeper than eps inside either part.

    The Boolean intersection may be a contact film thinner than eps over a
    large area with a small solid overlap elsewhere, so its mean thickness
    decides nothing. True when a point inside both parts lies more than eps
    from either surface (checked exactly); False when every point of the
    intersection is shown to lie within eps of both surfaces; None when
    neither can be shown.
    """
    shaving, inside = _Budget(MAX_SHAVE_WORK), _Budget(MAX_INSIDE_WORK)

    def deep(m):
        return _found(geom.inner_points(m, shaving.take), A, B, eps, True, inside)

    try:
        inter = geom.manifold_op(A.manifold, B.manifold, "intersect")
        if inter is None:
            return None
        if not geom.has_material(inter):
            return False
        if deep(inter):
            return True
        rest = []
        for solid in (A, B):
            r = geom.shave(inter, solid.manifold, eps, True, shaving.take)
            if r is None:
                return None
            if geom.has_material(r):
                rest.append(r)
        if not rest:
            return False
        if any(deep(r) for r in rest):
            return True
    except geom.TooComplex:
        return None
    return None


def _within(X, Y, eps):
    """Whether all of X's material lies in Y, up to eps.

    Checks X minus Y itself, never an allowance on volumes. False when a
    point inside X and outside Y lies more than eps from Y (checked exactly);
    True when X minus Y is empty or each of its points is shown to lie within
    eps of Y; None when neither can be shown.
    """
    shaving, inside = _Budget(MAX_SHAVE_WORK), _Budget(MAX_INSIDE_WORK)
    try:
        rest = geom.manifold_op(X.manifold, Y.manifold, "subtract")
        if rest is None:
            return None
        for step in range(2):
            if not geom.has_material(rest):
                return True
            if _found(geom.inner_points(rest, shaving.take), X, Y, eps, False, inside):
                return False
            if step == 0:
                rest = geom.shave(rest, Y.manifold, eps, False, shaving.take)
                if rest is None:
                    return None
    except geom.TooComplex:
        return None
    return None


def _pair(A, B, closest=True):
    """State, gap and overlap of two solids (shared by clearance and assembly).

    Two independent judgements: the triangles (touching, and with the surfaces
    apart, which shells lie inside the other part) and manifold3d's Boolean
    intersection. A pair whose judgements disagree, or that neither can
    decide, is indeterminate; it is never passed.
    """
    eps, scale = _tolerance(A, B)
    touching, example = geom.touching_pairs(A.tset, B.tset, eps, first_only=True)
    out = {"surfaces_touch": bool(touching)}
    ma, mb = A.manifold, B.manifold
    boolean = (geom.manifold_intersection(ma, mb)
               if ma is not None and mb is not None else None)
    overlap = ivol = ibounds = None
    if boolean is not None:
        v, area, ibounds = boolean
        if v > 0 and 2 * v > eps * area:
            # Thicker on average (2 V / area) than the contact tolerance.
            overlap = True
        elif v > 0 and touching:
            # Thinner on average where the surfaces meet: a broad contact
            # film can hide a small solid overlap, so the material must be
            # shown to be thin everywhere.
            overlap = _deep_overlap(A, B, eps)
        else:
            overlap = False
        ivol = v if overlap else 0.0
    a_in = b_in = None
    reason = None
    containment = None
    if touching:
        if overlap is None:
            state = "indeterminate"
            reason = ("the surfaces meet and no Boolean can tell contact from overlap"
                      if boolean is None else
                      "the surfaces meet and the overlap, thinner on average than the "
                      "tolerance, could not be shown to be contact everywhere")
        else:
            state = "interfering" if overlap else "contact"
    else:
        work = _Budget(MAX_INSIDE_WORK)
        a_in, b_in = _shells_inside(A, B, work), _shells_inside(B, A, work)
        if a_in is None or b_in is None:
            nested = None
        else:
            nested = bool(a_in.any() or b_in.any())
        if nested is None:
            state = "indeterminate"
            reason = "a part is closed but not consistently oriented, so its inside is unknown"
        elif overlap is not None and overlap != nested:
            state = "indeterminate"
            reason = "the shell test and the Boolean intersection disagree"
        else:
            state = "interfering" if nested else "separated"
    if state != "indeterminate" and A.closed and B.closed:
        if not touching:
            a_all = bool(a_in.all()) and not b_in.any()
            b_all = bool(b_in.all()) and not a_in.any()
        else:
            a_all = b_all = False
        if overlap:
            # Containment from the material each part has outside the other,
            # never from an allowance on the volumes.
            fit_a, fit_b = _within(A, B, eps), _within(B, A, eps)
            if touching:
                a_all, b_all = fit_a, fit_b
            elif None not in (fit_a, fit_b) and (a_all, b_all) != (fit_a, fit_b):
                state = "indeterminate"
                reason = "the shell test and the Boolean differences disagree on containment"
        if state != "indeterminate" and None not in (a_all, b_all):
            containment = ("equal" if a_all and b_all else "a_in_b" if a_all
                           else "b_in_a" if b_all else "none")
    if state == "indeterminate":
        ivol = ibounds = None
    out["state"] = state
    if reason:
        out["indeterminate_reason"] = reason
    out["intersection_volume_mm3"] = ivol
    out["intersection_bounds"] = ibounds if overlap and ivol is not None else None
    out["containment"] = containment
    out["gap_mm"] = None
    out["closest"] = None
    if not touching:
        d, pa, pb = geom.mesh_distance(A.tset, B.tset)
        out["surface_distance_mm"] = d
        if state == "separated":
            out["gap_mm"] = d
            if closest:
                out["closest"] = {"a": pa.tolist(), "b": pb.tolist()}
    else:
        out["surface_distance_mm"] = 0.0
        if state == "contact":
            out["gap_mm"] = 0.0
        if closest and state != "interfering" and example is not None:
            # A verified point on each surface where they meet (null if no
            # tested pair gave one), never an average of triangle centres.
            out["closest"] = {"a": example["a"], "b": example["b"]}
    return out


def _pair_limits(ctx, *solids):
    if any(x.manifold is None for x in solids):
        ctx.note("a part is open or not a valid manifold: no intersection volume; where "
                 "its surface meets the other part the pair is indeterminate")
    ctx.note("gaps are exact distances between the triangles; contact means the surfaces "
             "meet within %.3g mm" % _tolerance(*solids)[0])


def _clearance(ctx):
    ctx.allow("a", "b", "min_gap_mm")
    min_gap = _num(ctx.params, "min_gap_mm", 0.0, 0.0, 1e6)
    A, B = ctx.pair("a", "b")
    out = {"inputs": [ctx.body(A.name).summary(), ctx.body(B.name).summary()],
           "a": A.name, "b": B.name}
    pair = _pair(A, B)
    out.update(pair)
    out["min_gap_mm"] = min_gap
    out["controls"] = _gap_control(A, B, pair)
    agreed = out["controls"]["passed"] is not False
    out["passes"] = bool(pair["state"] in ("separated", "contact") and agreed
                         and pair["gap_mm"] is not None and pair["gap_mm"] >= min_gap)
    if not agreed:
        ctx.note("the independent gap check disagrees with the gap; the pair is not passed")
    _pair_limits(ctx, A, B)
    return out


def _gap_control(A, B, pair):
    """An independent check of the gap with manifold3d's min_gap.

    min_gap searches every triangle pair within its search length, so it is
    run with a search length just above the gap, and skipped for large gaps
    between large meshes where that search would cover whole surfaces.
    """
    method = "manifold3d min_gap"
    ma, mb = A.manifold, B.manifold
    if ma is None or mb is None or pair["state"] != "separated":
        return {"method": method, "gap_mm": None, "passed": None,
                "skipped": "needs two closed, separated parts"}
    gap = pair["gap_mm"]
    eps, scale = _tolerance(A, B)
    if len(A.f) * len(B.f) > 4_000_000 and gap > 0.1 * scale:
        return {"method": method, "gap_mm": None, "passed": None,
                "skipped": "gap larger than a tenth of the part size on large meshes"}
    tol = 1e-6 * scale + 1e-9
    other = float(ma.min_gap(mb, gap + 10 * tol))
    return {"method": method, "gap_mm": other, "passed": bool(abs(other - gap) <= tol)}


MAX_PARTS = 32


def _assembly(ctx):
    ctx.allow("min_gap_mm")
    min_gap = _num(ctx.params, "min_gap_mm", 0.0, 0.0, 1e6)
    names = ctx.mesh_names()
    if len(names) != len(ctx.names):
        raise ValueError("every input must be a mesh file")
    parts = []
    for name in names:
        body = ctx.body(name)
        if len(body.parts) > 1:
            for label, a, b in body.parts:
                parts.append(_Solid(label, body.vertices, body.faces[a:b]))
        else:
            parts.append(ctx.solid(name))
    if len(parts) < 2:
        raise ValueError("an assembly needs at least two parts (files or 3MF build items)")
    if len(parts) > MAX_PARTS:
        raise ValueError("at most %d parts" % MAX_PARTS)
    pairs = []
    for i in range(len(parts)):
        for j in range(i + 1, len(parts)):
            r = _pair(parts[i], parts[j], closest=False)
            below = (None if r["state"] == "indeterminate"
                     else r["state"] != "interfering" and r["gap_mm"] < min_gap)
            pairs.append({"a": parts[i].name, "b": parts[j].name, "state": r["state"],
                          "gap_mm": r["gap_mm"],
                          "intersection_volume_mm3": r["intersection_volume_mm3"],
                          "containment": r["containment"],
                          "below_min_gap": None if below is None else bool(below)})
            if "indeterminate_reason" in r:
                pairs[-1]["indeterminate_reason"] = r["indeterminate_reason"]
    summary = {"parts": len(parts), "pairs": len(pairs)}
    for state in ("interfering", "contact", "separated", "indeterminate"):
        summary[state] = sum(p["state"] == state for p in pairs)
    summary["below_min_gap"] = sum(p["below_min_gap"] is True for p in pairs)
    _pair_limits(ctx, *parts)
    return {"inputs": [ctx.body(n).summary() for n in names], "min_gap_mm": min_gap,
            "parts": [{"name": x.name, "triangles": int(len(x.f)), "bounds": x.bounds(),
                       "volume_mm3": x.topo["volume_mm3"], "closed": x.closed} for x in parts],
            "pairs": pairs, "summary": summary}


# --------------------------------------------------------------- collision

MAX_STEPS = 1000
MAX_EVALUATIONS = 2000


def _motion(params):
    motion = params.get("motion")
    if not isinstance(motion, dict):
        raise ValueError("motion must be an object with a type")
    kind = motion.get("type")
    if kind == "translate":
        if set(motion) != {"type", "vector"}:
            raise ValueError("a translate motion has type and vector only")
        vec = _vec3(motion["vector"], "vector", nonzero=True)
        return {"type": kind, "vector": vec, "unit": "mm", "span": float(np.linalg.norm(vec))}
    if kind == "rotate":
        if not set(motion) <= {"type", "axis", "origin", "angle_deg"} or "angle_deg" not in motion:
            raise ValueError("a rotate motion has type, axis, origin and angle_deg")
        axis = _vec3(motion.get("axis"), "axis", nonzero=True)
        origin = _vec3(motion.get("origin", [0, 0, 0]), "origin")
        angle = _num(motion, "angle_deg", None, -360, 360)
        if angle == 0:
            raise ValueError("angle_deg must not be zero")
        return {"type": kind, "axis": axis / np.linalg.norm(axis), "origin": origin,
                "angle_deg": angle, "unit": "deg", "span": angle}
    raise ValueError("motion type must be translate or rotate")


def _start_pose(params):
    start = params.get("start", {})
    if not isinstance(start, dict) or not set(start) <= {"rotation", "translation"}:
        raise ValueError("start may hold rotation (3 x 3) and translation")
    rot = start.get("rotation", [[1, 0, 0], [0, 1, 0], [0, 0, 1]])
    if (not isinstance(rot, list) or len(rot) != 3
            or not all(isinstance(r, list) and len(r) == 3 for r in rot)
            or not all(mesh_io.is_finite_number(x) for r in rot for x in r)):
        raise ValueError("start.rotation must be 3 rows of 3 numbers")
    rot = geom.check_proper_rotation(np.array(rot, dtype=np.float64))
    move = _vec3(start.get("translation", [0, 0, 0]), "translation")
    return rot, move


def _collision(ctx):
    ctx.allow("fixed", "moving", "motion", "start", "steps", "resolution_mm",
              "max_evaluations")
    motion = _motion(ctx.params)
    rot0, move0 = _start_pose(ctx.params)
    steps = _num(ctx.params, "steps", 16, 1, MAX_STEPS, integer=True)
    res = _num(ctx.params, "resolution_mm", 0.01, 1e-6, 1e4)
    budget = _num(ctx.params, "max_evaluations", min(steps + 1 + 64, MAX_EVALUATIONS),
                  3, MAX_EVALUATIONS, integer=True)
    if budget < steps + 1:
        raise ValueError("max_evaluations must be at least steps + 1")
    F, M = ctx.pair("fixed", "moving")
    base = M.tris @ rot0.T + move0
    eps, _ = _tolerance(F, M)
    if motion["type"] == "translate":
        speed = motion["span"]
    else:
        rel = base.reshape(-1, 3) - motion["origin"]
        radial = rel - np.outer(rel @ motion["axis"], motion["axis"])
        speed = float(np.linalg.norm(radial, axis=1).max()) * math.radians(abs(motion["angle_deg"]))
    speed = max(speed, 1e-300)
    closed = F.closed and M.closed
    fixed_out = F.outward_tris()
    moving_sign = M.sign
    moving_points = M.shell_points @ rot0.T + move0
    inside_work = _Budget(MAX_INSIDE_WORK)

    def pose(x, t):
        if motion["type"] == "translate":
            return x + t * motion["vector"]
        r = geom.rotation_matrix(motion["axis"], motion["angle_deg"] * t)
        return (x - motion["origin"]) @ r.T + motion["origin"]

    def nested(tris, t):
        # Surfaces apart: each shell lies wholly inside or outside the other
        # part, so one vertex per shell decides it, in both directions.
        moved_out = tris if moving_sign > 0 else tris[:, ::-1]
        return bool(_inside(pose(moving_points, t), fixed_out, inside_work).any()
                    or _inside(F.shell_points, moved_out, inside_work).any())

    evaluations = [0]
    seen = {}

    def gap(t):
        if t in seen:
            return seen[t]
        evaluations[0] += 1
        tris = pose(base, t)
        T = geom.TriSet(tris)
        touching, _ = geom.touching_pairs(F.tset, T, eps, first_only=True)
        if touching:
            g = 0.0
        elif closed and nested(tris, t):
            g = 0.0
        else:
            g, _, _ = geom.mesh_distance(F.tset, T)
            g = 0.0 if g <= eps else g
        seen[t] = g
        return g

    ts = [k / steps for k in range(steps + 1)]
    gs = [gap(t) for t in ts]
    coarse = [{"at": t * motion["span"], "gap_mm": g, "contact": g == 0.0} for t, g in zip(ts, gs)]

    def certified(a, ga, b, gb):
        return ga > 0 and gb > 0 and ga + gb > speed * (b - a) * (1 + 1e-9)

    first = next((k for k, g in enumerate(gs) if g == 0.0), None)
    hi = ts[first] if first is not None else None
    # Phase 1: certify the intervals before the first contact (or all of them).
    stop = first - 1 if first is not None else len(ts) - 1
    queue = [(ts[k], gs[k], ts[k + 1], gs[k + 1]) for k in range(stop)
             if not certified(ts[k], gs[k], ts[k + 1], gs[k + 1])]
    queue.reverse()
    uncertain = []
    while queue:
        a, ga, b, gb = queue.pop()
        if hi is not None and a >= hi:
            continue
        if certified(a, ga, b, gb):
            continue
        if evaluations[0] >= budget:
            uncertain.append((a, b))
            continue
        mid = (a + b) / 2
        gm = gap(mid)
        if gm == 0.0:
            # A touching pose inside (a, b): the first contact is in (a, mid].
            hi = mid
            queue = [q for q in queue if q[0] < mid]
            uncertain = [u for u in uncertain if u[0] < mid]
            continue
        queue.append((mid, gm, b, gb))
        queue.append((a, ga, mid, gm))
    uncertain = [u for u in uncertain if hi is None or u[0] < hi]
    first_contact = None
    if hi is not None:
        if hi == 0.0:
            lo = 0.0
        else:
            lo_candidates = [t for t in seen if t < hi and seen[t] > 0]
            lo = max(lo_candidates)
            lo, hi = _refine(gap, lo, seen[lo], hi, speed, res / speed, budget, evaluations)
        first_contact = {"value": [lo * motion["span"], hi * motion["span"]],
                         "unit": motion["unit"], "fraction": [lo, hi],
                         "proven_first": not uncertain}
    clear = hi is None
    gaps = [g for g in seen.values()]
    lower = None
    if clear and not uncertain:
        known = sorted(seen.items())
        lower = min((ga + gb - speed * (b - a)) / 2
                    for (a, ga), (b, gb) in zip(known[:-1], known[1:]))
        lower = max(min(lower, min(gaps)), 0.0)
    out = {
        "inputs": [ctx.body(F.name).summary(), ctx.body(M.name).summary()],
        "fixed": F.name, "moving": M.name,
        "motion": {k: (v.tolist() if isinstance(v, np.ndarray) else v)
                   for k, v in motion.items() if k != "span"},
        "steps": steps, "evaluations": evaluations[0],
        "max_step_travel_mm": speed / steps,
        "clear": clear,
        "certified_clear": bool(clear and not uncertain),
        "first_contact": first_contact,
        "uncertain_intervals": [[a * motion["span"], b * motion["span"]] for a, b in uncertain],
        "min_gap_mm": min(gaps),
        "min_gap_lower_bound_mm": lower,
        "samples": coarse,
    }
    ctx.note("poses are sampled; an interval between two clear poses is certified when "
             "their gaps add up to more than the largest distance any point moves in it")
    ctx.note("first_contact brackets the first touching pose; proven_first is false while "
             "an earlier interval is uncertain")
    if not closed:
        ctx.note("a part is open, so one part inside the other is not detected")
    return out


def _refine(gap, lo, glo, hi, speed, res, budget, evaluations):
    """Shrink [lo, hi] (lo clear, hi touching) around the first contact.

    The frontier f moves forward by gap / speed, which no contact can precede;
    probes just past the frontier find a touching pose to bring hi down.
    """
    f = lo + glo / speed
    while hi - f > res and evaluations[0] < budget:
        g = gap(f)
        if g == 0.0:
            return f, f
        step = g / speed
        if f + step <= f:
            break
        if step >= res / 4:
            f = f + step
            continue
        probe = f + step + res / 2
        if probe >= hi or evaluations[0] >= budget:
            f = f + step
            continue
        gp = gap(probe)
        if gp == 0.0:
            return f + step, probe
        f = probe + gp / speed if probe - gp / speed <= f + step else f + step
    return min(f, hi), hi


# --------------------------------------------------------------- thickness

MAX_SAMPLES = 4096


def _thickness_of(solid, samples, min_wall):
    """Ray thickness along the inward normal at area-weighted samples."""
    if not solid.closed:
        return None
    tris = solid.tris
    pts, face, area = geom.sample_surface(tris, samples, seed=0)
    normals = geom.face_normals(tris)[face] * solid.sign
    eps, _ = _tolerance(solid)
    t, _ = geom.first_hits(pts, -normals, solid.tset, exclude=face, tmin=eps)
    hit = np.isfinite(t)
    th = t[hit]
    out = {"method": "ray from each sample along the inward normal to the next surface",
           "samples": samples, "hits": int(hit.sum()), "min_wall_mm": min_wall,
           "sample_spacing_mm": math.sqrt(area / samples)}
    if len(th):
        out.update({"min_mm": float(th.min()), "p05_mm": float(np.percentile(th, 5)),
                    "median_mm": float(np.median(th)), "max_mm": float(th.max()),
                    "mean_mm": float(th.mean())})
        order = np.lexsort((np.arange(len(th)), th))[:10]
        where = pts[hit]
        out["thinnest"] = [{"point": where[i].tolist(), "thickness_mm": float(th[i])}
                           for i in order]
    else:
        out.update({"min_mm": None, "p05_mm": None, "median_mm": None, "max_mm": None,
                    "mean_mm": None, "thinnest": []})
    out["below_min_wall"] = (int((th < min_wall).sum()) if min_wall is not None else None)
    return out


def _thickness(ctx):
    ctx.allow("samples", "min_wall_mm")
    samples = _num(ctx.params, "samples", 1000, 1, MAX_SAMPLES, integer=True)
    min_wall = _num(ctx.params, "min_wall_mm", None, 1e-6, 1e4)
    if len(ctx.names) != 1:
        raise ValueError("this operation takes exactly one mesh file")
    solid = ctx.solid(ctx.names[0])
    if not solid.closed:
        raise ValueError("thickness needs a closed, consistently oriented mesh")
    out = {"inputs": [ctx.body(solid.name).summary()],
           "thickness": _thickness_of(solid, samples, min_wall)}
    ctx.note("thickness is sampled: a thinner spot between samples can be missed; "
             "sample_spacing_mm is the mean distance between samples")
    return out


# ----------------------------------------------------------- printability

def _printability(ctx):
    ctx.allow("build_volume_mm", "overhang_deg", "min_wall_mm", "samples")
    build = ctx.params.get("build_volume_mm")
    if build is not None:
        build = _vec3(build, "build_volume_mm")
        if np.any(build <= 0):
            raise ValueError("build_volume_mm must be three positive numbers")
    overhang_deg = _num(ctx.params, "overhang_deg", 45.0, 0.0, 89.9)
    min_wall = _num(ctx.params, "min_wall_mm", 0.8, 1e-6, 1e4)
    samples = _num(ctx.params, "samples", 1000, 1, MAX_SAMPLES, integer=True)
    if len(ctx.names) != 1:
        raise ValueError("this operation takes exactly one mesh file")
    solid = ctx.solid(ctx.names[0])
    t = solid.topo
    findings = []

    def find(check, severity, message, **extra):
        findings.append({"check": check, "severity": severity, "message": message, **extra})

    if not t["watertight"] or not t["winding_consistent"]:
        find("watertight", "error", "the mesh is not closed: %d boundary, %d non-manifold and "
             "%d inconsistent edges" % (t["boundary_edges"], t["nonmanifold_edges"],
                                         t["inconsistent_edges"]))
    elif t["orientation"] == "inward":
        find("orientation", "warning", "normals point inward; most slicers flip them")
    if t["degenerate_triangles"]:
        find("degenerate", "info", "%d zero-area triangles" % t["degenerate_triangles"])
    si = geom.self_intersections(solid.v, solid.f)
    if si["checked"] and si["pairs"]:
        find("self_intersection", "warning", "%d triangle pairs cross or touch" % si["pairs"])

    eps, scale = _tolerance(solid)
    ztol = 1e-6 * scale + 1e-9
    tris = solid.tris
    z = tris[:, :, 2]
    zmin = float(solid.v[:, 2].min())
    normals = geom.face_normals(tris) * solid.sign
    areas = geom.face_areas(tris)
    bed = np.all(z <= zmin + ztol, axis=1) & (normals[:, 2] < 0)
    contact = float(areas[bed].sum())
    if zmin > ztol or zmin < -ztol:
        find("bed_offset", "info", "the lowest point is at z = %.4g mm; slicers place it "
             "on the bed" % zmin)
    if contact <= 1e-9 * scale * scale:
        find("bed_contact", "error", "no flat face touches the bed (it rests on a point or "
             "an edge); add a flat base, a brim or supports")

    down = np.clip(-normals[:, 2], -1.0, 1.0)
    angle = np.degrees(np.arcsin(down))
    over = np.flatnonzero((angle > overhang_deg + 1e-9) & ~bed & (areas > 0))
    regions = []
    for group in geom.face_components(solid.f, over):
        b = geom.bounds(tris[group].reshape(-1, 3))
        regions.append({"area_mm2": float(areas[group].sum()), "bounds": b,
                        "lowest_z_mm": b["min"][2]})
    regions.sort(key=lambda r: -r["area_mm2"])
    over_area = float(areas[over].sum())
    if over_area > 0:
        find("overhang", "warning", "%.4g mm2 of surface overhangs more than %g degrees from "
             "vertical in %d region(s)" % (over_area, overhang_deg, len(regions)))

    floating = []
    for sh in t["shell_details"]:
        if sh["closed"] and sh["volume_mm3"] is not None and sh["volume_mm3"] * solid.sign < 0:
            continue
        if sh["bounds"]["min"][2] > zmin + ztol:
            floating.append(sh["bounds"]["min"][2])
    if floating:
        find("floating_shell", "warning", "%d shell(s) start above the bed (lowest at z = %.4g "
             "mm); they need support unless they rest on another shell"
             % (len(floating), min(floating)))

    thickness = None
    if solid.closed:
        thickness = _thickness_of(solid, samples, min_wall)
        if thickness["min_mm"] is not None and thickness["min_mm"] < min_wall:
            find("thin_wall", "warning", "walls down to %.4g mm, below %g mm"
                 % (thickness["min_mm"], min_wall))

    size = np.asarray(t["bounds"]["size"])
    build_report = None
    if build is not None:
        fits = bool(np.all(size <= build + 1e-9))
        build_report = {"limit_mm": build.tolist(), "size_mm": size.tolist(), "fits": fits}
        if not fits:
            find("build_volume", "error", "the part (%.4g x %.4g x %.4g mm) is larger than the "
                 "build volume as placed" % tuple(size))
    order = {"error": 0, "warning": 1, "info": 2}
    findings.sort(key=lambda f: order[f["severity"]])
    ctx.note("overhang angle is measured from vertical; faces on the bed are not overhangs")
    ctx.note("the build volume is checked as placed, without trying rotations")
    ctx.note("thickness is sampled along inward normals; a thinner spot between samples "
             "can be missed")
    return {
        "inputs": [ctx.body(solid.name).summary()],
        "ok": not any(f["severity"] == "error" for f in findings),
        "findings": findings,
        "mesh": {k: t[k] for k in ("triangles", "watertight", "winding_consistent",
                                   "orientation", "shells", "volume_mm3", "area_mm2", "bounds")},
        "bed": {"min_z_mm": zmin, "contact_area_mm2": contact},
        "overhangs": {"threshold_deg": overhang_deg, "area_mm2": over_area,
                      "regions_total": len(regions), "regions": regions[:20]},
        "thickness": thickness,
        "build_volume": build_report,
    }


# ----------------------------------------------------------------- compare

MAX_COMPARE_SAMPLES = 20000
MAX_COMPARE_VERTICES = 20000


def _deviation(src, dst, samples):
    pts, _, _ = geom.sample_surface(src.tris, samples, seed=1)
    verts = src.v
    if len(verts) > MAX_COMPARE_VERTICES:
        pick = np.random.default_rng(2).choice(len(verts), MAX_COMPARE_VERTICES, replace=False)
        verts = verts[np.sort(pick)]
    pts = np.vstack([verts, pts])
    d, _, _ = geom.points_to_mesh(pts, dst.tset)
    return {"max_mm": float(d.max()), "mean_mm": float(d.mean()),
            "rms_mm": float(math.sqrt((d * d).mean())), "points": int(len(d))}


def _compare(ctx):
    ctx.allow("old", "new", "tolerance_mm", "samples")
    tol = _num(ctx.params, "tolerance_mm", 0.001, 1e-9, 1e3)
    samples = _num(ctx.params, "samples", 2000, 1, MAX_COMPARE_SAMPLES, integer=True)
    old, new = ctx.pair("old", "new")
    to, tn = old.topo, new.topo
    delta = {
        "volume_mm3": (tn["volume_mm3"] - to["volume_mm3"]
                       if tn["volume_mm3"] is not None and to["volume_mm3"] is not None else None),
        "area_mm2": tn["area_mm2"] - to["area_mm2"],
        "bounds_min": (np.array(tn["bounds"]["min"]) - to["bounds"]["min"]).tolist(),
        "bounds_max": (np.array(tn["bounds"]["max"]) - to["bounds"]["max"]).tolist(),
        "size": (np.array(tn["bounds"]["size"]) - to["bounds"]["size"]).tolist(),
        "triangles": int(len(new.f) - len(old.f)),
    }
    o2n = _deviation(old, new, samples)
    n2o = _deviation(new, old, samples)
    deviation = {"old_to_new": o2n, "new_to_old": n2o,
                 "max_mm": max(o2n["max_mm"], n2o["max_mm"]),
                 "method": "exact distances from every vertex (up to %d) and %d area-weighted "
                           "samples to the other surface; the maximum is a lower bound of the "
                           "true largest deviation" % (MAX_COMPARE_VERTICES, samples)}
    volumes = None
    regions = None
    _, scale = _tolerance(old, new)
    if old.manifold is not None and new.manifold is not None:
        added = new.manifold - old.manifold
        removed = old.manifold - new.manifold
        volumes = {"old_mm3": float(old.manifold.volume()), "new_mm3": float(new.manifold.volume()),
                   "added_mm3": max(float(added.volume()), 0.0),
                   "removed_mm3": max(float(removed.volume()), 0.0)}
        floor = max(1e-9 * scale ** 3, tol ** 3)
        regions = []
        for kind, m in (("added", added), ("removed", removed)):
            for piece in m.decompose():
                vol = float(piece.volume())
                if vol > floor:
                    regions.append({"kind": kind, "volume_mm3": vol,
                                    "bounds": geom.manifold_bounds(piece)})
        regions.sort(key=lambda r: -r["volume_mm3"])
        regions = regions[:20]
    else:
        ctx.note("a mesh is open: no added or removed volumes")
    sampled = deviation["max_mm"] <= tol
    if volumes is not None:
        sampled = sampled and (volumes["added_mm3"] + volumes["removed_mm3"]
                               <= tol * max(to["area_mm2"], tn["area_mm2"]))
    to_t, tn_t = old.tris, new.tris
    verified = bool(sampled and geom.triangles_match(to_t, tn_t, tol)
                    and geom.triangles_match(tn_t, to_t, tol))
    # True only when proved; False only when a measured deviation proves a
    # difference; otherwise the samples agree but nothing is proved.
    identical = True if verified else (False if deviation["max_mm"] > tol else None)
    if identical is None:
        ctx.note("the meshes agree at every sampled point but are not verified identical: "
                 "their triangles do not pair up within the tolerance")
    identity = {"verified": verified, "sampled_agreement": bool(sampled),
                "method": "verified when every triangle of each mesh has one in the other "
                          "with its corners within the tolerance, so every surface point "
                          "is; sampled agreement covers only the vertices and samples"}
    return {"inputs": [ctx.body(old.name).summary(), ctx.body(new.name).summary()],
            "old": old.name, "new": new.name, "tolerance_mm": tol,
            "identical": identical, "identity": identity, "delta": delta,
            "volumes": volumes, "deviation": deviation, "changed_regions": regions}


# --------------------------------------------------------------- reference

_VIEWS = {
    "front": ((1, 0, 0), (0, 0, 1)),
    "back": ((-1, 0, 0), (0, 0, 1)),
    "right": ((0, 1, 0), (0, 0, 1)),
    "left": ((0, -1, 0), (0, 0, 1)),
    "top": ((1, 0, 0), (0, 1, 0)),
    "bottom": ((1, 0, 0), (0, -1, 0)),
}
IMAGE_FORMATS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG"}
MAX_IMAGE_PIXELS = 40_000_000
MAX_IMAGE_SIDE = 16384


def _image_format(name):
    lower = name.lower()
    for ext, fmt in IMAGE_FORMATS.items():
        if lower.endswith(ext):
            return fmt
    return None


def _read_image(path, fmt):
    from PIL import Image, UnidentifiedImageError

    errors = (UnidentifiedImageError, OSError, SyntaxError, ValueError,
              Image.DecompressionBombError, Image.DecompressionBombWarning)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path, formats=[fmt]) as im:
                w, h = im.size
                if w > MAX_IMAGE_SIDE or h > MAX_IMAGE_SIDE or w * h > MAX_IMAGE_PIXELS:
                    raise ValueError("reference image is too large")
                im.verify()
            with Image.open(path, formats=[fmt]) as im:
                im.load()
                return im.copy()
    except errors:
        raise ValueError("reference image could not be read as %s" % fmt) from None


def _otsu(gray):
    hist = np.bincount(gray.reshape(-1), minlength=256).astype(np.float64)
    total = hist.sum()
    levels = np.arange(256)
    w0 = np.cumsum(hist)
    w1 = total - w0
    m0 = np.cumsum(hist * levels)
    mt = m0[-1]
    with np.errstate(divide="ignore", invalid="ignore"):
        between = (mt * w0 / total - m0) ** 2 / (w0 * w1)
    between[(w0 == 0) | (w1 == 0)] = -1
    k = int(np.argmax(between))
    return None if between[k] <= 0 else k


def _foreground(im):
    bands = im.getbands()
    if "A" in bands or (im.mode == "P" and "transparency" in im.info):
        alpha = np.asarray(im.convert("RGBA"))[:, :, 3]
        if alpha.min() < 128 <= alpha.max():
            return alpha >= 128, "alpha"
    gray = np.asarray(im.convert("L"))
    k = _otsu(gray)
    if k is None:
        raise ValueError("reference image has no foreground")
    border = np.concatenate([gray[0], gray[-1], gray[:, 0], gray[:, -1]])
    light_bg = np.mean(border > k) >= 0.5
    mask = gray <= k if light_bg else gray > k
    if not mask.any() or mask.all():
        raise ValueError("reference image has no foreground")
    return mask, ("dark" if light_bg else "light")


def _project(tris, view):
    right, up = (np.array(x, dtype=np.float64) for x in _VIEWS[view])
    return np.stack([tris @ right, tris @ up], axis=-1)


def _raster(flat, frame, size, solid):
    """Fill projected triangles (n, 3, 2 in mm) into a boolean mask."""
    from PIL import Image, ImageDraw

    (u0, v1, pm, pad) = frame
    w, h = size
    img = Image.new("1", (w, h), 0)
    draw = ImageDraw.Draw(img)
    px = (flat[:, :, 0] - u0) / pm + pad - 0.5
    py = (v1 - flat[:, :, 1]) / pm + pad - 0.5
    e1 = flat[:, 1] - flat[:, 0]
    e2 = flat[:, 2] - flat[:, 0]
    cross = e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0]
    keep = cross > 0 if solid else cross != 0
    for x, y in zip(px[keep], py[keep]):
        draw.polygon([(x[0], y[0]), (x[1], y[1]), (x[2], y[2])], fill=1)
    return np.asarray(img, dtype=bool)


def _outline(mask):
    from scipy.ndimage import binary_erosion

    return mask & ~binary_erosion(mask, border_value=0)


def _write_png(ctx, name, array):
    from PIL import Image

    path = ctx.out_dir / name
    Image.fromarray(array).save(path, format="PNG")
    with Image.open(path, formats=["PNG"]) as im:
        im.verify()
    with Image.open(path, formats=["PNG"]) as im:
        im.load()
        w, h = im.size
    data = path.read_bytes()
    return {"name": name, "bytes": len(data), "width": w, "height": h,
            "sha256": hashlib.sha256(data).hexdigest()}


def _reference(ctx):
    ctx.allow("mesh", "reference", "view", "resolution")
    view = ctx.params.get("view", "front")
    if view not in _VIEWS:
        raise ValueError("view must be front, back, left, right, top or bottom")
    resolution = _num(ctx.params, "resolution", 512, 32, 2048, integer=True)
    mesh_name = ctx.params.get("mesh")
    ref_name = ctx.params.get("reference")
    if mesh_name is None and ref_name is None:
        if len(ctx.names) != 2:
            raise ValueError("send a mesh and a reference (image or mesh), in that order")
        mesh_name, ref_name = ctx.names
    if (mesh_name not in ctx.inputs or ref_name not in ctx.inputs or mesh_name == ref_name
            or mesh_io.file_format(mesh_name) is None):
        raise ValueError("mesh and reference must name two different files that were sent")
    solid = ctx.solid(mesh_name)
    flat = _project(solid.outward_tris(), view)
    pts = flat.reshape(-1, 2)
    mlo, mhi = pts.min(0), pts.max(0)
    msize = mhi - mlo
    if np.any(msize <= 1e-9 * solid.scale):
        raise ValueError("the mesh has no extent in this view")
    out = {"inputs": [ctx.body(mesh_name).summary()], "mesh": mesh_name, "reference": ref_name,
           "view": view, "resolution": resolution}
    img_fmt = _image_format(ref_name)
    if img_fmt is not None:
        im = _read_image(pathlib.Path(ctx.inputs[ref_name]), img_fmt)
        rmask, kind = _foreground(im)
        out["inputs"].append({"name": ref_name, "format": img_fmt.lower(),
                              "width": im.size[0], "height": im.size[1]})
        ys, xs = np.nonzero(rmask)
        crop = rmask[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
        rh, rw = crop.shape
        s = math.sqrt(msize[0] * msize[1] / (rw * rh))
        centre = (mlo + mhi) / 2
        rlo = centre - np.array([rw, rh]) * s / 2
        rhi = centre + np.array([rw, rh]) * s / 2
        lo, hi = np.minimum(mlo, rlo), np.maximum(mhi, rhi)
        out["reference_kind"] = "image"
        out["foreground"] = kind
        out["aspect"] = {"mesh": float(msize[1] / msize[0]), "reference": rh / rw}
    elif mesh_io.file_format(ref_name) is not None:
        other = ctx.solid(ref_name)
        out["inputs"].append(ctx.body(ref_name).summary())
        rflat = _project(other.outward_tris(), view)
        rpts = rflat.reshape(-1, 2)
        rlo, rhi = rpts.min(0), rpts.max(0)
        lo, hi = np.minimum(mlo, rlo), np.maximum(mhi, rhi)
        out["reference_kind"] = "mesh"
        rsize = rhi - rlo
        out["aspect"] = {"mesh": float(msize[1] / msize[0]),
                         "reference": float(rsize[1] / max(rsize[0], 1e-300))}
    else:
        raise ValueError("the reference must be a PNG or JPEG image or a mesh")
    pad = 2
    pm = float(max(hi - lo)) / resolution
    w = int(math.ceil((hi[0] - lo[0]) / pm)) + 2 * pad
    h = int(math.ceil((hi[1] - lo[1]) / pm)) + 2 * pad
    frame = (float(lo[0]), float(hi[1]), pm, pad)
    mask = _raster(flat, frame, (w, h), solid.closed)
    if img_fmt is not None:
        from PIL import Image

        tw = max(1, int(round(rw * s / pm)))
        th = max(1, int(round(rh * s / pm)))
        small = Image.fromarray(crop.astype(np.uint8) * 255).resize(
            (tw, th), Image.BILINEAR)
        ref = np.zeros((h, w), dtype=bool)
        x0 = int(round((rlo[0] - lo[0]) / pm + pad))
        y0 = int(round((hi[1] - rhi[1]) / pm + pad))
        part = np.asarray(small) >= 128
        ys0, xs0 = max(y0, 0), max(x0, 0)
        ye, xe = min(y0 + th, h), min(x0 + tw, w)
        ref[ys0:ye, xs0:xe] = part[ys0 - y0:ye - y0, xs0 - x0:xe - x0]
        ctx.note("the reference image is scaled uniformly to the area of the mesh's bounding "
                 "box in this view and centred on it; deviations are in that scale")
    else:
        ref = _raster(rflat, frame, (w, h), other.closed)
    both = mask & ref
    union = mask | ref
    iou = float(both.sum() / max(union.sum(), 1))
    from scipy.ndimage import distance_transform_edt

    oa, ob = _outline(mask), _outline(ref)
    da = distance_transform_edt(~ob)[oa] * pm
    db = distance_transform_edt(~oa)[ob] * pm
    dev = np.concatenate([da, db])
    out.update({
        "pixel_mm": pm, "iou": iou,
        "areas_px": {"mesh": int(mask.sum()), "reference": int(ref.sum()),
                     "overlap": int(both.sum())},
        "outline_deviation_mm": {"max": float(dev.max()) if len(dev) else 0.0,
                                 "mean": float(dev.mean()) if len(dev) else 0.0},
    })
    sil = np.where(mask, 0, 255).astype(np.uint8)
    over = np.full((h, w, 3), 255, dtype=np.uint8)
    over[mask & ~ref] = (220, 40, 40)
    over[ref & ~mask] = (40, 90, 220)
    over[both] = (60, 60, 60)
    out["files"] = [_write_png(ctx, "silhouette.png", sil),
                    _write_png(ctx, "overlay.png", over)]
    ctx.note("silhouettes are orthographic and rasterised at pixel_mm; edges are accurate "
             "to about one pixel")
    ctx.note("overlay.png: grey both, red mesh only, blue reference only")
    return out


_HANDLERS = {
    "geometry_inspect": _inspect,
    "geometry_measure": _measure,
    "geometry_clearance": _clearance,
    "geometry_collision": _collision,
    "geometry_assembly": _assembly,
    "geometry_thickness": _thickness,
    "geometry_printability": _printability,
    "geometry_compare": _compare,
    "geometry_reference": _reference,
}
