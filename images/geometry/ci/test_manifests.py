"""The geometry image's Dockerfile, requirements, docs and workflow, read as data.

Nothing here builds an image or reaches a registry: it parses the files and
checks what the README promises about them - one pinned Python 3.11 Debian
base, one pip resolve for the three engines, the OS libraries their wheels
need, a non-root worker with HOME under /tmp, Blender's source shipped
beside bpy, and a workflow that tests on pull requests and publishes only
from main, only the image it tested.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
IMAGE = ROOT / "images/geometry"
DOCKERFILE = IMAGE / "Dockerfile"
WORKFLOW = ROOT / ".github/workflows/geometry-image.yml"
README = IMAGE / "README.md"
NOTICES = IMAGE / "THIRD-PARTY-NOTICES"

BASE = re.compile(r"docker\.io/library/python:3\.11\.\d+-slim-trixie@sha256:[0-9a-f]{64}")
# Debian packages for the shared libraries bpy and cadquery-ocp link
# against and do not carry (README, "Constraints").
OS_PACKAGES = {
    "libexpat1", "libgl1", "libglx0", "libice6", "libopengl0", "libsm6", "libx11-6",
    "libxext6", "libxfixes3", "libxi6", "libxkbcommon0", "libxrender1", "libxt6t64",
}
MAIN_GATE = "github.ref == 'refs/heads/main' && (github.event_name == 'push' || github.event_name == 'workflow_dispatch')"


def dockerfile_arg(name):
    m = re.search(rf"^ARG {name}=(\S+)$", DOCKERFILE.read_text(), re.M)
    assert m, f"Dockerfile has no ARG {name}="
    return m.group(1)


def stages():
    """The Dockerfile's stages, each as (FROM line, its instructions joined
    across continuation lines)."""
    text = re.sub(r"\\\n", " ", DOCKERFILE.read_text())
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    out = []
    for ln in lines:
        if ln.startswith("FROM "):
            out.append((ln, []))
        elif out:
            out[-1][1].append(re.sub(r"\s+", " ", ln))
    return out


def final():
    return stages()[-1][1]


@pytest.fixture(scope="module")
def wf():
    return yaml.safe_load(WORKFLOW.read_text())


def on(wf):
    return wf.get("on", wf.get(True))


def runs(job):
    return [s.get("run", "") for s in job["steps"]]


# -- requirements and Dockerfile ---------------------------------------------


def test_requirements_installs_the_three_engines_in_one_resolve():
    lines = [ln.strip() for ln in (IMAGE / "requirements.txt").read_text().splitlines()]
    assert [ln for ln in lines if ln and not ln.startswith("#")] == [
        "-r requirements-art.txt",
        "-r requirements-cad.txt",
        "-r requirements-mesh.txt",
    ]


def test_every_stage_starts_from_the_same_pinned_python_311_debian_slim():
    froms = [f for f, _ in stages()]
    assert len(froms) == 2
    refs = {f.split()[1] for f in froms}
    assert len(refs) == 1
    assert BASE.fullmatch(refs.pop())


def test_the_image_version_is_the_contracts():
    assert dockerfile_arg("GEOMETRY_VERSION") == "0.1.0"


def test_the_worker_runs_as_a_non_root_user_with_home_under_tmp():
    body = final()
    assert body[-3:] == ["USER 10001:10001", "EXPOSE 8080", 'CMD ["python", "-m", "geometry_worker"]']
    env = " ".join(ln for ln in body if ln.startswith("ENV "))
    for setting in ("HOME=/tmp", "TMPDIR=/tmp", "PYTHONDONTWRITEBYTECODE=1", "PYTHONUNBUFFERED=1"):
        assert setting in env.split(), setting
    assert not any(ln.startswith(("ENTRYPOINT", "VOLUME")) for ln in body)


def test_pip_installs_wheels_only_from_the_four_requirement_files_and_checks_the_resolve():
    body = final()
    copied = next(ln for ln in body if ln.startswith("COPY requirements"))
    assert copied.split()[1:-1] == ["requirements.txt", "requirements-art.txt", "requirements-cad.txt", "requirements-mesh.txt"]
    install = [ln for ln in body if "pip install" in ln]
    assert len(install) == 1
    run = install[0]
    for flag in ("--no-cache-dir", "--only-binary=:all:", "-r requirements.txt", "python -m pip check"):
        assert flag in run, flag
    assert run.index("pip install") < run.index("pip check")
    assert body.index(copied) < body.index(run)


def test_the_os_libraries_the_wheels_need_are_installed_and_nothing_recommended():
    body = final()
    apt = [ln for ln in body if "apt-get install" in ln]
    assert len(apt) == 1
    run = apt[0]
    assert "--no-install-recommends" in run and "apt-get upgrade -y" in run
    assert run.rstrip().endswith("rm -rf /var/lib/apt/lists/*")
    listed = re.search(r"--no-install-recommends (.*?);", run).group(1).split()
    assert set(listed) == OS_PACKAGES and len(listed) == len(OS_PACKAGES)


def test_the_blender_source_is_pinned_checked_and_shipped_beside_bpy():
    version = dockerfile_arg("BLENDER_VERSION")
    assert re.fullmatch(r"4\.5\.\d+", version), "bpy 4.5 is the LTS line with cp311 wheels"
    sha = dockerfile_arg("BLENDER_SOURCE_SHA256")
    assert re.fullmatch(r"[0-9a-f]{64}", sha)
    (source_from, source), (_, body) = stages()
    assert source_from.endswith(" AS source")
    fetch = " ".join(source)
    assert "https://download.blender.org/source/$archive" in fetch
    assert 'archive="blender-$BLENDER_VERSION.tar.xz"' in fetch
    assert "sha256sum -c" in fetch
    assert fetch.index("sha256sum -c") < fetch.index("tarfile")
    assert "COPY --from=source /out/blender/ /usr/share/doc/geometry/blender/" in body
    assert "COPY THIRD-PARTY-NOTICES /usr/share/doc/geometry/THIRD-PARTY-NOTICES" in body
    # The build stops when requirements-art.txt pins another bpy.
    check = next(ln for ln in body if 'version("bpy")' in ln)
    assert '"$BLENDER_VERSION"' in check


def test_the_final_stage_downloads_nothing_itself():
    body = " ".join(final())
    for word in ("urlretrieve", "urlopen", "curl ", "wget ", "ADD "):
        assert word not in body, word


def test_the_worker_is_importable_from_any_working_directory():
    body = final()
    assert "COPY geometry_worker geometry_worker" in body
    pth = next(ln for ln in body if ".pth" in ln)
    assert "echo /app >" in pth and "purelib" in pth
    assert body.index("COPY geometry_worker geometry_worker") < body.index(pth)


def test_the_build_context_leaves_out_tests_ci_and_caches():
    lines = {ln.strip() for ln in (IMAGE / ".dockerignore").read_text().splitlines() if ln.strip() and not ln.startswith("#")}
    assert {"tests", "ci", "**/__pycache__", "**/*.pyc", ".pytest_cache"} <= lines


# -- docs -------------------------------------------------------------------


def test_the_docs_name_the_pinned_versions_and_the_shipped_source():
    version = dockerfile_arg("BLENDER_VERSION")
    sha = dockerfile_arg("BLENDER_SOURCE_SHA256")
    readme, notices = README.read_text(), NOTICES.read_text()
    base = BASE.search(DOCKERFILE.read_text()).group(0)
    assert base.split("@")[0].removeprefix("docker.io/library/") in readme
    for text in (readme, notices):
        assert f"blender-{version}.tar.xz" in text
        assert f"bpy {version}" in text or f"bpy=={version}" in text
    assert sha in notices


def notice_packages():
    """The Python packages THIRD-PARTY-NOTICES lists, bpy (its own section) aside."""
    text = NOTICES.read_text()
    section = text.split("Python packages\n", 1)[1].split("\nAn engine that adds a package", 1)[0]
    return re.findall(r"^  ([a-z0-9][a-z0-9-]*)\s{2,}\S", section, re.M)


def test_the_readme_and_the_notices_name_the_same_resolve():
    readme = README.read_text()
    m = re.search(r"this set resolves together for(.*?)packages in all\.", readme, re.S)
    assert m, "README names no resolved set"
    named = set(re.findall(r"`([a-z0-9-]+)(?:==[^`]+)?`", m.group(1)))
    count = re.search(r"(\d+)\s*$", m.group(1))
    assert count, "README gives no package count"
    total = int(count.group(1))
    listed = notice_packages()
    assert listed == sorted(listed) and len(set(listed)) == len(listed)
    # bpy has a section of its own; requests' four dependencies are listed by name.
    assert named <= set(listed) and len(listed) + 1 == total
    assert {"certifi", "charset-normalizer", "idna", "urllib3"} <= set(listed)
    # The mesh engine uses manifold3d and SciPy; nothing in the image pulls in these.
    for text in (readme, NOTICES.read_text()):
        assert not re.search(r"trimesh|rtree", text, re.I)


def test_the_readme_lists_the_same_os_packages_as_the_dockerfile():
    table = re.findall(r"^\| `(lib[a-z0-9.+-]+)` \|", README.read_text(), re.M)
    assert set(table) == OS_PACKAGES and len(table) == len(OS_PACKAGES)


# -- the workflow -------------------------------------------------------------


def test_the_workflow_runs_on_pull_requests_and_main_and_never_on_pull_request_target(wf):
    triggers = on(wf)
    assert set(triggers) == {"push", "pull_request", "workflow_dispatch"}
    assert triggers["push"]["branches"] == ["main"]
    for event in ("push", "pull_request"):
        assert triggers[event]["paths"] == ["images/geometry/**", ".github/workflows/geometry-image.yml"]
    assert wf["permissions"] == {"contents": "read"}


def test_every_action_is_pinned_and_no_expression_is_spliced_into_a_script(wf):
    for name, job in wf["jobs"].items():
        assert job["runs-on"] == "ubuntu-latest", name
        assert 0 < job["timeout-minutes"] <= 90, name
        for step in job["steps"]:
            uses = step.get("uses")
            if uses:
                assert re.fullmatch(r"(actions|docker)/[a-z-]+@v\d+", uses), uses
            assert "${{" not in step.get("run", ""), step.get("name")


def test_the_test_job_holds_no_secret_and_no_write_permission(wf):
    test = wf["jobs"]["test"]
    assert "permissions" not in test
    assert "secrets." not in yaml.safe_dump(test)


def test_the_workflow_publishes_only_from_main_and_only_the_tested_image(wf):
    test, publish = wf["jobs"]["test"], wf["jobs"]["publish"]
    assert publish["needs"] == "test"
    assert publish["if"] == MAIN_GATE
    assert publish["concurrency"] == {"group": "geometry-production-publish", "cancel-in-progress": False}
    assert publish["permissions"] == {"contents": "read", "packages": "write"}
    steps = publish["steps"]
    pushes = [s for s in steps if "docker push" in s.get("run", "")]
    assert len(pushes) == 1 and "docker build" not in str(steps)
    upload = next(s for s in test["steps"] if "upload-artifact" in s.get("uses", ""))
    save = next(s for s in test["steps"] if "docker save" in s.get("run", ""))
    assert upload["if"] == save["if"] == MAIN_GATE
    assert '"$RUNNER_TEMP/geometry.tar" geometry:tested' in save["run"]
    assert runs(test).index(save["run"]) == len(runs(test)) - 2, "the image is saved after every check"
    download = next(s for s in steps if "download-artifact" in s.get("uses", ""))
    assert download["with"]["name"] == upload["with"]["name"]
    version = next(s for s in steps if "ARG GEOMETRY_VERSION=" in s.get("run", ""))
    check = next(s for s in steps if "images/geometry/ci/check_ghcr_tag.py" in s.get("run", ""))
    assert check["env"]["GEOMETRY_VERSION"] == f"${{{{ steps.{version['id']}.outputs.version }}}}"
    scan = next(s for s in steps if "aquasec/trivy:" in s.get("run", ""))
    login = next(s for s in steps if "login-action" in s.get("uses", ""))
    push, = pushes
    order = [steps.index(s) for s in (download, check, scan, login, push)]
    assert order == sorted(order)
    gate = f"steps.{check['id']}.outputs.absent == 'true'"
    assert scan["if"] == login["if"] == push["if"] == gate
    assert "$RUNNER_TEMP/geometry.tar,dst=/scan/geometry.tar,readonly" in scan["run"]
    assert "image --input /scan/geometry.tar" in scan["run"]
    assert "--severity CRITICAL --ignore-unfixed --exit-code 1" in scan["run"]
    assert re.search(r"aquasec/trivy:[0-9.]+@sha256:[0-9a-f]{64} ", scan["run"])
    assert "continue-on-error" not in scan
    assert 'docker load --input "$RUNNER_TEMP/geometry.tar"' in push["run"]
    assert 'image="ghcr.io/${GITHUB_REPOSITORY_OWNER,,}/geometry:$GEOMETRY_VERSION"' in push["run"]


def test_the_ci_checks_own_tests_run_in_the_test_image_with_the_cad_kernel(wf):
    # The checks reopen STEP files with the image's OCP, so their tests run
    # where it is, restricted like the engine tests.
    steps = runs(wf["jobs"]["test"])
    built = next(i for i, r in enumerate(steps) if "geometry:tests" in r and "docker build" in r)
    checked = [i for i, r in enumerate(steps) if "pytest" in r and "images/geometry/ci" in r]
    assert len(checked) == 1 and checked[0] > built
    run = steps[checked[0]]
    for flag in ("--network none", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges",
                 "--user 10001:10001", "--tmpfs /tmp:"):
        assert flag in run, flag
    assert "src=$PWD,dst=/src,readonly" in run and "geometry:tests" in run
    assert "python -m pytest -q -p no:cacheprovider -rs images/geometry/ci" in run
    assert "grep -qi skipped" in run
    assert "PYTHON_IMAGE" not in yaml.safe_dump(wf)


def test_every_engine_and_runtime_test_runs_in_the_image_with_no_network(wf):
    steps = runs(wf["jobs"]["test"])
    built = next(i for i, r in enumerate(steps) if "geometry:tests" in r and "docker build" in r)
    # Test-only packages come from the CI checks' own requirements file.
    assert "--file - images/geometry/ci <<'EOF'" in steps[built]
    assert "COPY requirements.txt /tmp/ci-requirements.txt" in steps[built]
    assert "pip install --no-cache-dir -r /tmp/ci-requirements.txt" in steps[built] and "pip check" in steps[built]
    assert "USER 10001:10001" in steps[built]
    tested = [i for i, r in enumerate(steps) if "geometry:tests" in r and "docker run" in r and "/app/tests" in r]
    assert len(tested) == 1 and tested[0] > built
    run = steps[tested[0]]
    for flag in ("--network none", "--read-only", "--cap-drop ALL", "--security-opt no-new-privileges",
                 "--user 10001:10001", "--tmpfs /tmp:", "--memory 6g", "--cpus 4"):
        assert flag in run, flag
    assert "src=$PWD/images/geometry/tests,dst=/app/tests,readonly" in run
    # test_mesh.py runs the examples in mesh.md, which is not built into the image.
    assert "src=$PWD/images/geometry/mesh.md,dst=/app/mesh.md,readonly" in run
    assert "python -m pytest -q -p no:cacheprovider -rs tests" in run
    assert "pip" not in run.replace("pip check", "")
    # A test that skips did not run in the image; the step fails on it.
    assert "grep -qi skipped" in run


def test_the_real_worker_runs_restricted_and_is_checked_on_loopback(wf):
    steps = runs(wf["jobs"]["test"])
    started = next(i for i, r in enumerate(steps) if "--name geometry-worker" in r)
    run = steps[started]
    for flag in ("--detach", "--network none", "--read-only", "--tmpfs /tmp:", "--user 10001:10001",
                 "--cap-drop ALL", "--security-opt no-new-privileges", "--memory 6g", "--cpus 4",
                 "--pids-limit"):
        assert flag in run, flag
    assert run.rstrip().endswith("geometry:tested")
    checked = next(i for i, r in enumerate(steps) if "worker_checks.py http://127.0.0.1:8080" in r)
    assert checked > started
    run = steps[checked]
    for flag in ("--network container:geometry-worker", "--read-only", "--tmpfs /tmp:", "--user 10001:10001",
                 "--cap-drop ALL", "--security-opt no-new-privileges"):
        assert flag in run, flag
    assert "src=$PWD/images/geometry/ci,dst=/ci,readonly" in run
    # The checks run in the tested image, whose CAD kernel reopens the STEP file.
    assert re.search(r"geometry:tested \\\n\s*python /ci/worker_checks\.py http://127\.0\.0\.1:8080", run)
    log = next(s for s in wf["jobs"]["test"]["steps"] if "docker logs geometry-worker" in s.get("run", ""))
    assert log["if"] == "always()"


def test_the_workflow_checks_what_the_image_holds(wf):
    run = next(r for r in runs(wf["jobs"]["test"]) if "docker export" in r)
    assert "sed -n 's/^ARG BLENDER_VERSION=//p' images/geometry/Dockerfile" in run
    for path in ("app/geometry_worker/__main__.py",
                 "usr/share/doc/geometry/THIRD-PARTY-NOTICES",
                 "usr/share/doc/geometry/blender/COPYING",
                 "usr/share/doc/geometry/blender/GPL3-license.txt",
                 "usr/share/doc/geometry/blender/license.md",
                 'usr/share/doc/geometry/blender/blender-$blender.tar.xz'):
        assert path in run, path
    for absent in ("app/tests/", "app/ci/"):
        assert absent in run, absent
    inspect = next(r for r in runs(wf["jobs"]["test"]) if "docker image inspect" in r)
    assert "10001:10001" in inspect and "geometry_worker" in inspect
