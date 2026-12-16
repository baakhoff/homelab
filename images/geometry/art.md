# Blender art engine

`geometry_worker.art.run(operation, params, inputs, out_dir)` builds bounded Blender scenes from
editable JSON. It can inspect evaluated geometry, render it with CPU Cycles, or export it. The
supervisor stages inputs, supplies an empty output directory, and limits the job lifetime and
response size. The engine does not retain anything between jobs.

## Operations

These are complete minimal `params` examples for calls without input files. All six operations also
accept one staged UTF-8 `.json` scene: put the scene fields in the file and send only operation options
in `params`. No `.blend` or mesh imports, external assets, scripts, or raw Blender settings are accepted.

| Operation | Minimal example | Outputs |
| --- | --- | --- |
| `blender_build` | `{"objects":[{"type":"box","size":[10,20,3]}]}` | `scene.json` and `scene.blend` (report lists BLEND then JSON). |
| `blender_inspect` | `{"objects":[{"type":"box","size":[10,20,3]}]}` | Report only. |
| `blender_render` | `{"objects":[{"type":"box","size":[10,20,3]}],"resolution":128,"samples":1}` | `render.png`. |
| `blender_multiview` | `{"objects":[{"type":"box","size":[10,20,3]}],"views":["front"],"samples":1}` | One `<view>-<mode>.png` per combination, views outermost. |
| `blender_turntable` | `{"objects":[{"type":"box","size":[10,20,3]}],"frames":4,"resolution":64,"samples":1}` | Ordered `frame-001.png` onward, with a corresponding `azimuth_degrees` list in the report. No video encoding. |
| `blender_export` | `{"objects":[{"type":"box","size":[10,20,3]}],"formats":["blend","glb","obj","stl"]}` | `scene.<format>` in report order. `formats` defaults to `["blend"]`. |

Every report carries `units: "mm"`, `bounds_mm: [[xmin,ymin,zmin],[xmax,ymax,zmax]]`,
`dimensions_mm: [x,y,z]`, totals `vertices`, `faces`, `triangles`, and `objects` in input order.
Each object has `name`, `bounds_mm` and the same three counts. Counts and bounds come from the
actual evaluated mesh after curves, modifiers and transforms, not the input control cage.
`winding_conflict_edges` is reported both per object and as a scene total. It counts evaluated
edges that faces traverse more than once in the same direction. A conflict is a warning, not
a rejection; open boundary edges are not conflicts. Zero does not establish outward normals,
watertightness, lack of intersections, or printability. `files` lists the output basenames;
rendering also reports `resolution`, `samples` and `coverage`.

## Scene JSON

`objects` is required and holds 1–24 objects. Object and material names are case-sensitive, use
an ASCII letter or digit followed by up to 47 ASCII letters, digits, spaces, `_`, `.` or `-`.
Object names are unique and default to `Object 01`, `Object 02`, and so on. All objects accept
`location` (default `[0,0,0]`), `rotation_deg` (XYZ Euler, default `[0,0,0]`, each within
−360..360), `scale` (default `[1,1,1]`, each within 0.01..10), and an optional `material` name.
Distances are in millimetres. Position components, including vertices and curve points, are
limited to −10,000..10,000 mm. Every evaluated vertex must also be finite and within that range
on each world axis after modifiers and transforms. Outside coordinates are rejected, not clamped.

- **`box`** requires a centred `size: [x,y,z]` with each dimension in 0.01..10,000 mm.
- **`mesh`** requires `vertices: [[x,y,z],...]` (3–16,000) and `faces: [[i,j,k,...],...]`
  (1–24,000 faces, 3–16 distinct, zero-based indices per face). Use consistent winding; unused
  vertices and degenerate input triangles are rejected.
- **`curve`** requires `points: [[x,y,z],...]` (2–96, or 3–96 if `cyclic: true`) and
  `radius` (0.01..500 mm). `spline` is `poly` (default) or `bezier` (automatic handles).
  `cyclic` defaults to `false`. A positive radius creates a round tube; open ends have caps.
- **`modifiers`**, for box and mesh, is an ordered list of at most two entries, one of each type:
  `{"type":"subdivision","levels":1}` (Catmull–Clark, 1–2 levels, default 1) and
  `{"type":"solidify","thickness":1}` (0.01..100 mm, centred on the surface in local space).

`materials` is an optional dictionary (up to 24 entries) keyed by name. Each value has
`color: [r,g,b]` in linear RGB, and optional `roughness` (default 0.5) and `metallic` (default 0).
Each channel and property is within 0..1. Example:

```json
{
  "objects": [
    {"type":"mesh","name":"Panel","vertices":[[0,0,0],[10,0,0],[10,6,0],[0,6,0]],
     "faces":[[0,1,2,3]],"modifiers":[{"type":"solidify","thickness":1}],"material":"Glaze"},
    {"type":"curve","name":"Rail","spline":"bezier","points":[[0,0,2],[5,4,2],[10,0,2]],"radius":0.5}
  ],
  "materials":{"Glaze":{"color":[0.1,0.5,0.3],"roughness":0.35}},
  "camera":{"location":[17,-22,18],"target":[5,3,1],"ortho_scale":16},
  "lights":[{"location":[5,-8,12],"target":[5,3,1],"power":5000,"size":6}]
}
```

The optional orthographic `camera` has `location`, optional `target` (origin by default), and
required `ortho_scale` (0.01..20,000 mm). Absent a camera, Blender frames the evaluated scene.
`lights` is an optional list of 0–8 area lights: each takes `location`, optional `target` (default
origin), `power` (native Blender light energy, 0..10,000,000, default 3000), `size` (0.01..10,000 mm,
default 5), and linear RGB `color` (default `[1,1,1]`). A target must differ from its location by
at least 0.01 mm. Omit the list for three automatically positioned studio lights; `[]` leaves only
the dim environment light. Camera and lights are editable in BLEND. Multiview and turntable replace
the camera framing but keep the lights fixed.

Only the listed fields are accepted. The source limit is 1 MiB; duplicate keys in uploaded JSON,
non-finite numbers, unknown fields and over-limit scenes are rejected. A conservative aggregate
geometry budget of 150,000 counts face corners plus estimated curve and modifier expansion; the
engine also checks the evaluated sum of each object's greater of vertex and triangle count.

## Render and export settings

Renders are square, transparent RGBA PNGs. `resolution` is an integer in 64..1024 (default 256),
`samples` in 1..32 (default 8), and total `image_count × resolution² × samples` at most 8,388,608.
Cycles runs on the CPU with two render threads, at most four bounces, and no adaptive sampling or denoising.
The worker reopens each PNG it just rendered and checks its dimensions and alpha. The `coverage`
report maps each filename to the fraction of pixels with nonzero alpha (0–1). A fully transparent
image, for example from a camera pointed away from the scene, fails the job. Positive coverage
does not mean the entire scene is in frame.
`blender_render` and `blender_turntable` accept `mode: "color"` (default), `"clay"` (neutral matte),
or `"wireframe"` (visible triangle edges, not an X-ray). Multiview takes unique ordered `modes` and
`views` lists, defaulting to `['color','clay','wireframe']` and `['front','right','top','iso']`.
Other views are `back` and `left`. Front looks from −Y, right from +X, and top from +Z. `frames`
is 2–16 (default 8); the elevated orthographic orbit starts from −Y, turns toward +X, and omits
the duplicate closing frame.

- **BLEND** retains editable meshes, curve control points, transforms, modifiers, materials and the
  studio. **JSON** from `blender_build` is the worker's editable source; edit it and resubmit to rerender.
- **GLB** has baked triangles and materials in glTF Y-up. The raw `POSITION` accessor keeps
  millimetre-valued coordinates; the node's uniform scale of 0.001 converts them to metres.
  Apply the node transform before measuring, or the geometry will appear 1,000 times too large.
- **OBJ** and binary **STL** have the same baked world-space triangles in Z-up millimetres (both
  formats are unitless). No MTL, texture, camera or light files accompany interchange exports.
  Feed the STL to `geometry_inspect` to check the exported mesh separately.

## Local checks

The worker entry point requires a disposable process because Blender owns process-wide state.
Use Python 3.11 and the Blender 4.5 LTS wheel from `requirements-art.txt`. From `images/geometry`:

```sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. uv run --no-project --python 3.11 \
  --with-requirements requirements-art.txt --with pytest==9.2.0 \
  pytest -q -p no:cacheprovider tests/test_art.py
```

At runtime the engine checks evaluated geometry, reads back generated PNGs, and checks export
operator success and that each export exists and is nonempty. Only tests reopen generated
BLEND/GLB/OBJ, check GLB positions and node scale, and parse the binary STL triangle count and
bounds. The worker accepts JSON scene input only.

## Changes in 0.1.0

Initial JSON scene authoring, evaluated geometry reports, CPU Cycles previews, and BLEND/GLB/OBJ/STL exports.
