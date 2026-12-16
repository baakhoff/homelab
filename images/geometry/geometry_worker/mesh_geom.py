"""Geometric kernels for the mesh engine.

Everything here works on plain numpy arrays in millimetres: vertices (V, 3),
faces (F, 3) and triangle stacks (N, 3, 3). Searches use scipy k-d trees;
the per-pair tests are exact formulas evaluated in float64, so a distance
reported as exact is exact to floating point, and anything estimated from
samples says so with its bound.
"""

import math

import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import connected_components
from scipy.spatial import cKDTree

PAIR_CHUNK = 200_000


class TooComplex(Exception):
    """A bounded search would exceed its work limit."""


# ------------------------------------------------------------------ basics

def bounds(v):
    lo = v.min(0)
    hi = v.max(0)
    return {"min": lo.tolist(), "max": hi.tolist(), "size": (hi - lo).tolist(),
            "center": ((lo + hi) / 2).tolist()}


def scale_of(v):
    if len(v) == 0:
        return 1.0
    return float(max(np.linalg.norm(v.max(0) - v.min(0)), 1e-9))


def face_cross(tris):
    return np.cross(tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0])


def face_areas(tris):
    return 0.5 * np.linalg.norm(face_cross(tris), axis=1)


def face_normals(tris):
    n = face_cross(tris)
    length = np.linalg.norm(n, axis=1)
    out = np.zeros_like(n)
    ok = length > 0
    out[ok] = n[ok] / length[ok, None]
    return out


def rotation_matrix(axis, degrees):
    axis = np.asarray(axis, dtype=np.float64)
    norm = np.linalg.norm(axis)
    if not np.isfinite(norm) or norm < 1e-12:
        raise ValueError("rotation axis must be a non-zero vector")
    x, y, z = axis / norm
    a = math.radians(degrees)
    c, s, t = math.cos(a), math.sin(a), 1 - math.cos(a)
    return np.array([
        [t * x * x + c, t * x * y - s * z, t * x * z + s * y],
        [t * x * y + s * z, t * y * y + c, t * y * z - s * x],
        [t * x * z - s * y, t * y * z + s * x, t * z * z + c],
    ])


def check_proper_rotation(m):
    m = np.asarray(m, dtype=np.float64)
    if m.shape != (3, 3) or not np.all(np.isfinite(m)):
        raise ValueError("rotation matrix must be 3 x 3 finite numbers")
    if not np.allclose(m @ m.T, np.eye(3), atol=1e-6) or abs(np.linalg.det(m) - 1) > 1e-6:
        raise ValueError("rotation matrix must be a proper rotation (orthonormal, det +1)")
    return m


# ---------------------------------------------------------------- topology

def topology(v, f):
    """Edges, shells, orientation, volume and Euler numbers of a welded mesh."""
    nv = len(v)
    tris = v[f]
    scale = scale_of(v)
    origin = (v.min(0) + v.max(0)) / 2 if nv else np.zeros(3)
    index_degenerate = (f[:, 0] == f[:, 1]) | (f[:, 1] == f[:, 2]) | (f[:, 0] == f[:, 2])
    cross = face_cross(tris)
    dbl_area = np.linalg.norm(cross, axis=1)
    zero_area = dbl_area <= 1e-12 * scale * scale
    good = ~index_degenerate
    fg = f[good]

    srt = np.sort(fg, axis=1)
    if len(srt):
        _, dup_counts = np.unique(srt, axis=0, return_counts=True)
        duplicates = int((dup_counts - 1).sum())
    else:
        duplicates = 0

    he = np.stack([fg[:, [0, 1]], fg[:, [1, 2]], fg[:, [2, 0]]], axis=1).reshape(-1, 2)
    lo = he.min(1)
    hi = he.max(1)
    key = lo * max(nv, 1) + hi
    ukey, inv, cnt = np.unique(key, return_inverse=True, return_counts=True)
    fwd = np.bincount(inv, weights=(he[:, 0] < he[:, 1]).astype(np.float64),
                      minlength=len(ukey))
    boundary = cnt == 1
    nonmanifold = cnt > 2
    inconsistent = (cnt == 2) & (fwd != 1)

    # shells: vertex components joined by the edges of usable faces
    if len(he):
        adj = coo_matrix((np.ones(len(he), dtype=np.int8), (he[:, 0], he[:, 1])),
                         shape=(nv, nv))
        _, labels = connected_components(adj, directed=False)
    else:
        labels = np.arange(nv)
    face_shell = labels[fg[:, 0]] if len(fg) else np.zeros(0, np.int64)
    shell_ids, face_shell = np.unique(face_shell, return_inverse=True)
    nshell = len(shell_ids)
    edge_vertex = (ukey // max(nv, 1)).astype(np.int64)
    edge_shell_raw = labels[edge_vertex]
    edge_shell = np.searchsorted(shell_ids, edge_shell_raw)

    rel = tris[good] - origin
    tet6 = np.einsum("ij,ij->i", rel[:, 0], np.cross(rel[:, 1], rel[:, 2]))
    area = 0.5 * dbl_area[good]

    sh_faces = np.bincount(face_shell, minlength=nshell)
    sh_vol = np.bincount(face_shell, weights=tet6, minlength=nshell) / 6.0
    sh_area = np.bincount(face_shell, weights=area, minlength=nshell)
    sh_edges = np.bincount(edge_shell, minlength=nshell)
    sh_boundary = np.bincount(edge_shell, weights=boundary.astype(float), minlength=nshell)
    sh_nonman = np.bincount(edge_shell, weights=nonmanifold.astype(float), minlength=nshell)
    sh_incons = np.bincount(edge_shell, weights=inconsistent.astype(float), minlength=nshell)
    used = np.unique(fg.reshape(-1))
    sh_verts = np.bincount(np.searchsorted(shell_ids, labels[used]), minlength=nshell)

    watertight = bool(len(fg) > 0 and not boundary.any() and not nonmanifold.any())
    consistent = bool(not inconsistent.any())
    signed_volume = float(tet6.sum() / 6.0)
    closed = watertight and consistent
    if closed and signed_volume > 0:
        orientation = "outward"
    elif closed and signed_volume < 0:
        orientation = "inward"
    else:
        orientation = "undetermined"

    centroid = None
    if closed and abs(signed_volume) > 0:
        cent = (rel[:, 0] + rel[:, 1] + rel[:, 2]) / 4.0
        centroid = (origin + (cent * tet6[:, None]).sum(0) / tet6.sum()).tolist()

    shells = []
    order = np.argsort(-sh_faces, kind="stable")
    for s in order:
        s_closed = bool(sh_boundary[s] == 0 and sh_nonman[s] == 0 and sh_incons[s] == 0)
        chi = int(sh_verts[s] - sh_edges[s] + sh_faces[s])
        sel = face_shell == s
        sv = tris[good][sel].reshape(-1, 3)
        shells.append({
            "triangles": int(sh_faces[s]),
            "closed": s_closed,
            "volume_mm3": float(sh_vol[s]) if s_closed else None,
            "area_mm2": float(sh_area[s]),
            "bounds": bounds(sv),
            "euler": chi,
            "genus": (2 - chi) // 2 if s_closed and chi % 2 == 0 else None,
        })
    genus = None
    if closed and all(s["genus"] is not None for s in shells):
        genus = int(sum(s["genus"] for s in shells))

    return {
        "vertices": int(nv),
        "triangles": int(len(f)),
        "bounds": bounds(v),
        "area_mm2": float(0.5 * dbl_area.sum()),
        "volume_mm3": abs(signed_volume) if closed else None,
        "signed_volume_mm3": signed_volume,
        "centroid": centroid,
        "watertight": watertight,
        "winding_consistent": consistent,
        "orientation": orientation,
        "boundary_edges": int(boundary.sum()),
        "nonmanifold_edges": int(nonmanifold.sum()),
        "inconsistent_edges": int(inconsistent.sum()),
        "degenerate_triangles": int((index_degenerate | zero_area).sum()),
        "duplicate_triangles": duplicates,
        "shells": int(nshell),
        "euler_characteristic": int(len(used) - len(ukey) + len(fg)),
        "genus": genus,
        "shell_details": shells,
        "_face_shell": face_shell,
        "_good": good,
    }


# ----------------------------------------------------------- spatial index
#
# Box-pair search with scipy k-d trees. Boxes are grouped by size (powers of
# two of their largest half-extent); within a pair of groups, two boxes can
# only overlap if their centres are within the sum of the groups' largest
# half-extents in the max-norm, which a k-d tree answers. Each candidate is
# then checked exactly. (rtree's bulk query was not used: in rtree 1.4.1 it
# fails with numpy 1.x once a query returns more hits than its first buffer.)


def _size_groups(mins, maxs):
    half = (maxs - mins) / 2.0
    m = half.max(1)
    centre = (mins + maxs) / 2.0
    level = np.floor(np.log2(np.maximum(m, 1e-12))).astype(np.int64)
    groups = []
    for lv in np.unique(level):
        idx = np.flatnonzero(level == lv)
        groups.append((idx, cKDTree(centre[idx]), float(m[idx].max())))
    return groups


def box_pairs(mins_a, maxs_a, mins_b=None, maxs_b=None, max_pairs=30_000_000,
              groups_a=None, groups_b=None):
    """Yield (i, j) index arrays of boxes of A and B that overlap (closed).

    With only A given, yields pairs i < j within A. Raises TooComplex when the
    candidate count passes max_pairs. Precomputed size groups may be passed
    for boxes that do not change.
    """
    same = mins_b is None
    if same:
        mins_b, maxs_b = mins_a, maxs_a
    if len(mins_a) == 0 or len(mins_b) == 0:
        return
    ga = groups_a if groups_a is not None else _size_groups(mins_a, maxs_a)
    if same:
        gb = ga
    else:
        gb = groups_b if groups_b is not None else _size_groups(mins_b, maxs_b)
    total = 0
    for x, (ia, ta, ma) in enumerate(ga):
        for y, (ib, tb, mb) in enumerate(gb):
            if same and y < x:
                continue
            r = (ma + mb) * (1 + 1e-9) + 1e-12
            n = int(ta.count_neighbors(tb, r, p=np.inf))
            total += n
            if total > max_pairs:
                raise TooComplex()
            if n == 0:
                continue
            res = ta.sparse_distance_matrix(tb, r, p=np.inf, output_type="ndarray")
            i = ia[res["i"]]
            j = ib[res["j"]]
            if same and x == y:
                keep = i < j
                i, j = i[keep], j[keep]
            elif same:
                # Different size groups: each unordered pair is met exactly
                # once here, so order it instead of dropping half.
                i, j = np.minimum(i, j), np.maximum(i, j)
            for s in range(0, len(i), PAIR_CHUNK):
                ci, cj = i[s:s + PAIR_CHUNK], j[s:s + PAIR_CHUNK]
                ok = np.all((mins_a[ci] <= maxs_b[cj]) & (mins_b[cj] <= maxs_a[ci]), axis=1)
                if ok.any():
                    yield ci[ok], cj[ok]


# ----------------------------------------------------- triangle-pair tests

def tri_tri_overlap(a, b, eps):
    """Separating-axis test for triangle pairs; True where they touch or cross.

    a, b: (n, 3, 3). eps: absolute tolerance, scalar or (n,). Touching counts
    as overlapping.
    """
    n = len(a)
    if n == 0:
        return np.zeros(0, dtype=bool)
    ea = np.roll(a, -1, axis=1) - a
    eb = np.roll(b, -1, axis=1) - b
    na = np.cross(ea[:, 0], ea[:, 1])
    nb = np.cross(eb[:, 0], eb[:, 1])
    axes = np.concatenate([
        na[:, None], nb[:, None],
        np.cross(ea[:, :, None, :], eb[:, None, :, :]).reshape(n, 9, 3),
        np.cross(na[:, None, :], ea), np.cross(nb[:, None, :], eb)], axis=1)
    length = np.linalg.norm(axes, axis=2)
    size = np.maximum(np.abs(ea).max((1, 2)), np.abs(eb).max((1, 2)))
    valid = length > 1e-14 * np.maximum(size, 1e-300)[:, None] ** 2
    unit = axes / np.where(valid, length, 1.0)[:, :, None]
    pa = np.einsum("nvk,nak->nva", a, unit)
    pb = np.einsum("nvk,nak->nva", b, unit)
    e = np.broadcast_to(np.asarray(eps, dtype=np.float64), (n,))[:, None]
    sep = (pa.max(1) < pb.min(1) - e) | (pb.max(1) < pa.min(1) - e)
    return ~(sep & valid).any(1)


def self_intersections(v, f, max_triangles=500_000, max_pairs=30_000_000, examples=10):
    """Pairs of non-adjacent triangles of one mesh that touch or cross."""
    keep = ~((f[:, 0] == f[:, 1]) | (f[:, 1] == f[:, 2]) | (f[:, 0] == f[:, 2]))
    fk = f[keep]
    tris = v[fk]
    if len(tris) > max_triangles:
        return {"checked": False, "reason": "more than %d triangles" % max_triangles,
                "pairs": None, "examples": []}
    coord = float(np.abs(v).max()) if len(v) else 1.0
    pad = 1e-12 * coord + 1e-9 * scale_of(v)
    mins = tris.min(1) - pad
    maxs = tris.max(1) + pad
    hits = 0
    found = []
    try:
        for qi, ti in box_pairs(mins, maxs, max_pairs=max_pairs):
            for s in range(0, len(qi), PAIR_CHUNK):
                i, j = qi[s:s + PAIR_CHUNK], ti[s:s + PAIR_CHUNK]
                fi, fj = fk[i], fk[j]
                shared = (fi[:, :, None] == fj[:, None, :]).sum((1, 2))
                a, b = tris[i].copy(), tris[j].copy()
                size = np.maximum(np.ptp(a, 1).max(1), np.ptp(b, 1).max(1))
                one = shared == 1
                for t in (a, b):
                    t[one] += (t[one].mean(1, keepdims=True) - t[one]) * 1e-5
                eps = 1e-12 * coord + 1e-9 * size
                test = shared <= 1
                hit = np.zeros(len(i), dtype=bool)
                hit[test] = tri_tri_overlap(a[test], b[test], eps[test])
                hits += int(hit.sum())
                if len(found) < examples and hit.any():
                    k = np.flatnonzero(hit)[:WITNESS_TRIES]
                    pa, _, ok = meeting_points(a[k], b[k], 2 * eps[k])
                    found.extend(p.tolist() for p in pa[ok][:examples - len(found)])
    except TooComplex:
        return {"checked": False, "reason": "too many candidate pairs", "pairs": None,
                "examples": []}
    return {"checked": True, "pairs": hits, "examples": found}


# ------------------------------------------------------ closest-point kernels

def _dot(a, b):
    return np.einsum("ij,ij->i", a, b)


def closest_on_segment(p, a, b):
    ab = b - a
    denom = _dot(ab, ab)
    t = np.where(denom > 0, _dot(p - a, ab) / np.where(denom > 0, denom, 1.0), 0.0)
    return a + np.clip(t, 0.0, 1.0)[:, None] * ab


def closest_on_triangle(p, a, b, c):
    """Closest points on triangles (a, b, c) to points p; all (n, 3)."""
    n = len(p)
    out = np.empty((n, 3))
    todo = np.ones(n, dtype=bool)
    ab, ac, ap = b - a, c - a, p - a
    d1, d2 = _dot(ab, ap), _dot(ac, ap)
    m = (d1 <= 0) & (d2 <= 0)
    out[m] = a[m]
    todo &= ~m
    bp = p - b
    d3, d4 = _dot(ab, bp), _dot(ac, bp)
    m = todo & (d3 >= 0) & (d4 <= d3)
    out[m] = b[m]
    todo &= ~m
    vc = d1 * d4 - d3 * d2
    m = todo & (vc <= 0) & (d1 >= 0) & (d3 <= 0)
    if m.any():
        v = d1[m] / (d1[m] - d3[m])
        out[m] = a[m] + v[:, None] * ab[m]
    todo &= ~m
    cp = p - c
    d5, d6 = _dot(ab, cp), _dot(ac, cp)
    m = todo & (d6 >= 0) & (d5 <= d6)
    out[m] = c[m]
    todo &= ~m
    vb = d5 * d2 - d1 * d6
    m = todo & (vb <= 0) & (d2 >= 0) & (d6 <= 0)
    if m.any():
        w = d2[m] / (d2[m] - d6[m])
        out[m] = a[m] + w[:, None] * ac[m]
    todo &= ~m
    va = d3 * d6 - d5 * d4
    m = todo & (va <= 0) & ((d4 - d3) >= 0) & ((d5 - d6) >= 0)
    if m.any():
        w = (d4[m] - d3[m]) / ((d4[m] - d3[m]) + (d5[m] - d6[m]))
        out[m] = b[m] + w[:, None] * (c[m] - b[m])
    todo &= ~m
    denom = va + vb + vc
    m = todo & (denom != 0)
    if m.any():
        v = vb[m] / denom[m]
        w = vc[m] / denom[m]
        out[m] = a[m] + v[:, None] * ab[m] + w[:, None] * ac[m]
    todo &= ~m
    if todo.any():  # degenerate triangles: nearest of the three edges
        q = p[todo]
        cands = [closest_on_segment(q, x[todo], y[todo]) for x, y in ((a, b), (b, c), (c, a))]
        dist = np.stack([np.linalg.norm(q - k, axis=1) for k in cands], 1)
        pick = dist.argmin(1)
        out[todo] = np.stack(cands, 1)[np.arange(len(q)), pick]
    return out


def segment_segment(p1, q1, p2, q2):
    """Closest points between segments p1-q1 and p2-q2; all (n, 3)."""
    d1, d2, r = q1 - p1, q2 - p2, p1 - p2
    a, e, f = _dot(d1, d1), _dot(d2, d2), _dot(d2, r)
    c, b = _dot(d1, r), _dot(d1, d2)
    tiny = 1e-300
    denom = a * e - b * b
    s = np.where(denom > 1e-14 * np.maximum(a * e, tiny),
                 np.clip((b * f - c * e) / np.where(denom > 0, denom, 1.0), 0, 1), 0.0)
    t = np.where(e > tiny, (b * s + f) / np.where(e > tiny, e, 1.0), 0.0)
    low, high = t < 0, t > 1
    t = np.clip(t, 0, 1)
    safe_a = np.where(a > tiny, a, 1.0)
    s = np.where(low, np.clip(-c / safe_a, 0, 1), s)
    s = np.where(high, np.clip((b - c) / safe_a, 0, 1), s)
    deg_a, deg_e = a <= tiny, e <= tiny
    s = np.where(deg_a, 0.0, s)
    t = np.where(deg_a & ~deg_e, np.clip(f / np.where(e > tiny, e, 1.0), 0, 1), t)
    s = np.where(deg_e & ~deg_a, np.clip(-c / safe_a, 0, 1), s)
    t = np.where(deg_e, 0.0, t)
    return p1 + s[:, None] * d1, p2 + t[:, None] * d2


def tri_tri_distance(A, B):
    """Distance and closest points between triangle pairs that do not cross.

    A, B: (n, 3, 3). Checks the six vertex-to-triangle and nine edge-to-edge
    cases, which contain the minimum for any two disjoint triangles.
    """
    n = len(A)
    best = np.full(n, np.inf)
    pa = np.zeros((n, 3))
    pb = np.zeros((n, 3))

    def take(x, y):
        d = np.linalg.norm(x - y, axis=1)
        m = d < best
        best[m] = d[m]
        pa[m] = x[m]
        pb[m] = y[m]

    for i in range(3):
        take(A[:, i], closest_on_triangle(A[:, i], B[:, 0], B[:, 1], B[:, 2]))
        take(closest_on_triangle(B[:, i], A[:, 0], A[:, 1], A[:, 2]), B[:, i])
    for i in range(3):
        for j in range(3):
            x, y = segment_segment(A[:, i], A[:, (i + 1) % 3], B[:, j], B[:, (j + 1) % 3])
            take(x, y)
    return best, pa, pb


def segment_triangle(p, q, a, b, c):
    """Where segments p-q pass through triangles (a, b, c): (points, hit)."""
    d = q - p
    e1, e2 = b - a, c - a
    h = np.cross(d, e2)
    det = _dot(e1, h)
    size = (np.linalg.norm(d, axis=1) * np.linalg.norm(e1, axis=1)
            * np.linalg.norm(e2, axis=1))
    ok = np.abs(det) > 1e-12 * np.maximum(size, 1e-300)
    inv = np.where(ok, 1.0 / np.where(ok, det, 1.0), 0.0)
    s = p - a
    u = _dot(s, h) * inv
    r = np.cross(s, e1)
    v = _dot(d, r) * inv
    t = _dot(e2, r) * inv
    slack = 1e-9
    hit = (ok & (u >= -slack) & (v >= -slack) & (u + v <= 1 + slack)
           & (t >= -slack) & (t <= 1 + slack))
    return p + np.clip(t, 0.0, 1.0)[:, None] * d, hit


def meeting_points(A, B, eps):
    """A point on each triangle of the pairs where they meet: (pa, pb, ok).

    A, B: (n, 3, 3). Where an edge of one triangle passes through the other,
    both points are that crossing; otherwise they are the two closest points.
    ok is True only where each point is checked to lie within eps of both
    triangles; elsewhere the pair has no witness and must not be reported.
    """
    n = len(A)
    pa = np.zeros((n, 3))
    pb = np.zeros((n, 3))
    found = np.zeros(n, dtype=bool)
    for X, Y in ((A, B), (B, A)):
        for i in range(3):
            pt, hit = segment_triangle(X[:, i], X[:, (i + 1) % 3], Y[:, 0], Y[:, 1], Y[:, 2])
            new = hit & ~found
            pa[new] = pt[new]
            pb[new] = pt[new]
            found |= new
    rest = ~found
    if rest.any():
        _, x, y = tri_tri_distance(A[rest], B[rest])
        pa[rest] = x
        pb[rest] = y
    e = np.broadcast_to(np.asarray(eps, dtype=np.float64), (n,))
    ok = np.ones(n, dtype=bool)
    for p in (pa, pb):
        for T in (A, B):
            near = closest_on_triangle(p, T[:, 0], T[:, 1], T[:, 2])
            ok &= np.linalg.norm(near - p, axis=1) <= e
    return pa, pb, ok


WITNESS_TRIES = 64


def witness(A, B, eps):
    """The first verified meeting point of triangle pairs (A, B), or None."""
    pa, pb, ok = meeting_points(A[:WITNESS_TRIES], B[:WITNESS_TRIES], eps)
    if not ok.any():
        return None
    k = int(np.flatnonzero(ok)[0])
    return {"a": pa[k].tolist(), "b": pb[k].tolist(),
            "distance_mm": float(np.linalg.norm(pa[k] - pb[k]))}


def triangles_match(A, B, tol, k=8, chunk=50_000):
    """True if every triangle of A has a triangle of B, with the same corner
    order, whose corners each lie within tol of A's.

    Then every point of A lies within tol of B (a point of a triangle is the
    same mix of its corners). False also when a match may exist but more than
    k triangles of B crowd around it: the check never guesses.
    """
    from scipy.spatial import cKDTree

    if len(A) == 0 or len(B) == 0:
        return len(A) == len(B)
    k = min(k, len(B))
    tree = cKDTree(B.mean(axis=1))
    for s in range(0, len(A), chunk):
        a = A[s:s + chunk]
        _, j = tree.query(a.mean(axis=1), k=k, distance_upper_bound=tol * (1 + 1e-9) + 1e-300)
        j = np.asarray(j).reshape(len(a), k)
        valid = j < len(B)
        cand = B[np.where(valid, j, 0)]
        hit = np.zeros(len(a), dtype=bool)
        for r in range(3):
            rot = np.roll(a, r, axis=1)
            far = np.linalg.norm(cand - rot[:, None], axis=3).max(axis=2)
            hit |= ((far <= tol) & valid).any(axis=1)
        if not hit.all():
            return False
    return True


def box_gap(mins_a, maxs_a, mins_b, maxs_b):
    d = np.maximum(0.0, np.maximum(mins_a - maxs_b, mins_b - maxs_a))
    return np.linalg.norm(d, axis=1)


# ------------------------------------------------------------ grouped search
#
# Distance and ray queries sort the triangles along a Morton curve of their
# centres and cut them into at most MAX_RUNS runs, each with a bounding box.
# A query first ranks runs by a lower bound (box distance, or where a ray
# enters the box) and opens only the runs that could still beat the best
# answer found so far, so the result is exact while the work stays local.

MAX_RUNS = 2048
BLOCK = 400_000      # box pairs per lower-bound block (each holds 3 floats)
BATCH = 200_000      # primitive pairs per exact batch


def _spread(x):
    x = x.astype(np.uint64) & np.uint64(0x3FF)
    x = (x | (x << np.uint64(16))) & np.uint64(0x030000FF)
    x = (x | (x << np.uint64(8))) & np.uint64(0x0300F00F)
    x = (x | (x << np.uint64(4))) & np.uint64(0x030C30C3)
    x = (x | (x << np.uint64(2))) & np.uint64(0x09249249)
    return x


def morton_order(points):
    lo = points.min(0)
    span = np.maximum(points.max(0) - lo, 1e-300)
    q = np.clip(((points - lo) / span * 1023).astype(np.int64), 0, 1023)
    code = (_spread(q[:, 0]) | (_spread(q[:, 1]) << np.uint64(1))
            | (_spread(q[:, 2]) << np.uint64(2)))
    return np.argsort(code, kind="stable")


class Runs:
    """Triangles cut into spatially coherent runs with bounding boxes."""

    def __init__(self, mins, maxs, centres, max_runs=MAX_RUNS, min_size=16):
        n = len(mins)
        size = max(min_size, -(-n // max_runs))
        order = morton_order(centres)
        starts = np.arange(0, n, size)
        flat = np.full(len(starts) * size, -1, dtype=np.int64)
        flat[:n] = order
        self.size = size
        self.members = flat.reshape(len(starts), size)
        self.mins = np.minimum.reduceat(mins[order], starts)
        self.maxs = np.maximum.reduceat(maxs[order], starts)


def _gap_matrix(amin, amax, bmin, bmax):
    d = np.maximum(np.maximum(amin[:, None, :] - bmax[None], bmin[None] - amax[:, None, :]), 0.0)
    return np.sqrt((d * d).sum(2))


def _candidates(amin, amax, bmin, bmax, limit):
    """(i, j, gap) for boxes of A and B whose gap is at most limit (per A box)."""
    limit = np.broadcast_to(np.asarray(limit, dtype=np.float64), (len(amin),))
    rows = max(1, BLOCK // max(len(bmin), 1))
    out_i, out_j, out_g = [], [], []
    for s in range(0, len(amin), rows):
        g = _gap_matrix(amin[s:s + rows], amax[s:s + rows], bmin, bmax)
        i, j = np.nonzero(g <= limit[s:s + rows, None])
        out_i.append(i + s)
        out_j.append(j)
        out_g.append(g[i, j])
    return np.concatenate(out_i), np.concatenate(out_j), np.concatenate(out_g)


def _first_per(keys, values):
    """Indices that hold the smallest value for each key."""
    order = np.lexsort((values, keys))
    k = keys[order]
    first = np.ones(len(k), dtype=bool)
    first[1:] = k[1:] != k[:-1]
    return order[first]


class TriSet:
    """Triangles with cached boxes, runs and one surface point per run."""

    def __init__(self, tris):
        self.tris = np.ascontiguousarray(tris, dtype=np.float64)
        self.mins = self.tris.min(1)
        self.maxs = self.tris.max(1)
        self._runs = None
        self._kd = None
        self._padded = {}

    @property
    def runs(self):
        if self._runs is None:
            self._runs = Runs(self.mins, self.maxs, self.tris.mean(1))
        return self._runs

    def padded(self, eps):
        """Boxes grown by eps and their size groups, kept for repeated queries."""
        if eps not in self._padded:
            lo, hi = self.mins - eps, self.maxs + eps
            self._padded = {eps: (lo, hi, _size_groups(lo, hi))}
        return self._padded[eps]

    @property
    def reps(self):
        """The centre of each run's first triangle: a point on the surface."""
        return self.tris[self.runs.members[:, 0]].mean(1)

    @property
    def kd(self):
        """k-d tree of reps. At most MAX_RUNS points, so far-away queries,
        which visit much of a tree, stay cheap."""
        if self._kd is None:
            self._kd = cKDTree(self.reps)
        return self._kd


class _Work:
    def __init__(self, limit):
        self.limit = limit
        self.used = 0

    def add(self, n):
        self.used += n
        if self.used > self.limit:
            raise TooComplex()


def touching_pairs(A, B, eps, max_pairs=30_000_000, first_only=False):
    """Count triangle pairs of A and B that touch or cross (within eps)."""
    count = 0
    example = None
    amin, amax, ga = A.padded(eps)
    bmin, bmax, gb = B.padded(eps)
    for i, j in box_pairs(amin, amax, bmin, bmax, max_pairs=max_pairs,
                          groups_a=ga, groups_b=gb):
        for s in range(0, len(i), PAIR_CHUNK):
            ci, cj = i[s:s + PAIR_CHUNK], j[s:s + PAIR_CHUNK]
            hit = tri_tri_overlap(A.tris[ci], B.tris[cj], eps)
            k = int(hit.sum())
            if k and example is None:
                h = np.flatnonzero(hit)
                # SAT with padding may accept pairs slightly farther than eps
                # apart (vertex to vertex); the witness allows twice that.
                example = witness(A.tris[ci[h]], B.tris[cj[h]], 2 * eps)
            count += k
            if count and first_only:
                return count, example
    return count, example


def points_to_mesh(points, T, max_work=50_000_000):
    """Exact distance from points to the triangle set T.

    Returns (distance, nearest point, triangle index). A point's search starts
    from its distance to the nearest run representative, an upper bound
    because those lie on the surface.
    """
    points = np.asarray(points, dtype=np.float64).reshape(-1, 3)
    n = len(points)
    ub, _ = T.kd.query(points, k=1)
    ub = ub * (1 + 1e-12) + 1e-12
    runs = T.runs
    pi, gj, lb = _candidates(points, points, runs.mins, runs.maxs, ub)
    best = np.full(n, np.inf)
    near = np.zeros((n, 3))
    tri = np.zeros(n, dtype=np.int64)
    work = _Work(max_work)

    def evaluate(p_idx, g_idx):
        step = max(1, BATCH // runs.size)
        for s in range(0, len(p_idx), step):
            pp = np.repeat(p_idx[s:s + step], runs.size)
            tt = runs.members[g_idx[s:s + step]].reshape(-1)
            ok = tt >= 0
            pp, tt = pp[ok], tt[ok]
            work.add(len(pp))
            t = T.tris[tt]
            q = closest_on_triangle(points[pp], t[:, 0], t[:, 1], t[:, 2])
            d = np.linalg.norm(points[pp] - q, axis=1)
            sel = _first_per(pp, d)
            ii = pp[sel]
            better = d[sel] < best[ii]
            ii, sel = ii[better], sel[better]
            best[ii] = d[sel]
            near[ii] = q[sel]
            tri[ii] = tt[sel]

    first = _first_per(pi, lb)
    evaluate(pi[first], gj[first])
    rest = np.ones(len(pi), dtype=bool)
    rest[first] = False
    rest &= lb < best[pi]
    evaluate(pi[rest], gj[rest])
    if not np.all(np.isfinite(best)):
        raise TooComplex()
    return best, near, tri


def mesh_distance(A, B, max_work=20_000_000):
    """Exact minimum distance between two triangle sets that do not touch.

    Returns (distance, point on A, point on B). Pairs of runs are opened in
    order of their box distance until none left can be closer.
    """
    ra, rb = A.runs, B.runs
    # Upper bound from one surface point per run (a triangle centre).
    pa_all, pb_all = A.reps, B.reps
    d0, idx = A.kd.query(pb_all, k=1)
    k = int(np.argmin(d0))
    best = float(d0[k])
    best_pa = pa_all[idx[k]]
    best_pb = pb_all[k]
    gi, gj, lb = _candidates(ra.mins, ra.maxs, rb.mins, rb.maxs, best * (1 + 1e-9) + 1e-12)
    order = np.argsort(lb, kind="stable")
    step = max(1, BATCH // (ra.size * rb.size))
    work = _Work(max_work)
    for s in range(0, len(order), step):
        sel = order[s:s + step]
        if lb[sel[0]] > best:
            break
        ti, tj = np.broadcast_arrays(ra.members[gi[sel]][:, :, None],
                                     rb.members[gj[sel]][:, None, :])
        ti, tj = ti.reshape(-1), tj.reshape(-1)
        ok = (ti >= 0) & (tj >= 0)
        ti, tj = ti[ok], tj[ok]
        work.add(len(ti))
        keep = box_gap(A.mins[ti], A.maxs[ti], B.mins[tj], B.maxs[tj]) <= best
        ti, tj = ti[keep], tj[keep]
        if len(ti) == 0:
            continue
        d, pa, pb = tri_tri_distance(A.tris[ti], B.tris[tj])
        m = int(np.argmin(d))
        if d[m] < best:
            best, best_pa, best_pb = float(d[m]), pa[m], pb[m]
    return best, np.asarray(best_pa), np.asarray(best_pb)


def first_hits(origins, dirs, T, exclude=None, tmin=0.0, max_work=50_000_000, per_round=4):
    """Nearest hit of each ray (origin, direction) with T beyond tmin.

    Returns (t, face); t is inf and face -1 where a ray hits nothing. The face
    exclude[i] is ignored for ray i (the face a ray starts from).
    """
    origins = np.asarray(origins, dtype=np.float64)
    dirs = np.asarray(dirs, dtype=np.float64)
    n = len(origins)
    runs = T.runs
    span = float(np.abs(T.tris).max()) if len(T.tris) else 1.0
    pad = 1e-9 * span + 1e-12
    bmin, bmax = runs.mins - pad, runs.maxs + pad
    rows = max(1, BLOCK // len(bmin))
    out_r, out_g, out_e = [], [], []
    for s in range(0, n, rows):
        o = origins[s:s + rows, None, :]
        d = dirs[s:s + rows, None, :]
        with np.errstate(divide="ignore", invalid="ignore"):
            t1 = (bmin[None] - o) / d
            t2 = (bmax[None] - o) / d
        lo = np.minimum(t1, t2)
        hi = np.maximum(t1, t2)
        flat = d == 0
        inside = (bmin[None] <= o) & (o <= bmax[None])
        lo = np.where(flat, np.where(inside, -np.inf, np.inf), lo)
        hi = np.where(flat, np.where(inside, np.inf, -np.inf), hi)
        tn = lo.max(2)
        tf = hi.min(2)
        r, g = np.nonzero((tn <= tf) & (tf >= tmin))
        out_r.append(r + s)
        out_g.append(g)
        out_e.append(np.maximum(tn[r, g], 0.0))
    ri = np.concatenate(out_r)
    gj = np.concatenate(out_g)
    ent = np.concatenate(out_e)
    order = np.lexsort((ent, ri))
    ri, gj, ent = ri[order], gj[order], ent[order]
    rank = np.arange(len(ri)) - np.searchsorted(ri, ri)
    best = np.full(n, np.inf)
    face = np.full(n, -1, dtype=np.int64)
    excl = np.full(n, -1, dtype=np.int64) if exclude is None else np.asarray(exclude)
    work = _Work(max_work)
    r0 = 0
    while True:
        later = rank >= r0
        live = later & (ent <= best[ri])
        if not live.any():
            break
        m = live & (rank < r0 + per_round)
        r0 += per_round
        if not m.any():
            continue
        rr = np.repeat(ri[m], runs.size)
        tt = runs.members[gj[m]].reshape(-1)
        ok = (tt >= 0) & (tt != excl[rr])
        rr, tt = rr[ok], tt[ok]
        work.add(len(rr))
        for s in range(0, len(rr), BATCH):
            cr, ct = rr[s:s + BATCH], tt[s:s + BATCH]
            t = _ray_triangle(origins[cr], dirs[cr], T.tris[ct], tmin)
            hit = np.isfinite(t)
            if not hit.any():
                continue
            cr, ct, t = cr[hit], ct[hit], t[hit]
            sel = _first_per(cr, t)
            ii = cr[sel]
            better = t[sel] < best[ii]
            best[ii[better]] = t[sel][better]
            face[ii[better]] = ct[sel][better]
    return best, face


def _ray_triangle(o, d, tris, tmin):
    """Moller-Trumbore distances (inf for a miss); edges count as hits."""
    a = tris[:, 0]
    e1 = tris[:, 1] - a
    e2 = tris[:, 2] - a
    pv = np.cross(d, e2)
    det = _dot(e1, pv)
    scale = np.linalg.norm(e1, axis=1) * np.linalg.norm(e2, axis=1) * np.linalg.norm(d, axis=1)
    ok = np.abs(det) > 1e-14 * scale
    inv = 1.0 / np.where(ok, det, 1.0)
    tv = o - a
    u = _dot(tv, pv) * inv
    qv = np.cross(tv, e1)
    v = _dot(d, qv) * inv
    t = _dot(e2, qv) * inv
    eps = 1e-9
    hit = ok & (u >= -eps) & (v >= -eps) & (u + v <= 1 + eps) & (t > tmin)
    return np.where(hit, t, np.inf)


def winding_numbers(points, tris, max_work=200_000_000, chunk=2_000_000):
    """Generalised winding number of each point with respect to the triangles."""
    points = np.asarray(points, dtype=np.float64).reshape(-1, 3)
    if len(points) * len(tris) > max_work:
        raise TooComplex()
    total = np.zeros(len(points))
    step = max(1, chunk // max(len(points), 1))
    for s in range(0, len(tris), step):
        t = tris[s:s + step]
        a = t[None, :, 0, :] - points[:, None, :]
        b = t[None, :, 1, :] - points[:, None, :]
        c = t[None, :, 2, :] - points[:, None, :]
        la = np.linalg.norm(a, axis=2)
        lb = np.linalg.norm(b, axis=2)
        lc = np.linalg.norm(c, axis=2)
        det = np.einsum("pti,pti->pt", a, np.cross(b, c))
        div = (la * lb * lc + np.einsum("pti,pti->pt", a, b) * lc
               + np.einsum("pti,pti->pt", b, c) * la + np.einsum("pti,pti->pt", c, a) * lb)
        total += 2 * np.arctan2(det, div).sum(1)
    return total / (4 * math.pi)


# ------------------------------------------------------------------ sampling

def sample_surface(tris, count, seed=0):
    """Area-weighted points on the surface; deterministic for a seed."""
    areas = face_areas(tris)
    total = float(areas.sum())
    if total <= 0:
        raise ValueError("mesh has no surface area")
    rng = np.random.default_rng(seed)
    face = rng.choice(len(tris), size=count, p=areas / total)
    r1 = np.sqrt(rng.random(count))
    r2 = rng.random(count)
    t = tris[face]
    pts = ((1 - r1)[:, None] * t[:, 0] + (r1 * (1 - r2))[:, None] * t[:, 1]
           + (r1 * r2)[:, None] * t[:, 2])
    return pts, face, total


# ------------------------------------------------------------ face adjacency

def face_components(f, subset):
    """Connected groups (by shared edges) of the faces listed in subset."""
    subset = np.asarray(subset, dtype=np.int64)
    if len(subset) == 0:
        return []
    fs = f[subset]
    e = np.stack([fs[:, [0, 1]], fs[:, [1, 2]], fs[:, [2, 0]]], 1).reshape(-1, 2)
    e = np.sort(e, 1)
    owner = np.repeat(np.arange(len(subset)), 3)
    _, inv = np.unique(e, axis=0, return_inverse=True)
    inv = inv.reshape(-1)
    order = np.argsort(inv, kind="stable")
    inv_s, own_s = inv[order], owner[order]
    same = inv_s[1:] == inv_s[:-1]
    a, b = own_s[:-1][same], own_s[1:][same]
    n = len(subset)
    adj = coo_matrix((np.ones(len(a), dtype=np.int8), (a, b)), shape=(n, n))
    k, labels = connected_components(adj, directed=False)
    return [subset[labels == x] for x in range(k)]


# ------------------------------------------------------------ manifold3d glue

def to_manifold(v, f):
    """A manifold3d.Manifold of a closed, outward mesh, or None."""
    import manifold3d

    try:
        m = manifold3d.Manifold(manifold3d.Mesh64(
            vert_properties=np.array(v, dtype=np.float64, order="C"),
            tri_verts=np.array(f, dtype=np.uint64, order="C")))
    except (RuntimeError, ValueError, TypeError):
        return None
    if m.status() != manifold3d.Error.NoError or m.is_empty():
        return None
    return m


def manifold_bounds(m):
    if m is None or m.is_empty():
        return None
    b = np.asarray(m.bounding_box(), dtype=np.float64)
    return bounds(np.stack([b[:3], b[3:]]))


def manifold_intersection(a, b):
    """(volume, surface area, bounds) of a and b intersected, or None.

    None means the Boolean reported an error or a non-finite result, so the
    overlap is unknown rather than zero.
    """
    import manifold3d

    try:
        inter = a ^ b
        if inter.status() != manifold3d.Error.NoError:
            return None
        if inter.is_empty():
            return 0.0, 0.0, None
        vol, area = float(inter.volume()), float(inter.surface_area())
    except (RuntimeError, ValueError):
        return None
    if not (math.isfinite(vol) and math.isfinite(area)) or area < 0:
        return None
    return max(vol, 0.0), area, manifold_bounds(inter)


def manifold_op(a, b, op):
    """a ^ b ("intersect") or a - b ("subtract") as a Manifold, or None if the
    Boolean reports an error or a non-finite volume."""
    import manifold3d

    try:
        r = (a ^ b) if op == "intersect" else (a - b)
        if r.status() != manifold3d.Error.NoError or not math.isfinite(r.volume()):
            return None
    except (RuntimeError, ValueError):
        return None
    return r


def has_material(m):
    return not m.is_empty() and m.volume() > 0


_DIAG = 1 / math.sqrt(3)
# Unit offsets: the six axes, then the eight cube diagonals.
SHAVE_OFFSETS = np.array(
    [[1, 0, 0], [-1, 0, 0], [0, 1, 0], [0, -1, 0], [0, 0, 1], [0, 0, -1]]
    + [[sx * _DIAG, sy * _DIAG, sz * _DIAG]
       for sx in (1, -1) for sy in (1, -1) for sz in (1, -1)], dtype=np.float64)


def shave(r, y, d, inside, work):
    """What is left of r once the points provably within d of y's surface
    are removed.

    inside=True (r lies in y): a point x is kept only while x + k stays in y
    for every offset k of length d, so each removed point has a point outside
    y within d. inside=False (r lies outside y): x is kept only while x + k
    stays outside y, so each removed point is within d of y. Whatever lies
    deeper than d is always kept; the remainder may hold more. Returns the
    remainder, or None if a Boolean fails. work(n) is charged with the
    triangles fed to each Boolean.
    """
    for k in SHAVE_OFFSETS * d:
        if not has_material(r):
            break
        work(r.num_tri() + y.num_tri())
        r = manifold_op(r, y.translate((-k).tolist()), "intersect" if inside else "subtract")
        if r is None:
            return None
    return r


def inner_points(m, work, max_pieces=64, rays=4):
    """Points inside the solid m, for exact checks elsewhere.

    For each connected piece (the largest max_pieces by volume): its volume
    centroid, and the midpoints of rays cast inward from the centres of its
    largest faces to the next surface, which lie inside the piece even when
    the centroid does not.
    """
    pieces = [p for p in m.decompose() if p.volume() > 0]
    pieces.sort(key=lambda p: -p.volume())
    out = []
    for p in pieces[:max_pieces]:
        g = p.to_mesh64()
        f = np.asarray(g.tri_verts, dtype=np.int64).reshape(-1, 3)
        tris = np.asarray(g.vert_properties, dtype=np.float64)[:, :3][f]
        work(len(tris) * (rays + 1))
        ref = tris.reshape(-1, 3).mean(0)
        a, b, c = tris[:, 0] - ref, tris[:, 1] - ref, tris[:, 2] - ref
        six = np.einsum("ij,ij->i", a, np.cross(b, c))
        if six.sum() > 0:
            out.append(ref + (six[:, None] * (a + b + c)).sum(0) / (4 * six.sum()))
        cross = face_cross(tris)
        size = np.linalg.norm(cross, axis=1)
        for j in np.argsort(-size)[:rays]:
            if not size[j] > 0:
                continue
            inward = np.broadcast_to(-cross[j] / size[j], (len(tris), 3))
            start = tris[j].mean(0)
            t = _ray_triangle(np.broadcast_to(start, (len(tris), 3)), inward, tris, 0.0)
            t[j] = np.inf
            hit = float(t.min())
            if math.isfinite(hit):
                out.append(start + inward[0] * hit / 2)
    return np.asarray(out, dtype=np.float64).reshape(-1, 3)
