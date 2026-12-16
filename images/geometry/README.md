# geometry image

The lab's shared geometry worker, `python -m geometry_worker`, with its three
engines installed beside it: mesh (manifold3d, SciPy, Pillow), CAD
(CadQuery on OpenCascade) and Blender (`bpy`, Cycles on the
CPU). One image, one process listening on 8080, one job at a time; each job
runs in its own subprocess. This page is about the image: what goes into it,
why, and how it is checked before it is published.

## What is in it

| Path | What it is |
|---|---|
| `/app/geometry_worker/` | the worker; a `.pth` file in site-packages makes it importable from any working directory |
| `/usr/local/lib/python3.11/site-packages/` | the three engines and their dependencies, installed by pip from `requirements.txt` in one resolve, binary wheels only |
| `/usr/share/doc/geometry/THIRD-PARTY-NOTICES` | what the image passes on, under which licence, and where each licence text is |
| `/usr/share/doc/geometry/blender/` | Blender's `COPYING`, `GPL3-license.txt` and `license.md` (the licences of everything bpy bundles), and the source release `blender-4.5.17.tar.xz` |

The base is `python:3.11.18-slim-trixie` (Debian 13), pinned by digest, with
Debian's updates applied at build time and the shared libraries listed under
"Constraints". Nothing is compiled and nothing is fetched at run time.

It runs as uid and gid 10001 with `HOME=/tmp` and `TMPDIR=/tmp`, and writes
nothing else: in the pod the root filesystem is read-only and `/tmp` is an
`emptyDir`. Python writes no bytecode files. There is no GPU code path: the
image is CPU only, x86-64 only.

## Constraints

**Python 3.11.** `bpy` 4.5 is Blender's current LTS line as a Python module,
and its wheels are built for CPython 3.11 only (`Requires-Python: ==3.11.*`).
The base image stays on 3.11 until a newer `bpy` line is chosen.

**One resolve, numpy below 2.** `requirements.txt` only includes the three
engines' files, so pip resolves every engine together and installs one
numpy. `bpy` 4.5 requires `numpy>=1.26,<2.0`, which every other pin must fit:

- CadQuery 2.4.0 is the newest release whose dependencies fit. 2.5.2 and
  later need `nlopt>=2.9`, which needs numpy 2; 2.5.1 declares no
  dependencies at all, so no resolve can check it. CadQuery 2.4.0 brings
  `cadquery-ocp` 7.7.2 (OpenCascade 7.7.2, with VTK bundled inside the
  wheel).
- With `bpy==4.5.17` and `cadquery==2.4.0`, this set resolves together for
  CPython 3.11 on x86-64 Linux (checked with `uv pip compile` for
  `x86_64-manylinux_2_40`): `cadquery-ocp==7.7.2`, `casadi==3.8.2`,
  `numpy==1.26.4`, `nlopt==2.7.1`, `scipy==1.16.3`, `manifold3d==3.5.5`,
  `pillow==13.0.0`, plus `cython`, `ezdxf`, `fonttools`, `multimethod`,
  `nptyping`, `path`, `pyparsing`, `requests`, `typish`,
  `typing-extensions`, `zstandard` and requests' four dependencies: 24
  packages in all.

`pip install --only-binary=:all:` stops the build on any package without a
wheel for this platform, and `pip check` on a broken resolve.

**Debian 13.** The `cadquery-ocp` 7.7.2 wheel is `manylinux_2_35`: it needs
glibc 2.35 or later. Trixie's is 2.41, and the lab's other Python images are
on trixie too.

**OS libraries.** The wheels carry their own libraries except for these,
which they link against and expect from the system. Each was found by
following every ELF file's `DT_NEEDED` entries through all the wheels and
checking what was left against Debian's package file lists:

| Package | Library | Needed by |
|---|---|---|
| `libgl1` | `libGL.so.1` | `bpy` (loaded with the module) and `cadquery-ocp` |
| `libglx0` | `libGLX.so.0` | `bpy`'s MaterialX GLSL renderer |
| `libopengl0` | `libOpenGL.so.0` | `bpy`'s MaterialX GLSL renderer |
| `libx11-6` | `libX11.so.6` | `bpy` and `cadquery-ocp` |
| `libxext6` | `libXext.so.6` | `bpy` |
| `libxrender1` | `libXrender.so.1` | `bpy` |
| `libxfixes3` | `libXfixes.so.3` | `bpy` |
| `libxi6` | `libXi.so.6` | `bpy` |
| `libxkbcommon0` | `libxkbcommon.so.0` | `bpy` |
| `libsm6` | `libSM.so.6` | `bpy` |
| `libice6` | `libICE.so.6` | `bpy` |
| `libxt6t64` | `libXt.so.6` | `bpy`'s MaterialX hardware renderer |
| `libexpat1` | `libexpat.so.1` | `cadquery-ocp` (already in the base; named so it stays) |

These are client libraries: nothing in the image opens a display, and none
of them starts anything. `libgl1` pulls in Mesa and LLVM (about 210 MiB);
no smaller Debian package provides `libGL.so.1`.

Two kinds of library stay missing on purpose. `bpy` ships OpenImageDenoise
device plugins for CUDA, HIP and SYCL, each a separate file that needs a GPU
driver; nothing else in `bpy` links against them, and the image adds no
driver. `casadi` names plugins for commercial solvers (MOSEK, SNOPT,
KNITRO, WORHP and others) that it opens only when a caller asks for that
solver by name; CadQuery's assembly solver asks for IPOPT, which the
`casadi` wheel carries.

## Licence

`bpy` is Blender, under the GNU GPL version 3 or later, and its wheel
carries neither the licence nor the source. The image therefore carries
both, from Blender's source release of the same version: `COPYING`,
`GPL3-license.txt`, `license.md` (the licences and versions of the
libraries `bpy` bundles, such as OpenImageIO, OpenColorIO, USD, Embree,
OpenImageDenoise and FFmpeg) and the release archive
`blender-4.5.17.tar.xz` itself, checked against its SHA-256 in the
Dockerfile. The wheel is installed as published, not modified. The build
stops if the `bpy` that pip installed is not the `BLENDER_VERSION` whose
source is shipped.

Everything else is under a permissive licence or the LGPL, as published on
PyPI, and keeps its licence text in its `*.dist-info` directory in
site-packages (`casadi` in `casadi/include/licenses/`). `THIRD-PARTY-NOTICES`
lists them. The Debian packages keep theirs in `/usr/share/doc/*/copyright`,
and CPython its own in `/usr/local/lib/python3.11/LICENSE.txt`.

## Checks

The checks are in `ci/`. They need Python's standard library and, to
reopen STEP files, the CAD kernel (`OCP`, from `cadquery-ocp`) that the
image carries, so CI runs them and their tests inside the image. Their
tests also need pytest and PyYAML (`ci/requirements.txt`), which go into a
test image on top, never into the published one:

| File | What it is |
|---|---|
| `worker_checks.py` | the HTTP checks: the contract's minimal examples through a running worker, the files and reports it returns reopened and checked |
| `fake_worker.py` | a stand-in worker on loopback, which can get one thing wrong at a time; its STEP files are written by the CAD kernel |
| `test_worker_checks.py` | each check, passing against the stand-in and failing on its fault, and the readers on files that are wrong in one way each |
| `check_ghcr_tag.py` | the publish job's write-once gate: whether GHCR already holds the version |
| `test_publish.py` | that gate, with a fake registry |
| `test_manifests.py` | the Dockerfile, the requirements, this README and the workflow read as data, against what this README promises |

`worker_checks.py` waits for `GET /health`, asks for a job that never
existed (404 with an error code), and then runs three jobs and waits for
each to succeed. Every answer about a job must carry that job's id and the
operation it was submitted with, and every JSON answer must be strict JSON:
`NaN`, the infinities and a number too large for a double (`1e400`) fail
the check.

- `cad_export` of a 10 x 20 x 3 mm box as STEP, STL and 3MF.
  - STEP: the file is scanned for its header, its trailer and its
    references (each entity defined once, every reference to an entity
    that exists), then reopened with the CAD kernel. The kernel must read
    it without reporting a failure, in millimetres, as exactly one closed,
    valid solid with no faces outside it, of 10 x 20 x 3 mm and 600 mm³.
  - 3MF: opened as a package the way a consumer opens it. Every member's
    CRC is checked; `_rels/.rels` must hold exactly one StartPart
    relationship to a 3D model, inside the package; the part it names
    (wherever it is, not only `/3D/3dmodel.model`) must have the 3D model
    content type in `[Content_Types].xml`. The model must need no
    extension, use a 3MF unit (millimetres here), and have finite vertices
    and triangles of three distinct, existing vertices. Build items and
    components are placed with their transforms; a mirroring transform
    keeps the shape outward, as the 3MF core specification asks, and a
    singular one fails.
  - STL, and the placed 3MF triangles: each closed, wound outward,
    10 x 20 x 3 mm and 600 mm³, in the same place as the STEP solid.
- `geometry_inspect` of a binary STL of the same box, made by the check
  itself: the report must hold the volume, 600 mm³, and the extents.
- `blender_render` of the box at 128 px with one sample: one PNG, 128 px on
  its long side, every chunk's CRC good, and at least 1% of its pixels
  different from the background.

Locally, from the repo root, with the CAD kernel at the version
`requirements-cad.txt` pins (it has wheels for macOS too):

```bash
PYTHONDONTWRITEBYTECODE=1 uv run --no-project --python 3.11 --with-requirements images/geometry/ci/requirements.txt --with cadquery-ocp==7.7.2 pytest -q -p no:cacheprovider images/geometry/ci
```

That proves the checks, the gate and the manifests, not the image: there is
no container runtime on the Mac, and `bpy` has no wheel for it. The image is
checked in CI.

## Build

`.github/workflows/geometry-image.yml`. The build needs `geometry_worker/`
and `requirements-{art,cad,mesh}.txt` beside the Dockerfile, and the tests
need `tests/` and `mesh.md`. On a pull request that touches
`images/geometry/` or the workflow, a GitHub-hosted runner:

1. builds the image, and checks that the worker, the notices and Blender's
   licence and source are in it and the tests are not, and that it starts
   as uid 10001 with `python -m geometry_worker`;
2. adds the packages in `ci/requirements.txt` on top of the image (the only
   step that needs a network), and runs the tests in `ci/` inside it;
3. runs every test in `images/geometry/tests` inside the same test image,
   with `mesh.md` mounted at `/app/mesh.md` for the examples `test_mesh.py`
   runs. Both test steps run with no network, a read-only root, `/tmp` the
   only writable place and no capabilities, the engine tests with 4 CPUs
   and 6 GiB, as the pod runs. A skipped test fails the step;
4. starts the real worker the same way, and runs `worker_checks.py` in the
   tested image, as the same restricted user, from a container in the
   worker's network namespace, against `http://127.0.0.1:8080`.

A push to `main` that touches the same paths, or a manual run on `main`,
also publishes `ghcr.io/baakhoff/geometry:<version>` (the Dockerfile's
`ARG GEOMETRY_VERSION`); other refs never do. The publish job serializes
publishers and checks the tag with GHCR credentials: an existing tag is
kept, with a message, and if the lookup cannot confirm either way the job
stops. For a new tag, the pinned Trivy image scans the tested image's
archive, and a fixable critical CVE or a scan error stops the push. It
pushes that same archive, never a rebuild.

Nothing is built locally and nothing is pushed by hand. Never replace or
delete a published tag to ship different bytes: a change to the image is a
new `GEOMETRY_VERSION`, and the Deployment moves to it in its own change.

## Visibility

The cluster pulls the image without a secret, so the package must be
public. Check it once after the first publish: GitHub → Packages →
`geometry`. If it shows Private: Package settings → Danger zone → Change
visibility → Public.

## Upgrading

- **A Python package**, in its engine's `requirements-*.txt`. Check the
  whole set still resolves before opening the pull request:

  ```bash
  uv pip compile --python-version 3.11 --python-platform x86_64-manylinux_2_40 images/geometry/requirements.txt
  ```

  A pull request that moves numpy to 2, or CadQuery past 2.4, fails the
  build for as long as `bpy` is 4.5 ("Constraints").

- **bpy and Blender's source** move together, in one pull request: the
  `bpy` pin in `requirements-art.txt`, `ARG BLENDER_VERSION`, and
  `ARG BLENDER_SOURCE_SHA256`. Blender publishes an MD5 beside each source
  release; check the archive against it, then take its SHA-256:

  ```bash
  curl -fsSLO https://download.blender.org/source/blender-4.5.17.tar.xz
  curl -fsSL https://download.blender.org/source/blender-4.5.17.tar.xz.md5sum
  md5 blender-4.5.17.tar.xz && shasum -a 256 blender-4.5.17.tar.xz
  ```

  Then update the version in `THIRD-PARTY-NOTICES` and here. Re-check the
  OS libraries if `bpy` moves to a new line: its bundled libraries change.

- **The base image.** Renovate moves the `FROM` digest and the patch
  version. A pull request that moves it off Python 3.11 cannot pass
  (`bpy` 4.5 has no other wheels) and is closed.

- **The image itself.** Raise `ARG GEOMETRY_VERSION` for any change that
  should ship, then set the new tag where the Deployment pins it.
