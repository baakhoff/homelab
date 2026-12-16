# The lab's shared geometry worker (python -m geometry_worker) with its
# three engines - mesh, CAD and Blender - installed together from one pip
# resolve, so a single numpy serves all of them. CPU only, x86-64 Linux,
# CPython 3.11: the only Python bpy 4.5 LTS publishes wheels for.
#
# Everything comes from pinned upstream files: the Python base by digest,
# the engines' packages as binary wheels at the versions in
# requirements-*.txt (nothing is compiled here), and Blender's source
# archive by SHA-256. Nothing is downloaded at run time.
#
# GEOMETRY_VERSION is the image's tag. BLENDER_VERSION must equal the bpy
# pin in requirements-art.txt, and the build stops if it does not; the
# version and BLENDER_SOURCE_SHA256 move together (README, "Upgrading").

ARG GEOMETRY_VERSION=0.1.0
ARG BLENDER_VERSION=4.5.17

# bpy is GPL-3.0-or-later and its wheel carries neither its licence nor
# its source, so this stage fetches Blender's source release, checks it,
# and keeps it with the licence texts for the final image.
FROM docker.io/library/python:3.11.18-slim-trixie@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34 AS source
ARG BLENDER_VERSION
ARG BLENDER_SOURCE_SHA256=05ce0568b7a9d0d21b9a67ed877f2f8f3a6fa8fa7d97cd64ca462069e5872722
WORKDIR /fetch
RUN set -eu; \
    archive="blender-$BLENDER_VERSION.tar.xz"; \
    python -c 'import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])' \
      "https://download.blender.org/source/$archive" "$archive"; \
    printf '%s  %s\n' "$BLENDER_SOURCE_SHA256" "$archive" > SHA256SUMS; \
    sha256sum -c SHA256SUMS; \
    mkdir -p /out/blender; \
    python -c 'import sys, tarfile; archive, top, out = sys.argv[1:4]; t = tarfile.open(archive); [open(out + "/" + n.rsplit("/", 1)[-1], "wb").write(t.extractfile(t.getmember(top + "/" + n)).read()) for n in sys.argv[4:]]' \
      "$archive" "blender-$BLENDER_VERSION" /out/blender \
      COPYING doc/license/GPL3-license.txt release/license/license.md; \
    mv "$archive" /out/blender/; \
    chmod 0444 /out/blender/*

FROM docker.io/library/python:3.11.18-slim-trixie@sha256:7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34
ARG GEOMETRY_VERSION
ARG BLENDER_VERSION

# Debian's fixes since the base image was built, for the CVE scan in the
# workflow, and the shared libraries bpy and cadquery-ocp link against but
# do not carry: OpenGL and X11 client libraries (loaded with the modules;
# nothing here opens a display), XKB, and expat (README, "Constraints").
RUN set -eu; \
    export DEBIAN_FRONTEND=noninteractive; \
    apt-get update; \
    apt-get upgrade -y; \
    apt-get install -y --no-install-recommends libexpat1 libgl1 libglx0 libice6 libopengl0 libsm6 libx11-6 libxext6 libxfixes3 libxi6 libxkbcommon0 libxrender1 libxt6t64; \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt requirements-art.txt requirements-cad.txt requirements-mesh.txt ./
# Binary wheels only: a package without a wheel for this platform stops
# the build instead of compiling. pip check stops it on a broken resolve,
# and the last line on a bpy that is not the Blender whose source is
# shipped below.
RUN python -m pip install --no-cache-dir --root-user-action=ignore --only-binary=:all: -r requirements.txt \
 && python -m pip check \
 && python -c 'import sys, importlib.metadata as m; v = m.version("bpy"); sys.exit(None if v == sys.argv[1] else "bpy " + v + " is installed but BLENDER_VERSION is " + sys.argv[1])' "$BLENDER_VERSION"

COPY geometry_worker geometry_worker
# Importable from any working directory, which a job's process may change.
RUN echo /app > "$(python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')/geometry-worker.pth"

COPY --from=source /out/blender/ /usr/share/doc/geometry/blender/
COPY THIRD-PARTY-NOTICES /usr/share/doc/geometry/THIRD-PARTY-NOTICES

LABEL org.opencontainers.image.title="geometry" \
      org.opencontainers.image.description="The lab's geometry worker: mesh, CAD and Blender engines, CPU only; notices and Blender's source in /usr/share/doc/geometry" \
      org.opencontainers.image.version="$GEOMETRY_VERSION"

# The root filesystem is read-only in the pod and /tmp is an emptyDir: no
# bytecode files, and HOME and temporary files there for any library that
# wants them.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp \
    TMPDIR=/tmp

USER 10001:10001
EXPOSE 8080
CMD ["python", "-m", "geometry_worker"]
