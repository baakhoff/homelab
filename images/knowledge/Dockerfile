# The lab's knowledge service: the HTTP API (python -m knowledge, the
# default command) and the index job (python -m knowledge.sync, the same
# image with the command overridden). README.md says what and why.
#
# Everything comes from pinned upstream files: the Python base by digest
# and the packages in requirements.txt as binary wheels at exact versions.
# Nothing is compiled here and nothing is downloaded at run time. VERSION
# is the image's tag; the workflow passes it in as KNOWLEDGE_VERSION.
FROM docker.io/library/python:3.13.18-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

ARG KNOWLEDGE_VERSION=0.0.0

# Debian's fixes since the base image was built, for the CVE scan in the
# workflow.
RUN set -eu; \
    export DEBIAN_FRONTEND=noninteractive; \
    apt-get update; \
    apt-get upgrade -y; \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
# Binary wheels only: a package without a wheel for this platform stops
# the build instead of compiling, and pip check stops a broken resolve.
RUN python -m pip install --no-cache-dir --root-user-action=ignore --only-binary=:all: -r requirements.txt \
 && python -m pip check

COPY knowledge knowledge
# Importable from any working directory.
RUN echo /app > "$(python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')/knowledge.pth"

LABEL org.opencontainers.image.title="knowledge" \
      org.opencontainers.image.description="The lab's knowledge service: hybrid search over approved text sources" \
      org.opencontainers.image.version="$KNOWLEDGE_VERSION"

# The root filesystem is read-only in the pod and /tmp is an emptyDir: no
# bytecode files, and HOME and temporary files there for any library that
# wants them.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/tmp \
    TMPDIR=/tmp

USER 10001:10001
EXPOSE 8080
CMD ["python", "-m", "knowledge"]
