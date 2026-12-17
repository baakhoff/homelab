"""The knowledge image's Dockerfile, version, docs and workflow, read as data.

Nothing here builds an image or reaches a registry. It checks what the
README promises: one digest-pinned Python 3.13 base, exact pins installed
as binary wheels, a non-root server on 8080 whose command the sync job can
override, and a workflow that tests on pull requests against real
PostgreSQL 18 and Qdrant 1.16.3 containers with no internet, and publishes
only from main, only the image it tested, never over an existing tag.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
IMAGE = ROOT / "images/knowledge"
DOCKERFILE = IMAGE / "Dockerfile"
WORKFLOW = ROOT / ".github/workflows/knowledge-image.yml"
DIGEST = r"@sha256:[0-9a-f]{64}"
MAIN_GATE = "github.ref == 'refs/heads/main' && (github.event_name == 'push' || github.event_name == 'workflow_dispatch')"


def instructions():
    text = re.sub(r"\\\n", " ", DOCKERFILE.read_text())
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    return [re.sub(r"\s+", " ", ln) for ln in lines]


@pytest.fixture(scope="module")
def workflow():
    return yaml.safe_load(WORKFLOW.read_text())


def steps(job):
    return {s.get("name", s.get("uses")): s for s in job["steps"]}


# -- Dockerfile ----------------------------------------------------------------

def test_one_stage_on_a_digest_pinned_python_3_13_slim_base():
    froms = [ln for ln in instructions() if ln.startswith("FROM ")]
    assert len(froms) == 1
    assert re.fullmatch(rf"FROM docker\.io/library/python:3\.13\.\d+-slim-trixie{DIGEST}", froms[0])


def test_the_pins_are_installed_as_wheels_and_checked():
    run = " ".join(ln for ln in instructions() if ln.startswith("RUN "))
    assert "--only-binary=:all: -r requirements.txt" in run and "pip check" in run
    assert "apt-get upgrade" in run
    assert "requirements-test.txt" not in DOCKERFILE.read_text()


def test_the_server_runs_unprivileged_and_the_command_is_overridable():
    lines = instructions()
    assert "USER 10001:10001" in lines and "EXPOSE 8080" in lines
    assert lines[-1] == 'CMD ["python", "-m", "knowledge"]'
    assert not any(ln.startswith("ENTRYPOINT") for ln in lines)
    env = " ".join(ln for ln in lines if ln.startswith("ENV "))
    for setting in ("PYTHONDONTWRITEBYTECODE=1", "PYTHONUNBUFFERED=1", "HOME=/tmp", "TMPDIR=/tmp"):
        assert setting in env


def test_only_the_package_is_copied_in():
    copies = [ln for ln in instructions() if ln.startswith("COPY ")]
    assert copies == ["COPY requirements.txt .", "COPY knowledge knowledge"]
    ignored = (IMAGE / ".dockerignore").read_text().split()
    assert {"tests", "ci", "**/__pycache__"} <= set(ignored)


def test_version_and_changelog_agree():
    version = (IMAGE / "VERSION").read_text().strip()
    assert version == "0.1.0"
    assert re.search(rf"^## {re.escape(version)}\b", (IMAGE / "CHANGELOG.md").read_text(), re.M)


# -- workflow ------------------------------------------------------------------

def test_it_runs_for_the_image_and_itself_and_reads_by_default(workflow):
    on = workflow[True]  # PyYAML reads the key `on` as True
    paths = ["images/knowledge/**", ".github/workflows/knowledge-image.yml"]
    assert on["push"] == {"branches": ["main"], "paths": paths}
    assert on["pull_request"] == {"paths": paths}
    assert workflow["permissions"] == {"contents": "read"}


def test_pull_requests_only_build_and_test(workflow):
    test = workflow["jobs"]["test"]
    assert "permissions" not in test
    for step in test["steps"]:
        if "Save" in step.get("name", "") or step.get("uses", "").startswith("actions/upload-artifact"):
            assert step["if"] == MAIN_GATE
    publish = workflow["jobs"]["publish"]
    assert publish["if"] == MAIN_GATE and publish["needs"] == "test"
    assert publish["permissions"] == {"contents": "read", "packages": "write"}


def test_the_tests_run_in_the_image_against_real_stores_without_internet(workflow):
    text = WORKFLOW.read_text()
    assert "docker network create --internal" in text
    assert re.search(rf"docker\.io/library/postgres:18\.\d+-trixie{DIGEST}", text)
    assert re.search(rf"docker\.io/qdrant/qdrant:v1\.16\.3{DIGEST}", text)
    run = steps(workflow["jobs"]["test"])["Run every test inside the image"]["run"]
    for flag in ("--read-only", "--cap-drop ALL", "--security-opt no-new-privileges", "--user 10001:10001",
                 "--network knowledge-ci", "KNOWLEDGE_TEST_STORES=true"):
        assert flag in run
    assert "grep -qi skipped" in run
    assert "OPENROUTER" not in text and "secrets." not in text.replace("secrets.GITHUB_TOKEN", "")


def test_the_real_server_is_checked_with_no_network(workflow):
    test = steps(workflow["jobs"]["test"])
    start = test["Start the server with no network"]["run"]
    assert "--network none" in start and "--read-only" in start and "knowledge:tested" in start
    assert "server_checks.py" in test["Check the server over HTTP"]["run"]


def test_publish_pushes_the_tested_image_once(workflow):
    publish = steps(workflow["jobs"]["publish"])
    assert "images/knowledge/ci/check_ghcr_tag.py" in publish["Check whether the production tag already exists"]["run"]
    for name in ("Scan for critical CVEs with a fix", "Push the tested image"):
        assert publish[name]["if"] == "steps.release_tag.outputs.absent == 'true'"
    push = publish["Push the tested image"]["run"]
    assert "docker load" in push and "docker build" not in push
    assert '/knowledge:$KNOWLEDGE_VERSION' in push
    assert re.search(rf"aquasec/trivy:[\d.]+{DIGEST}", publish["Scan for critical CVEs with a fix"]["run"])
