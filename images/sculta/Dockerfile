# Sculta's HTTP worker, forma-server, as upstream released it: a static musl
# binary, checked against a pinned SHA-256 before anything uses it. Nothing
# is compiled here and nothing is downloaded at run time. The final image
# holds the binary, its licence, its corresponding source as released, and
# the notices of what is linked into it - and nothing else, not even a shell.
#
# An upgrade moves SCULTA_VERSION and every SHA-256 below together, and
# re-reads the upstream files worker_checks.py is written against (README,
# "Upgrading").

ARG SCULTA_VERSION=0.4.6

FROM docker.io/library/alpine:3.25.0 AS fetch
ARG SCULTA_VERSION
# The release asset forma-server-linux-x86_64-musl.tar.gz, which holds the
# one file forma-server.
ARG SERVER_SHA256=44f50cf72e04ef63150faeb989f119b1d04b74bc9764dc081d1601bd00494123
# The tag's source archive. Its pax comment is the tag's commit,
# 48d3a9879a6b3662c47b7647edee0e91d1ef3d6c, and it carries the Cargo.lock
# the release was built from.
ARG SOURCE_SHA256=66a0a325c7e7391ad8e2dfd92cc96bfec973f6e72e68e56cc74ff317089afb79
# LICENSE at that commit (GPL-3.0), the same file as in the archive.
ARG LICENSE_SHA256=3972dc9744f6499f0f9b2dbf76696f2ae7ad8af9b23dde66d6af86c9dfb36986

WORKDIR /fetch
RUN set -eu; \
    repo=https://github.com/wrong-nebula/sculta; \
    wget -q -O server.tar.gz "$repo/releases/download/v$SCULTA_VERSION/forma-server-linux-x86_64-musl.tar.gz"; \
    wget -q -O source.tar.gz "$repo/archive/refs/tags/v$SCULTA_VERSION.tar.gz"; \
    wget -q -O LICENSE "https://raw.githubusercontent.com/wrong-nebula/sculta/v$SCULTA_VERSION/LICENSE"; \
    printf '%s  %s\n' \
        "$SERVER_SHA256" server.tar.gz \
        "$SOURCE_SHA256" source.tar.gz \
        "$LICENSE_SHA256" LICENSE \
      > SHA256SUMS; \
    sha256sum -c SHA256SUMS; \
    test "$(tar -tzf server.tar.gz)" = forma-server; \
    mkdir -p /out/usr/local/bin /out/usr/share/doc/sculta; \
    tar -xzf server.tar.gz -C /out/usr/local/bin forma-server; \
    mv LICENSE /out/usr/share/doc/sculta/LICENSE; \
    mv source.tar.gz "/out/usr/share/doc/sculta/sculta-$SCULTA_VERSION-source.tar.gz"; \
    chown -R 0:0 /out; \
    chmod 0555 /out/usr/local/bin/forma-server; \
    chmod 0444 /out/usr/share/doc/sculta/*

FROM scratch
ARG SCULTA_VERSION
COPY --from=fetch /out/ /
COPY THIRD-PARTY-NOTICES /usr/share/doc/sculta/THIRD-PARTY-NOTICES
LABEL org.opencontainers.image.title="sculta" \
      org.opencontainers.image.description="Sculta's HTTP worker (forma-server) from the upstream release; licence, notices and corresponding source in /usr/share/doc/sculta" \
      org.opencontainers.image.version="$SCULTA_VERSION" \
      org.opencontainers.image.licenses="GPL-3.0-or-later" \
      org.opencontainers.image.url="https://github.com/wrong-nebula/sculta/releases/tag/v$SCULTA_VERSION"
# Upstream's default is 127.0.0.1, which nothing outside the pod can reach.
ENV FORMA_BIND=0.0.0.0:8080
USER 10001:10001
EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/forma-server"]
