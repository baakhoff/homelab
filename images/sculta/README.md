# sculta image

Sculta's HTTP worker, `forma-server`, exactly as upstream released it, for
the cluster's 3D worker. What it does there, who reaches it and how it is
checked in place are in
[`clusters/lab/sculta/README.md`](../../clusters/lab/sculta/README.md). This
page is about the image.

## What is in it

| Path | What it is |
|---|---|
| `/usr/local/bin/forma-server` | the release asset `forma-server-linux-x86_64-musl.tar.gz` of [v0.4.6](https://github.com/wrong-nebula/sculta/releases/tag/v0.4.6), unpacked: one static x86-64 binary |
| `/usr/share/doc/sculta/LICENSE` | Sculta's licence, GPL-3.0, from the tag |
| `/usr/share/doc/sculta/sculta-0.4.6-source.tar.gz` | the tag's source archive, the corresponding source of the binary |
| `/usr/share/doc/sculta/THIRD-PARTY-NOTICES` | what else is linked into the binary, and their licence texts |

Nothing else: no shell, no package manager, no libc beside the one inside
the binary. It runs as uid 10001 and listens on 8080 (`FORMA_BIND`).

Nothing is compiled here, and nothing is fetched at run time. The build's
first stage downloads the three upstream files and checks each against a
SHA-256 in the Dockerfile, and fails if any differs; the second stage is
`scratch` with those files copied in.

## Licence

Sculta is GPL-3.0-or-later, and this image passes its binary on, so the
image carries the licence and the complete corresponding source beside it:
the tag's source archive, whose pax comment is the tag's commit
(`48d3a9879a6b3662c47b7647edee0e91d1ef3d6c`) and which holds the
`Cargo.lock` the release was built from. The binary is not modified.

The binary also statically links eight crates (serde, serde_core,
serde_json, itoa, smallvec, thiserror, zmij, memchr), Rust's standard
library and musl. All of them are under MIT, or offer it.
`THIRD-PARTY-NOTICES` lists them at the versions in that `Cargo.lock` and
carries their licence texts, taken from the published crates (each checked
against the checksum in `Cargo.lock`), from rust-lang/rust at rustc 1.100.1
(the version the binary reports) and from musl 1.2.5 (the version Rust's
musl target builds with). An upgrade that changes `Cargo.lock` updates this
file too.

## Checks

The tests are in `tests/`, and need only Python's standard library to run
the checks themselves:

| File | What it is |
|---|---|
| `worker_checks.py` | the HTTP checks: one known part through a running worker, its answer checked in every format |
| `fake_worker.py` | a stand-in worker on loopback, which can get one thing wrong at a time |
| `test_worker_checks.py` | each check, passing against the stand-in and failing on its fault |
| `test_manifests.py` | the Dockerfile, the workflow and `clusters/lab/sculta/` read as data, against what this README and that one promise |

The part is a 60 x 40 x 3 mm plate with six 5 mm holes. The checks ask for
it in millimetres and expect its invariants (watertight, one body, genus 6,
its exact volume), a PNG of the size asked for, and a 3MF in millimetres
and an STL that both span exactly the plate; then the STL read back in
through a script and through `/v1/process`, and the errors for bad input
and an oversized body.

Locally, from the repo root:

```bash
PYTHONDONTWRITEBYTECODE=1 uv run --no-project --python 3.13 --with-requirements images/sculta/tests/requirements.txt pytest -q -p no:cacheprovider images/sculta/tests
```

That proves the checks and the manifests, not the binary: there is no
container runtime on the Mac. The binary is checked in CI.

## Build

`.github/workflows/sculta-image.yml`. On a pull request it builds the image
and tests it: the files above are in it and a shell is not; the tests above
pass; and the real worker, started with no network, a read-only root, no
capabilities and two workers, passes `worker_checks.py` over HTTP. Then
lab-mcp's image, with pytest added while there is still a network, runs
lab-mcp's real-worker tests from inside the worker's network namespace
(`images/lab-mcp/README.md`, "Testing"). Pull requests also run the
workflow when lab-mcp's code changes. A qualifying push to `main` or a
manual run on `main` can publish `ghcr.io/baakhoff/sculta:<version>` (the
Dockerfile's `ARG SCULTA_VERSION`). Other refs never publish. The workflow
serializes publishers, checks the tag with GHCR credentials, and skips an
existing tag with a message. If the lookup cannot confirm whether the tag
exists, it stops. For a new tag, the pinned Trivy image scans the Docker
archive from the test job; a fixable critical CVE or scan error stops the
push. The publish job loads and pushes that same archive, not a rebuild.

Nothing is built locally and nothing is pushed by hand. For a transient
registry or scanner failure, rerun from `main` after it clears. Never
replace or delete a published tag to ship different bytes; an image-only
fix for the same upstream release needs a distinct tag and a matching
Deployment update.

## Visibility

The cluster pulls the image without a secret, so the package must be
public. Check it once after the first publish: GitHub → Packages →
`sculta`. If it shows Private: Package settings → Danger zone → Change
visibility → Public.

## Upgrading

Renovate does not move `SCULTA_VERSION`: the version and its three SHA-256
lines must move together, and a new version needs the wire format re-read.
By hand, in one pull request:

1. Read the release notes and `crates/forma-server/src/main.rs` at the new
   tag; change `worker_checks.py` and `fake_worker.py` if the routes,
   fields or limits changed.
2. Set `ARG SCULTA_VERSION` and the three SHA-256 lines. The release page
   lists the asset's SHA-256; check it against a download all the same:

   ```bash
   curl -fsSL https://github.com/wrong-nebula/sculta/releases/download/v0.4.6/forma-server-linux-x86_64-musl.tar.gz | shasum -a 256
   ```

   ```bash
   curl -fsSL https://github.com/wrong-nebula/sculta/archive/refs/tags/v0.4.6.tar.gz | shasum -a 256
   ```

   ```bash
   curl -fsSL https://raw.githubusercontent.com/wrong-nebula/sculta/v0.4.6/LICENSE | shasum -a 256
   ```

3. Compare the new `Cargo.lock`'s packages with `THIRD-PARTY-NOTICES`.
4. Set the tag in `clusters/lab/sculta/deployment.yaml` and the version in
   its README.

GitHub keeps the source archive of a tag byte for byte; if it ever does
not, the build fails on its SHA-256 rather than shipping a different file.
