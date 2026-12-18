"""The knowledge image's Dockerfile, version, docs and workflow, read as data.

Nothing here builds an image or reaches a registry. It checks what the
README promises: one digest-pinned Python 3.13 base, exact pins installed
as binary wheels, a non-root server on 8080 whose command the sync job can
override, and a workflow that tests on pull requests against throwaway
PostgreSQL 18 and Qdrant 1.16.3 containers that share one loopback and no
network, and publishes only from main, only the image it tested, never over
an existing tag.
"""
from __future__ import annotations

import re
import shlex
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
IMAGE = ROOT / "images/knowledge"
DOCKERFILE = IMAGE / "Dockerfile"
WORKFLOW = ROOT / ".github/workflows/knowledge-image.yml"
DIGEST = r"@sha256:[0-9a-f]{64}"
POSTGRES = ("docker.io/library/postgres:18.7-alpine3.25"
            "@sha256:8b91ad9fee480dd9c050dd82285299bd6922db2a7cf19afb00fdb936ec561ce5")
QDRANT = "docker.io/qdrant/qdrant:v1.16.3@sha256:0425e3e03e7fd9b3dc95c4214546afe19de2eb2e28ca621441a56663ac6e1f46"
# The store tests drop tables, so they run only against throwaway stores on
# their own loopback, under a database and user named for tests.
STORE_ENV = {"KNOWLEDGE_TEST_STORES": "true", "KNOWLEDGE_TEST_DISPOSABLE": "true", "PGHOST": "127.0.0.1",
             "PGPORT": "5432", "PGDATABASE": "knowledge_test", "PGUSER": "knowledge_test",
             "QDRANT_URL": "http://127.0.0.1:6333"}
# Read only, never built in. PROVIDER.md is there because a provider test checks it against the code.
MOUNTED = ("tests", "pytest.ini", "requirements-test.txt", "evaluation", "PROVIDER.md")
START, EVERY_TEST = "Start PostgreSQL 18 and Qdrant 1.16.3 on one loopback", "Run every test inside the image"
SWITCHES = {"--rm", "--detach", "--read-only"}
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


def commands(script):
    """A shell script as its simple commands: quotes resolved, split at newlines, ;, & and |."""
    lexer = shlex.shlex(re.sub(r"\\\n", " ", script), posix=True, punctuation_chars=";&|\n")
    lexer.whitespace, lexer.whitespace_split = " \t", True
    out, current = [], []
    for token in lexer:
        if token and set(token) <= set(";&|\n"):
            out, current = out + [current] * bool(current), []
        else:
            current.append(token)
    return out + [current] * bool(current)


def docker_runs(job):
    """Every `docker run` in a job: (step name, [(option, value)], image and command)."""
    for step in job["steps"]:
        for cmd in commands(step.get("run", "")):
            if cmd[:2] != ["docker", "run"]:
                continue
            opts, i = [], 2
            while cmd[i].startswith("-"):
                value = "" if cmd[i] in SWITCHES else cmd[i + 1]
                opts.append((cmd[i], value))
                i += 1 if cmd[i] in SWITCHES else 2
            yield step.get("name", ""), opts, cmd[i:]


def option(opts, flag):
    return [value for name, value in opts if name == flag]


def env_of(opts):
    return dict(value.split("=", 1) for value in option(opts, "--env"))


def pairs(args):
    return set(zip(args, args[1:]))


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
    assert {"tests", "ci", "evaluation", "**/__pycache__"} <= set(ignored)


def test_version_and_changelog_agree():
    version = (IMAGE / "VERSION").read_text().strip()
    assert version == "0.1.3"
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


def test_the_stores_are_the_clusters_pinned_images(workflow):
    assert workflow["jobs"]["test"]["env"] == {"POSTGRES_IMAGE": POSTGRES, "QDRANT_IMAGE": QDRANT}


def test_the_stores_share_one_loopback_and_nothing_else(workflow):
    job = workflow["jobs"]["test"]
    named = {option(opts, "--name")[0]: (opts, rest) for _, opts, rest in docker_runs(job) if option(opts, "--name")}
    postgres, qdrant = named["postgres"], named["qdrant"]
    assert option(postgres[0], "--network") == ["none"] and postgres[1] == ["$POSTGRES_IMAGE"]
    assert env_of(postgres[0]) == {"POSTGRES_USER": "knowledge_test", "POSTGRES_DB": "knowledge_test",
                                   "POSTGRES_PASSWORD": "$pg_password"}
    assert option(qdrant[0], "--network") == ["container:postgres"] and qdrant[1] == ["$QDRANT_IMAGE"]
    assert env_of(qdrant[0]) == {"QDRANT__SERVICE__API_KEY": "$qdrant_key", "QDRANT__TELEMETRY_DISABLED": "true"}
    for _, opts, _ in docker_runs(job):
        assert len(option(opts, "--network")) == 1
        assert option(opts, "--network")[0] in ("none", "container:postgres", "container:knowledge-server")
        assert not {"-p", "-P", "--publish", "--publish-all", "--add-host"} & {flag for flag, _ in opts}
    assert "docker network" not in WORKFLOW.read_text()


def test_the_stores_get_random_credentials_and_are_ready_first(workflow):
    job = workflow["jobs"]["test"]
    names = [s.get("name") for s in job["steps"]]
    start = steps(job)[START]["run"]
    assert names.index(START) < names.index(EVERY_TEST)
    assert start.count("openssl rand -hex") == 2 and start.count("::add-mask::") == 2
    assert "printf 'PGPASSWORD=%s\\nQDRANT_API_KEY=%s\\n'" in start
    ready = [cmd for cmd in commands(start) if cmd[:4] == ["docker", "exec", "postgres", "pg_isready"]]
    assert ready and all(pairs(cmd[4:]) >= {("--host", "127.0.0.1"), ("--port", "5432"),
                                            ("--username", "knowledge_test"), ("--dbname", "knowledge_test")}
                         for cmd in ready)
    probes = [(opts, rest) for name, opts, rest in docker_runs(job) if name == START and not option(opts, "--name")]
    assert len(probes) == 1 and option(probes[0][0], "--network") == ["container:postgres"]
    assert "http://127.0.0.1:6333/readyz" in " ".join(probes[0][1])


def test_every_test_runs_in_the_image_against_the_loopback_stores(workflow):
    (name, opts, rest), = [run for run in docker_runs(workflow["jobs"]["test"]) if run[0] == EVERY_TEST]
    assert option(opts, "--network") == ["container:postgres"]
    assert env_of(opts) == STORE_ENV
    assert option(opts, "--env-file") == ["$RUNNER_TEMP/stores.env"]
    for flag in (("--read-only", ""), ("--cap-drop", "ALL"), ("--security-opt", "no-new-privileges"),
                 ("--user", "10001:10001")):
        assert flag in opts
    mounts = [dict(part.partition("=")[::2] for part in m.split(",")) for m in option(opts, "--mount")]
    assert all(m.keys() == {"type", "src", "dst", "readonly"} and m["type"] == "bind" for m in mounts)
    assert {m["src"].removeprefix("$PWD/images/knowledge/"): m["dst"] for m in mounts} == {
        entry: f"/app/{entry}" for entry in MOUNTED}
    assert rest[0] == "knowledge:tests" and "-rs tests" in rest[-1] and "grep -qi skipped" in rest[-1]
    assert "OPENROUTER" not in WORKFLOW.read_text()
    assert "secrets." not in WORKFLOW.read_text().replace("secrets.GITHUB_TOKEN", "")


def test_the_tests_see_every_file_they_read():
    """Each top-level entry is in the image, mounted for the tests, or build and docs only."""
    built, other = {"knowledge", "requirements.txt"}, {"Dockerfile", ".dockerignore", "VERSION", "ci"}
    entries = {p.name for p in IMAGE.iterdir() if p.name not in ("__pycache__", ".pytest_cache")}
    unplaced = {e for e in entries if e not in built | set(MOUNTED) | other and not e.endswith(".md")}
    assert not unplaced
    assert set(MOUNTED) <= entries


def test_the_image_holds_the_package_only(workflow):
    check = steps(workflow["jobs"]["test"])["Check what the image holds"]["run"]
    assert "for d in app/tests/ app/ci/ app/evaluation/; do" in check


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
