# Mesh engine

`geometry_worker.mesh.run(operation, params, inputs, out_dir)` reads triangle meshes, measures them
in millimetres and returns a JSON report. Only `geometry_reference` writes files (two PNG images,
re-read after writing). The supervisor stages the inputs, supplies an empty output directory and
limits the job's time and size; the engine keeps nothing between jobs. Bad input raises
`ValueError` with a short reason.

## Operations

Complete minimal examples. Files are listed in the order they are sent; operations on a pair take
the first two mesh files in that order unless `params` names them.

| Operation | Files | Minimal `params` | Outputs |
| --- | --- | --- | --- |
| `geometry_inspect` | `part.stl` | `{}` | Report only. |
| `geometry_measure` | `part.stl` | `{"sections":[{"axis":"z","at":1.5}],"points":[[5,10,10]]}` | Report only. |
| `geometry_clearance` | `a.stl`, `b.stl` | `{"min_gap_mm":0.5}` | Report only. |
| `geometry_collision` | `fixed.stl`, `moving.stl` | `{"motion":{"type":"translate","vector":[0,0,-10]}}` | Report only. |
| `geometry_assembly` | `a.stl`, `b.stl`, `c.stl` | `{}` | Report only. |
| `geometry_thickness` | `part.stl` | `{"samples":200}` | Report only. |
| `geometry_printability` | `part.stl` | `{"build_volume_mm":[256,256,256]}` | Report only. |
| `geometry_compare` | `old.stl`, `new.stl` | `{}` | Report only. |
| `geometry_reference` | `part.stl`, `front.png` | `{"view":"front"}` | `silhouette.png`, `overlay.png`. |

Every report has `operation`, `units: "mm"`, `inputs` and usually `limits`. Each entry of `inputs`
gives the file's `name`, `format`, `unit`, `unit_source`, `scale_to_mm`, `objects`, `triangles`
and `notes` (what was ignored or adjusted while reading). `limits` states in words what the numbers
can and cannot claim for that request. Only the parameters listed below are accepted.

## Input files

| Format | Read | Unit |
| --- | --- | --- |
| STL | Binary (also when the header starts with `solid`) or ASCII. | Unitless; taken as mm. |
| OBJ | `v` and `f` (negative indices allowed). A polygon that projects as convex is split as a fan without a planarity check. Concave polygons are triangulated inside their outlines and rejected if they cross or touch themselves, are not planar within tolerance or repeat a corner. Normals, texture coordinates, groups and materials are ignored; `mtllib` is never opened. Free-form statements are rejected. | Unitless; taken as mm. |
| GLB | glTF 2.0 binary with the embedded buffer: node matrices and TRS, triangle, strip and fan primitives. The primitives of one mesh form one object (equal positions welded); every node that uses the mesh is a separate instance carrying only the vertices its triangles use. External or data URIs, sparse accessors and required extensions are rejected. | Metres (glTF), converted to mm. |
| 3MF | The start model of the package with its build items and transforms, nested components (up to 16 levels) and production-extension parts inside the package. Items that are not `model` objects (support, other) are skipped and counted. Encrypted parts, DTDs and other required extensions are rejected. | The model's `unit`, converted to mm. |

`units` overrides the unit of unitless or GLB files, for example
`{"units":{"part.stl":"in"}}`; allowed are `micron`, `mm`, `cm`, `m`, `in` and `ft`. A 3MF
declares its own unit and refuses an override. Mirrored instances keep a positive volume (their
triangle order is flipped and noted).

Limits per file: 32 MiB, 1,000,000 triangles after instancing, 3,000,000 OBJ vertices. GLB: 8 MiB
of JSON, 10,000 nodes, a node hierarchy at most 64 deep, 10,000 mesh instances, 6,000,000 accessor
elements decoded (each accessor once). OBJ: concave polygons up to 256 corners, with the squares of
their corner counts adding up to at most 4,000,000. 3MF: 4,096 package entries, 192 MiB per part
and 256 MiB unpacked, 10,000 instances. Nothing outside the file is read.

## Parameters

- **`geometry_inspect`**: `self_intersections` (default `true`). Reports vertices, triangles,
  bounds, area, volume, centroid, watertightness, winding, orientation, boundary, non-manifold
  and inconsistent edges, degenerate and duplicate triangles, shells (first 100 listed with their
  own bounds and volume), Euler characteristic and genus, and triangle pairs that cross or touch
  (each pair counted once; each example is a point checked to lie on both triangles).
- **`geometry_measure`**: `sections` (up to 64 `{"axis":"x"|"y"|"z","at":mm}`; closed mesh
  needed) give area, perimeter, contours and holes of the cut. `points` (up to 1,000) give the
  distance to the surface, the nearest surface point, and whether the point is inside (closed
  mesh only). Also reports the convex hull volume.
- **`geometry_clearance`**: `a`, `b` (file names), `min_gap_mm` (default 0). Reports `state`
  (`separated`, `contact`, `interfering` or `indeterminate`), `gap_mm`, `closest`, the
  intersection volume and its bounds, `containment` (`none`, `a_in_b`, `b_in_a`, `equal`, or
  `null` when it cannot be shown), and
  `passes`. The state combines two independent judgements: the triangles (whether the surfaces
  meet and, where they do not, whether any shell of either part lies inside the other) and
  manifold3d's Boolean intersection. When they disagree, or neither can decide (a surface meets
  an open part, or an overlap can be shown neither thin nor deep), the state is
  `indeterminate` with an `indeterminate_reason`, and `gap_mm`,
  volume and containment are `null`. `closest` holds the two closest points when separated, and
  where the surfaces meet a point checked to lie on both surfaces, or `null` when no tested
  triangle pair gives one. `controls` repeats the gap with manifold3d's `min_gap` where it is
  affordable. `passes` needs `separated` or `contact`, a gap of at least `min_gap_mm`, and no
  disagreement from `controls`.
- **`geometry_collision`**: `fixed`, `moving` (file names) and `motion`, either
  `{"type":"translate","vector":[x,y,z]}` or
  `{"type":"rotate","axis":[x,y,z],"origin":[x,y,z],"angle_deg":a}` (origin defaults to
  `[0,0,0]`; −360 ≤ a ≤ 360, not 0). `start` places the moving part first:
  `{"rotation":[[...],[...],[...]],"translation":[x,y,z]}`; the rotation must be proper (det +1,
  orthonormal), not a mirror or a scale. `steps` (1–1,000, default 16) poses are sampled evenly;
  `resolution_mm` (default 0.01) is how far the fastest point may travel inside the reported
  first-contact bracket; `max_evaluations` (from `steps + 1` to 2,000, default `steps + 65`)
  bounds the poses evaluated. At each pose every connected shell of each part is checked for
  lying inside the other, in both directions; a request whose check exceeds its work limit is
  refused. The report gives `first_contact.value` as a bracket in mm or
  degrees with `proven_first`, `clear`, `certified_clear`, `uncertain_intervals`,
  `min_gap_mm`, a lower bound of the gap along the whole move when it is certified clear, and the
  sampled gaps.
- **`geometry_assembly`**: `min_gap_mm` (default 0). Every file is a part; a 3MF with several
  build items or a GLB with several mesh nodes gives one part each, named `<file>#<n>` in file
  order. 2–32 parts. Reports every pair with its state (as in `geometry_clearance`, with
  `indeterminate_reason` where needed), gap, intersection volume, containment and
  `below_min_gap` (`null` when indeterminate), and a summary counting each state.
- **`geometry_thickness`**: `samples` (1–4,096, default 1,000), `min_wall_mm` (optional).
  Closed mesh only. A ray from each area-weighted surface sample along the inward normal to the
  next surface gives minimum, 5th percentile, median, mean and maximum, the ten thinnest
  samples, the mean spacing of the samples, and how many fall below `min_wall_mm`.
- **`geometry_printability`**: `build_volume_mm` (optional `[x,y,z]`), `overhang_deg` (from
  vertical, default 45), `min_wall_mm` (default 0.8), `samples` (default 1,000). Findings, each
  `error`, `warning` or `info`: not watertight, inward normals, degenerate triangles,
  self-intersections, no flat bed contact, lowest point off the bed, overhang regions, shells
  that start above the bed, thin walls and a part larger than the build volume. `ok` is false
  when any finding is an error. The part is judged as placed, without trying other orientations.
- **`geometry_compare`**: `old`, `new` (file names), `tolerance_mm` (default 0.001), `samples`
  (1–20,000, default 2,000). Reports deltas of volume, area, bounds, size and triangle count;
  added and removed volume with the largest changed regions (closed meshes); and the surface
  deviation in both directions from every vertex (up to 20,000) and the samples. `identical` is
  `true` only when verified: every triangle of each mesh has one in the other with its corners
  within the tolerance. It is `false` when a measured deviation exceeds the tolerance, and `null`
  when the samples agree but identity is not verified (a missing face over the same vertices, a
  different triangulation). `identity` gives `verified`, `sampled_agreement` and the method.
- **`geometry_reference`**: `mesh`, `reference` (file names), `view` (`front`, `back`, `left`,
  `right`, `top` or `bottom`; default `front`, looking along +y with +z up), `resolution`
  (32–2,048 pixels across the frame, default 512). The reference is a PNG or JPEG image or a
  second mesh. An image's foreground comes from its alpha channel when it has one, otherwise from
  a brightness threshold against the border colour; it is scaled uniformly to the area of the
  mesh's outline box and centred on it, so the score compares shape, not size. A mesh reference
  is drawn in the same millimetre frame. Reports `iou` of the two silhouettes, the outline
  deviation in mm, both aspects and the pixel size. `silhouette.png` is the mesh outline in
  black; `overlay.png` shows both in grey, mesh only in red and reference only in blue.

## Accuracy and limits

- Distances (gaps, points, compare deviations) are exact triangle-to-triangle or
  point-to-triangle distances in float64. STL stores float32, so expect about 1e-6 of the
  coordinate size from the file itself.
- Contact means the surfaces meet within about 1e-9 of the parts' size (the tolerance). Where
  they meet, a Boolean intersection thicker on average (2 V / area) than the tolerance is
  interference. A thinner one is contact only when every point of it is shown to lie within the
  tolerance of both surfaces: what is left after keeping only the points that stay inside each
  part when moved by the tolerance along 14 directions (axes and diagonals) must be empty. A
  point inside both parts farther than the tolerance from either surface, checked with exact
  distances and winding numbers, makes it interference with the whole Boolean volume, film
  included; with neither shown, the pair is `indeterminate`. An average never stands in for a
  local overlap.
- For overlapping parts the worker checks the material each part has outside the other
  (A minus B and B minus A), never an allowance on volumes. A part is inside the other when that remainder is empty
  or every point of it is shown to lie within the tolerance of the other part (the same 14
  shifts); a point of it farther than the tolerance from the other part, checked exactly, rules
  containment out. Each check is bounded by 40,000,000 triangles for Booleans and ray tests
  and by the point-in-part work limit. When surfaces meet, an inconclusive difference in
  either direction leaves `containment` `null`. When surfaces are apart, the shell test can
  establish containment even if a difference check hits its limit. If both differences are
  conclusive but disagree with the shell test, the pair is `indeterminate`.
- Volumes and containment need closed, consistently oriented meshes (manifold3d booleans);
  where a surface meets an open part the pair is `indeterminate`, never contact.
- Collision is sampled. An interval between two clear poses is certified when the two gaps add
  up to more than the farthest any point moves in it; otherwise it is listed as uncertain and
  `proven_first` is false. `first_contact` is a bracket, never a single invented value.
- Thickness and the compare deviation are sampled and can miss features smaller than the
  sample spacing; thickness reports its spacing, and the largest compare deviation is a lower
  bound of the true one.
- Silhouettes are rasterised; edges are accurate to about one pixel (`pixel_mm`).
- Requests that would need more work than the engine allows (very large meshes against each other,
  too many candidate triangle pairs) fail with a `ValueError` instead of running unbounded.
  The self-intersection check above 500,000 triangles is skipped and says so.
