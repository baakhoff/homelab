# Declarative CAD engine

The geometry worker builds and edits boundary-representation solids with CadQuery and OCCT. A CAD job supplies a bounded JSON recipe, one self-contained STEP solid or compound, or a recipe that modifies a STEP input. Nothing runs user code or loads external assets.

## Operations

The worker takes an operation, its `params` object, zero or one staged `.step`/`.stp` file, and an empty output directory. It returns a report. All coordinates and distances are in millimetres, and angles are in degrees. Unknown fields, invalid geometry and excess complexity fail the job.

| Operation | Example `params` | Result |
|---|---|---|
| `cad_evaluate` | `{"recipe":[{"op":"box","size":[10,20,3]}]}` | Model report. |
| `cad_import` | `{}` with `plate.stp` staged | Model report for a STEP input alone; this operation does not write any files. |
| `cad_inspect` | `{}` with `plate.stp` staged, or the evaluate example without a file | Model report. |
| `cad_parameters` | `{"parameters":{"width":10},"recipe":[{"op":"box","size":[{"param":"width"},20,3]}]}` | `{"units":"mm","parameters":{"width":10}}` after validating the model. |
| `cad_section` | `{"recipe":[{"op":"box","size":[10,20,3]}],"axis":"z","offset":1}` | A section report; `axis` defaults to `"z"`, `offset` to `0`. |
| `cad_export` | `{"recipe":[{"op":"box","size":[10,20,3]}],"formats":["step","stl","3mf"]}` | Model report plus `files` and `triangles` (`null` for STEP-only export). The default `formats` is `["step"]`. |

The model report contains `units`, `bounds_mm` (`min`, `max`, and `size`, each an XYZ array), `volume_mm3`, `surface_area_mm2`, `solids`, `faces`, and `edges`. The section report contains `units`, `axis`, `offset_mm`, `faces`, `wires` (outer and hole boundaries), `area_mm2`, `perimeter_mm`, and `bounds_mm`. The section is the intersection with a world-axis plane at its signed offset. Cuts without any area have zero counts and no bounds (`null`).

## Recipes and defaults

Every operation other than `cad_import` accepts `recipe` (default `[]`), `parameters` (default `{}`) and optional `input` (the exact staged STEP filename). If a STEP is present, it is the initial solid. Otherwise the recipe must create a solid. Every numeric field or numeric array component in a feature, and the section offset, can be a literal or a `{"param":"name"}` reference to a named scalar. Parameters do not run expressions. Parameter names and feature IDs match `[A-Za-z][A-Za-z0-9_]{0,31}`.

Features run in order and the last result is the model. Add a unique `id` to retain a feature for later references. The initial STEP solid has reserved ID `input`. Features that modify geometry use the previous result by default; `target` can instead name an earlier result. Boolean `tool` also names an earlier result; set `target` explicitly when the tool was authored immediately before the operation.

| `op` | Required | Optional and semantics |
|---|---|---|
| `box` | `size: [x,y,z]` | `origin` defaults to `[0,0,0]`. It is the minimum corner, not the centre. |
| `cylinder` | `radius`, `height` | `origin` is its base centre (`[0,0,0]`); the cylinder extends up +Z. |
| `extrude` | `points: [[x,y],...]`, `height` | `origin` defaults to `[0,0,0]`; points describe a local XY polygon, implicitly closed, extruded up +Z. Do not repeat the first point or cross/touch the outline. |
| `union`, `cut`, `intersect` | `tool` | `target`; disjoint unions can produce multiple solids. Empty or non-solid results are invalid. |
| `hole` | `center: [x,y]`, `radius` | `target`, `depth`. Drills down −Z from the target's maximum world Z. Omit `depth` to cut through the entire Z extent. A hole that removes no material fails. |
| `fillet` | `radius` | `target` must be a single solid. `axis: "x"\|"y"\|"z"` limits selection to straight edges parallel to that axis. Omit it for all edges. |
| `translate` | `offset: [x,y,z]` | `target`. |
| `rotate` | `axis: [x,y,z]`, `angle` | `target`; `origin` defaults to `[0,0,0]`. The nonzero axis is a direction through `origin`, with right-hand positive rotation. |

For example, export a blind hole in the top of `plate.stp` using:

```json
{
  "input": "plate.stp",
  "parameters": {"depth": 1},
  "recipe": [{"op": "hole", "center": [5, 10], "radius": 2, "depth": {"param": "depth"}}],
  "formats": ["step", "stl", "3mf"]
}
```

## Files and limits

`cad_export` writes `model.step`, `model.stl`, and/or `model.3mf` for the selected formats, plus `source.json` and `parameters.json`. Use the contents of `source.json` as `params` for a later evaluation or export and edit the scalar values or features there. A replay of a modified STEP needs the original staged STEP under the same name. STEP export preserves the exact solid geometry, not a feature tree; the JSON is the editable feature history. STL (binary, unitless coordinates interpreted as millimetres) and 3MF (declared `millimeter`) use the same tessellation and float32 coordinates. 3MF uses one mesh object per solid. No data is stored outside the job.

Recipes allow 64 features, 64 parameters and 64 profile vertices per extrusion. Positive lengths in recipes are 0.01–10,000 mm; model coordinates are bounded to ±10,000 mm and rotation to ±360°. Topology is bounded to 32 solids, 2,048 faces and 8,192 edges per result, with a cumulative recipe limit of 24,000 edges. Fillets can select at most 64 edges. STEP supports a self-contained ISO 10303-21 file with one `DATA;` section, at most 16 MiB and 100,000 semicolon delimiters; no external references or surface-only input. Native transfer converts STEP units to mm. Total output is limited to 48 MiB.

The worker caps the raw tessellation at 200,000 triangles before filtering. Triangles whose indices repeat after welding (such as at fillet poles) have no area and are omitted. The remaining triangles must have nonzero area, paired oppositely directed edges, and positive signed volume per solid. The reported triangle count and the binary STL header both count only written triangles. These checks run on the in-memory mesh; the worker does not re-open the serialized exports.

## Dependencies and local gate

The worker targets Python 3.11 on Linux amd64. `requirements-cad.txt` pins CadQuery, OCCT and the NumPy/NLopt versions compatible with the shared Blender 4.5 worker environment. From `images/geometry` on Linux amd64:

```sh
PYTHONDONTWRITEBYTECODE=1 uv run --no-project --python 3.11 --isolated --with-requirements requirements-cad.txt --with pytest==8.4.2 python -m pytest -q -p no:cacheprovider tests/test_cad.py
```

Fixtures are generated by CadQuery. Tests independently reopen STEP, binary STL and the 3MF package. For the all-edge fillet they check the STEP solid, STL byte size and header count, matching mesh triangles, closed edges, dimensions, and mesh volume within 0.1% of the exact CAD volume. On Apple Silicon, NLopt 2.7.1 has no native wheel: the CAD tests can run with the same CadQuery/OCCT/NumPy pins and source-built NLopt 2.6.2 in an isolated environment. This does not replace testing the Linux worker image.
