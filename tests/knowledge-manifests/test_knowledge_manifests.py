"""The knowledge base's manifests and docs, read as data.

Nothing here talks to a cluster. It parses clusters/lab/knowledge/, the doors
its pods use in the source namespaces, the backup driver's files and lab-mcp's
Deployment. It checks compatible settings, encrypted Secret structure,
workload hardening and documented network paths. The actual checkout and
synthetic activation/maintenance candidates share the same state-dependent
validation. Operator and runtime checks are separate; this suite does not
establish that a change has been applied.
"""
from __future__ import annotations

import ast
import copy
import functools
import io
import ipaddress
import json
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
LAB = ROOT / "clusters/lab"
KB = LAB / "knowledge"
SOURCES_PY = ROOT / "images/knowledge/knowledge/sources.py"
RUNBOOK = ROOT / "docs/runbooks/knowledge.md"
ADR = ROOT / "docs/decisions/0012-knowledge-base-is-a-gated-derived-index.md"
BACKUP_CRONJOB = LAB / "backup/cronjob-backup.yaml"
BACKUP_RBAC = LAB / "backup/rbac.yaml"
KB_BACKUP_RBAC = KB / "backup-rbac.yaml"
BACKUP_DRIVER = LAB / "backup/driver-script.yaml"
LAB_MCP_DEPLOYMENT = LAB / "lab-mcp/deployment.yaml"
ALLOY = LAB / "logging/alloy.yaml"

FILES = {
    "README.md", "namespace.yaml", "resourcequota.yaml", "deployment.yaml", "service.yaml",
    "cronjob.yaml", "postgres.yaml", "qdrant.yaml", "networkpolicy.yaml", "alerts.yaml", "backup-rbac.yaml",
}
# The owner's, encrypted, added at the first activation step and never before.
SECRET_FILE = "secret.sops.yaml"
SECRET = "knowledge-runtime"
API_IMAGE = "ghcr.io/baakhoff/knowledge:0.1.3"
PG_IMAGE = ("docker.io/library/postgres:18.7-alpine3.25"
            "@sha256:8b91ad9fee480dd9c050dd82285299bd6922db2a7cf19afb00fdb936ec561ce5")
# docker-library/postgres's commit for 18.7 (official-images library/postgres GitCommit).
PG_COMMIT = "5f4fd2610c1a678ef1bc7ec2962e39f32d895387"
QDRANT_IMAGE = ("docker.io/qdrant/qdrant:v1.16.3"
                "@sha256:0425e3e03e7fd9b3dc95c4214546afe19de2eb2e28ca621441a56663ac6e1f46")
KNOWLEDGE_URL = "http://knowledge.knowledge.svc.cluster.local"
SOURCES = ("outline", "paperless", "karakeep", "vikunja")
SOURCE_KEYS = {
    "outline": "OUTLINE_API_KEY", "paperless": "PAPERLESS_API_TOKEN",
    "karakeep": "KARAKEEP_API_KEY", "vikunja": "VIKUNJA_API_TOKEN",
}
CORE_KEYS = {"OPENROUTER_API_KEY", "PGPASSWORD", "QDRANT_API_KEY"}
TOKEN = "KNOWLEDGE_TOKEN"
PLAIN_ENV = {
    "PGHOST": "postgres.knowledge.svc.cluster.local", "PGPORT": "5432",
    "PGDATABASE": "knowledge", "PGUSER": "knowledge",
    "QDRANT_URL": "http://qdrant.knowledge.svc.cluster.local:6333",
    "TMPDIR": "/tmp", "HOME": "/tmp",
}
GATES = ("KNOWLEDGE_SOURCES", "KNOWLEDGE_ZDR_VERIFIED")
OFF_GATES = {"KNOWLEDGE_SOURCES": "", "KNOWLEDGE_ZDR_VERIFIED": "false"}
BACKUP_TARGET = "knowledge/data-postgres-0"
BACKUP_SECRET = LAB / "backup/restic-repo-knowledge.sops.yaml"
MCP_SECRET = LAB / "lab-mcp/secret.sops.yaml"
RESTIC_KEYS = {"RESTIC_REPOSITORY", "RESTIC_PASSWORD", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"}
QDRANT_ENV = {
    "QDRANT__SERVICE__ENABLE_CORS": "false",
    "QDRANT__SERVICE__ENABLE_STATIC_CONTENT": "false",
    "QDRANT__TELEMETRY_DISABLED": "true",
    "QDRANT__LOG_LEVEL": "WARN",
    "QDRANT__STORAGE__STORAGE_PATH": "/qdrant/storage",
    "QDRANT__STORAGE__SNAPSHOTS_PATH": "/qdrant/snapshots",
    "QDRANT_INIT_FILE_PATH": "/qdrant/init/.qdrant-initialized",
}
# What the backup driver's restic Job asks for (backup/driver-script.yaml).
RESTIC = {"cpu": "100m", "memory": "256Mi", "limit": "1Gi"}
PUBLIC_FILES = [KB, RUNBOOK, ADR, LAB / "notes/networkpolicy-knowledge.yaml",
                LAB / "karakeep/networkpolicy-knowledge.yaml", LAB / "vikunja/networkpolicy-knowledge.yaml",
                Path(__file__).parent]


def public_paths(paths):
    return (path for path in paths if not path.name.endswith(".sops.yaml"))


def load(path):
    docs = [d for d in yaml.safe_load_all(path.read_text()) if d]
    assert docs, f"{path} holds no documents"
    return docs


def one(path, kind, name=None):
    found = [d for d in load(path) if d["kind"] == kind and name in (None, d["metadata"]["name"])]
    assert len(found) == 1, f"{path}: {len(found)} {kind} named {name}"
    return found[0]


def quantity(value):
    value = str(value)
    units = {"m": 1e-3, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30}
    for unit, factor in units.items():
        if value.endswith(unit):
            return float(value[: -len(unit)]) * factor
    return float(value)


def template(obj):
    spec = obj["spec"]["jobTemplate"]["spec"] if obj["kind"] == "CronJob" else obj["spec"]
    return spec["template"]


def containers(obj):
    return template(obj)["spec"]["containers"]


def env(obj):
    return {e["name"]: e for c in containers(obj) for e in c.get("env", [])}


def plain(obj, name, default=None):
    entry = env(obj).get(name)
    return default if entry is None else entry.get("value")


def set_plain(obj, name, value):
    for c in containers(obj):
        for entry in c.get("env", []):
            if entry["name"] == name:
                entry["value"] = value
                return
    containers(obj)[0].setdefault("env", []).append({"name": name, "value": value})


def checkout():
    return copy.deepcopy({
        "api": one(KB / "deployment.yaml", "Deployment", "knowledge"),
        "sync": one(KB / "cronjob.yaml", "CronJob", "knowledge-sync"),
        "postgres": one(KB / "postgres.yaml", "StatefulSet", "postgres"),
        "qdrant": one(KB / "qdrant.yaml", "StatefulSet", "qdrant"),
        "backup": one(BACKUP_CRONJOB, "CronJob"),
        "mcp": one(LAB_MCP_DEPLOYMENT, "Deployment", "lab-mcp"),
    })


# The sync's init container waits for its destinations; its targets follow the sources.
WAIT = "wait-for-network"


def wait_container(sync):
    inits = template(sync)["spec"].get("initContainers", [])
    assert [c["name"] for c in inits] == [WAIT], f"the sync needs exactly one init container, {WAIT}"
    return inits[0]


def wait_targets(sync):
    return wait_container(sync)["args"][1:]


def set_wait_targets(m, targets):
    init = wait_container(m["sync"])
    init["args"] = [init["args"][0], *targets]


def edit_targets(edit):
    return lambda m: set_wait_targets(m, edit(wait_targets(m["sync"])))


@functools.cache
def source_targets():
    """host:port of each source, read from the adapters' `name, key, origin = ...` lines."""
    found = {}
    for node in ast.walk(ast.parse(SOURCES_PY.read_text())):
        for stmt in node.body if isinstance(node, ast.ClassDef) else ():
            if (isinstance(stmt, ast.Assign) and isinstance(stmt.targets[0], ast.Tuple)
                    and [ast.unparse(t) for t in stmt.targets[0].elts] == ["name", "key", "origin"]):
                name, _, origin = ast.literal_eval(stmt.value)
                url = urlsplit(origin)
                found[name] = f"{url.hostname}:{url.port or {'http': 80, 'https': 443}[url.scheme]}"
    assert set(found) == set(SOURCES), "sources.py and the suite disagree on the sources"
    return found


def add_wait_target(m, source):
    set_wait_targets(m, [*wait_targets(m["sync"]), source_targets()[source]])


def store_targets(sync):
    qdrant = urlsplit(plain(sync, "QDRANT_URL"))
    return [f"{plain(sync, 'PGHOST')}:{plain(sync, 'PGPORT')}", f"{qdrant.hostname}:{qdrant.port or 80}"]


def validate_sync_targets(sync):
    def refuse(why):
        raise AssertionError(f"not a documented phase: {why}")

    targets, enabled, known = wait_targets(sync), parse_sources(plain(sync, "KNOWLEDGE_SOURCES")), source_targets()
    if len(set(targets)) != len(targets):
        refuse("a duplicate wait target")
    if targets[:2] != store_targets(sync):
        refuse("the first two wait targets are the stores, Postgres then Qdrant")
    for name in enabled:
        if known[name] not in targets:
            refuse(f"an enabled source without its wait target: {name}")
    if [t for t in targets[2:] if t not in known.values()]:
        refuse("a wait target that is not a known source")  # A cleared source's target may stay.


# Check compatible settings, not the history of a checkout or operator proofs.
def parse_sources(value):
    if value == "":
        return []
    names = value.split(",") if isinstance(value, str) else []
    if not names or any(n not in SOURCES for n in names) or len(set(names)) != len(names):
        raise AssertionError("not a documented phase: invalid KNOWLEDGE_SOURCES")
    return names


def state(m):
    def setting(obj, name, default=None):
        entries = [e for c in containers(obj) for e in c.get("env", []) if e["name"] == name]
        assert not entries or (len(entries) == 1 and set(entries[0]) == {"name", "value"}), \
            f"not a documented phase: {name} must be a single literal"
        return default if not entries else entries[0]["value"]

    targets = setting(m["backup"], "BACKUP_TARGETS").split()
    assert [t for t in targets if t.startswith("knowledge/")] in ([], [BACKUP_TARGET]), \
        "not a documented phase: unexpected or duplicate knowledge backup target"
    return {
        "postgres": m["postgres"]["spec"].get("replicas"),
        "qdrant": m["qdrant"]["spec"].get("replicas"),
        "api": m["api"]["spec"].get("replicas"),
        "suspend": m["sync"]["spec"].get("suspend"),
        "policy": m["sync"]["spec"].get("concurrencyPolicy"),
        "gates": {k: tuple(setting(m[k], g) for g in GATES) for k in ("api", "sync")},
        "backup": BACKUP_TARGET in targets,
        "mcp": setting(m["mcp"], "KNOWLEDGE_URL", ""),
    }


def phase_of(s):
    def refuse(why):
        raise AssertionError(f"not a documented phase: {why}")

    if s["policy"] != "Forbid" or not isinstance(s["suspend"], bool):
        refuse("the sync must be a Forbid CronJob with suspend set")
    if any(type(s[k]) is not int or s[k] not in (0, 1) for k in ("postgres", "qdrant", "api")):
        refuse("one replica at most, set explicitly")
    if s["gates"]["api"] != s["gates"]["sync"]:
        refuse("the API and the sync disagree on the gates")
    raw, zdr = s["gates"]["api"]
    if zdr not in ("true", "false"):
        refuse("invalid KNOWLEDGE_ZDR_VERIFIED")
    if s["mcp"] not in ("", KNOWLEDGE_URL):
        refuse("invalid KNOWLEDGE_URL")
    sources, approved = parse_sources(raw), zdr == "true"
    stores, api, scheduled = s["postgres"] + s["qdrant"], s["api"] == 1, not s["suspend"]
    if stores == 1:
        refuse("the two stores start and stop together")
    if (api or scheduled or sources) and not stores:
        refuse("the API, the sync or a source without the stores")
    if s["backup"] and not stores:
        refuse("the backup target must be removed before store maintenance")
    if (approved or api or scheduled or sources) and not s["backup"]:
        refuse("before the database is in the nightly backup")
    if (api or scheduled or sources) and not approved:
        refuse("before the ZDR approval")
    if api and not sources:
        refuse("the API before a source is indexed")
    if scheduled and not api:
        refuse("a schedule without the API")
    if s["mcp"] and not scheduled:
        refuse("MCP before the schedule runs")
    if s["mcp"]:
        return "mcp"
    if scheduled:
        return "scheduled"
    if api:
        return "serving"
    if sources:
        return "indexing"
    if not stores:
        return "off"  # Also the maintenance settings, with claims/Secret retained.
    return "approved" if approved else "backed-up" if s["backup"] else "stores"


def step_stores(m):
    m["postgres"]["spec"]["replicas"] = m["qdrant"]["spec"]["replicas"] = 1


def step_backup(m):
    set_plain(m["backup"], "BACKUP_TARGETS", plain(m["backup"], "BACKUP_TARGETS") + " " + BACKUP_TARGET)


def gate(name, value):
    def step(m):
        for k in ("api", "sync"):
            set_plain(m[k], name, value)
    return step


def step_api(m):
    m["api"]["spec"]["replicas"] = 1


def step_schedule(m):
    m["sync"]["spec"]["suspend"] = False


def step_mcp(m):
    set_plain(m["mcp"], "KNOWLEDGE_URL", KNOWLEDGE_URL)


def enable_sources(value):
    # A source's wait target comes in the same commit as its place in KNOWLEDGE_SOURCES.
    def step(m):
        gate("KNOWLEDGE_SOURCES", value)(m)
        add_wait_target(m, value.split(",")[-1])
    return step


STEPS = [
    ("Start the stores", step_stores, "stores"),
    ("Add the database to the nightly backup", step_backup, "backed-up"),
    ("Approve the provider", gate("KNOWLEDGE_ZDR_VERIFIED", "true"), "approved"),
    ("Index the first source", enable_sources("outline"), "indexing"),
    ("Start the API", step_api, "serving"),
    ("Schedule the sync", step_schedule, "scheduled"),
    ("Turn on the lab-mcp tools", step_mcp, "mcp"),
    ("Add the next source", enable_sources("outline,paperless"), "mcp"),
]


def off_fixture():
    # Copy the invariant shape, but never use the checkout's activation state
    # as the starting point for the synthetic rollout.
    m = checkout()
    stop_stores(m)
    stop_api(m)
    stop_schedule(m)
    stop_mcp(m)
    drop_backup(m)
    for name, value in OFF_GATES.items():
        gate(name, value)(m)
    set_wait_targets(m, store_targets(m["sync"]))
    return m


def after(n):
    m = off_fixture()
    for _, step, _ in STEPS[:n]:
        step(m)
    return m


def validate_candidate_settings(m, *, runtime=None, backup_secret=None, mcp_secret=None, network=None):
    s = state(m)
    phase = phase_of(s)
    validate_credentials(s, runtime, backup_secret, mcp_secret)
    validate_candidate_workloads(m, s, network)
    return phase


def validate_candidate_workloads(m, s, network=None):
    if s["mcp"]:
        validate_mcp_access(m, network)
    validate_sync_shape(m["sync"], m["backup"])
    for name, claim, size in STORE_CLAIMS:
        validate_store_claim(m[name], claim, size)
    validate_backup_target(m["postgres"], m["backup"])


class SecretManifestError(AssertionError):
    """Only fixed diagnostics; never include manifest values or parser context."""


def secret_text(path):
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError):
        raise SecretManifestError(f"cannot read Secret manifest {path.name}") from None


def test_checkout_has_compatible_settings():
    m = checkout()
    s = state(m)
    phase_of(s)
    try:
        validate_credentials(s, secret_text(KB / SECRET_FILE), secret_text(BACKUP_SECRET),
                             secret_text(MCP_SECRET) if s["mcp"] else None)
    except SecretManifestError as exc:
        # Pytest's traceback can print arguments even with exception chaining
        # suppressed. Emit only the fixed diagnostic at the checkout boundary.
        pytest.fail(str(exc), pytrace=False)
    validate_candidate_workloads(m, s)


@pytest.mark.parametrize("n", range(len(STEPS) + 1))
def test_activation_candidates_pass_checkout_checks(n):
    expected = STEPS[n - 1][2] if n else "off"
    assert validate_fixture(after(n)) == expected


@pytest.mark.parametrize("n", range(1, 7), ids=[STEPS[n][0] for n in range(1, 7)])
def test_skipping_a_prerequisite_produces_incompatible_settings(n):
    m = off_fixture()
    for i, (_, step, _) in enumerate(STEPS[: n + 1]):
        if i != n - 1:
            step(m)
    with pytest.raises(AssertionError, match="not a documented phase"):
        phase_of(state(m))


def stop_mcp(m):
    set_plain(m["mcp"], "KNOWLEDGE_URL", "")


def stop_schedule(m):
    m["sync"]["spec"]["suspend"] = True


def stop_api(m):
    m["api"]["spec"]["replicas"] = 0


def stop_stores(m):
    m["postgres"]["spec"]["replicas"] = m["qdrant"]["spec"]["replicas"] = 0


def test_rollback_passes_only_through_documented_phases():
    m, seen = after(len(STEPS)), []
    for undo in (stop_mcp, stop_schedule, stop_api, gate("KNOWLEDGE_SOURCES", ""),
                 gate("KNOWLEDGE_ZDR_VERIFIED", "false"), drop_backup, stop_stores):
        undo(m)
        seen.append(validate_fixture(m, retain_runtime=True, retain_backup=True))
    assert seen == ["scheduled", "serving", "indexing", "approved", "backed-up", "stores", "off"]


def emergency_stop(m):
    for undo in (stop_mcp, stop_schedule, stop_api, gate("KNOWLEDGE_SOURCES", ""),
                 gate("KNOWLEDGE_ZDR_VERIFIED", "false")):
        undo(m)


@pytest.mark.parametrize("n", range(1, len(STEPS) + 1))
def test_emergency_stop_disables_even_manual_indexing(n):
    m = after(n)
    emergency_stop(m)
    assert state(m)["gates"] == {"api": ("", "false"), "sync": ("", "false")}
    assert validate_fixture(m) in ("stores", "backed-up")


def test_store_maintenance_cannot_leave_backup_pointing_at_missing_pvc():
    m = after(3)
    stop_stores(m)
    with pytest.raises(AssertionError, match="not a documented phase"):
        validate_fixture(m)


def test_manual_and_scheduled_jobs_share_a_shutdown_selector():
    sync = checkout()["sync"]["spec"]["jobTemplate"]
    label = {"app.kubernetes.io/name": "knowledge-sync"}
    assert sync.get("metadata", {}).get("labels") == label
    assert sync["spec"]["template"]["metadata"]["labels"] == label


@pytest.mark.parametrize("n", range(4, len(STEPS) + 1))
def test_rebuild_keeps_the_approved_source_set_and_resumes_only_prior_work(n):
    m = after(n)
    original = state(m)
    sources = original["gates"]["api"][0]
    emergency_stop(m)
    assert validate_fixture(m) == "backed-up"
    for change, phase in ((drop_backup, "stores"), (stop_stores, "off"),
                          (step_stores, "stores"), (step_backup, "backed-up"),
                          (gate("KNOWLEDGE_ZDR_VERIFIED", "true"), "approved"),
                          (gate("KNOWLEDGE_SOURCES", sources), "indexing")):
        change(m)
        assert validate_fixture(m, retain_runtime=True, retain_backup=True) == phase
    for flag, change, phase in ((original["api"], step_api, "serving"),
                                (not original["suspend"], step_schedule, "scheduled"),
                                (original["mcp"], step_mcp, "mcp")):
        if flag:
            change(m)
            assert validate_fixture(m) == phase
    assert state(m) == original


def test_retirement_reaches_off_after_quiescence():
    m = after(len(STEPS))
    emergency_stop(m)
    assert validate_fixture(m) == "backed-up"
    drop_backup(m)
    assert validate_fixture(m, retain_backup=True) == "stores"
    stop_stores(m)
    assert validate_fixture(m, retain_runtime=True, retain_backup=True) == "off"
    assert validate_fixture(m) == "off"
    assert state(m) == state(off_fixture())


def drop_backup(m):
    set_plain(m["backup"], "BACKUP_TARGETS", plain(m["backup"], "BACKUP_TARGETS").replace(BACKUP_TARGET, ""))


UNSAFE = [
    (0, "the API on with nothing approved", step_api),
    (0, "the schedule on with nothing approved", step_schedule),
    (0, "a source before anything", gate("KNOWLEDGE_SOURCES", "outline")),
    (0, "the approval before the backup", gate("KNOWLEDGE_ZDR_VERIFIED", "true")),
    (0, "the backup target before the stores", step_backup),
    (0, "MCP first", step_mcp),
    (1, "one store without the other", lambda m: m["qdrant"]["spec"].update(replicas=0)),
    (2, "indexing before the approval", gate("KNOWLEDGE_SOURCES", "outline")),
    (2, "the API before the approval", step_api),
    (3, "the API before a source", step_api),
    (3, "gates that differ between API and sync", lambda m: set_plain(m["api"], "KNOWLEDGE_SOURCES", "outline")),
    (3, "the backup target removed after the approval", drop_backup),
    (4, "the schedule before the API", step_schedule),
    (4, "MCP before the API", step_mcp),
    (5, "MCP before the schedule", step_mcp),
    (5, "the sources removed under the API", gate("KNOWLEDGE_SOURCES", "")),
    (6, "the backup target removed while scheduled", drop_backup),
    (6, "a store stopped under the schedule", lambda m: m["qdrant"]["spec"].update(replicas=0)),
    (6, "two Postgres replicas", lambda m: m["postgres"]["spec"].update(replicas=2)),
    (6, "two API replicas", lambda m: m["api"]["spec"].update(replicas=2)),
    (6, "overlapping syncs", lambda m: m["sync"]["spec"].update(concurrencyPolicy="Allow")),
    (6, "suspend left unset", lambda m: m["sync"]["spec"].pop("suspend")),
    (7, "the approval withdrawn under MCP", gate("KNOWLEDGE_ZDR_VERIFIED", "false")),
    (7, "another KNOWLEDGE_URL", lambda m: set_plain(m["mcp"], "KNOWLEDGE_URL", KNOWLEDGE_URL + ":8080")),
    (4, "an enabled source without its wait target", edit_targets(lambda t: t[:2])),
    (4, "an unknown wait target", edit_targets(lambda t: [*t, "unknown.knowledge.svc.cluster.local:80"])),
    (4, "a duplicate wait target", edit_targets(lambda t: [*t, t[2]])),
    (4, "no Postgres wait target", edit_targets(lambda t: t[1:])),
    (4, "no Qdrant wait target", edit_targets(lambda t: [t[0], *t[2:]])),
    (4, "the store wait targets swapped", edit_targets(lambda t: [t[1], t[0], *t[2:]])),
    (4, "the Postgres wait target on another port", edit_targets(lambda t: [t[0].replace(":5432", ":5433"), *t[1:]])),
    (4, "a source's wait target on another port", edit_targets(lambda t: [*t[:2], t[2].replace(":80", ":3000")])),
    (7, "the next source without its wait target", gate("KNOWLEDGE_SOURCES", "outline,paperless")),
    (7, "the next source with another source's wait target",
     lambda m: (gate("KNOWLEDGE_SOURCES", "outline,paperless")(m), add_wait_target(m, "karakeep"))),
] + [
    (4, f"KNOWLEDGE_ZDR_VERIFIED={v!r}", gate("KNOWLEDGE_ZDR_VERIFIED", v))
    for v in ("True", "yes", "1", "", " true")
] + [
    (6, f"KNOWLEDGE_SOURCES={v!r}", gate("KNOWLEDGE_SOURCES", v))
    for v in ("outline,outline", "outline,", ",outline", "Outline", " outline", "outline paperless",
              "outline;paperless", "telegram", "outline,paperless,karakeep,vikunja,notes")
]


@pytest.mark.parametrize("base,why,mutate", UNSAFE, ids=[u[1] for u in UNSAFE])
def test_unsafe_combinations_are_refused(base, why, mutate):
    m = after(base)
    phase_of(state(m))
    validate_sync_targets(m["sync"])
    mutate(m)
    with pytest.raises(AssertionError, match="not a documented phase"):
        phase_of(state(m))
        validate_sync_targets(m["sync"])


def test_a_wait_target_may_outlive_its_source_so_the_stop_and_rollback_steps_work():
    m = after(len(STEPS))
    gate("KNOWLEDGE_SOURCES", "outline")(m)
    assert source_targets()["paperless"] in wait_targets(m["sync"])
    assert validate_fixture(m) == "mcp"


def test_every_source_together_is_a_documented_phase():
    m = after(len(STEPS))
    gate("KNOWLEDGE_SOURCES", ",".join(SOURCES))(m)
    assert phase_of(state(m)) == "mcp"


# The objects.

class UniqueKeys(yaml.BaseLoader):
    def construct_document(self, node):
        # BaseLoader preserves spelling rather than YAML types. Do not let an
        # explicit non-string tag disguise a Secret type as the text Opaque.
        if isinstance(node, yaml.MappingNode):
            for key, value in node.value:
                if key.value == "type" and value.tag != yaml.resolver.BaseResolver.DEFAULT_SCALAR_TAG:
                    raise ValueError("Secret type is not a string")
        return super().construct_document(node)

    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise ValueError("duplicate mapping key")
        return mapping


ENC = re.compile(r"ENC\[AES256_GCM,data:[A-Za-z0-9+/]+={0,2},iv:[A-Za-z0-9+/]+={0,2},"
                 r"tag:[A-Za-z0-9+/]+={0,2},type:str\]")
AGE = re.compile(r"-----BEGIN AGE ENCRYPTED FILE-----\n[A-Za-z0-9+/=\n]+\n"
                 r"-----END AGE ENCRYPTED FILE-----\n?")


def validate_encrypted_secret(text, label, name, namespace, required, allowed=None):
    def require(ok):
        if not ok:
            raise SecretManifestError(f"invalid or incomplete {label} Secret manifest")

    require(isinstance(text, str))
    try:
        obj = yaml.load(text, Loader=UniqueKeys)
    except (yaml.YAMLError, ValueError, RecursionError):
        raise SecretManifestError(f"invalid {label} Secret YAML") from None
    require(isinstance(obj, dict))
    require(set(obj) - {"type"} == {"apiVersion", "kind", "metadata", "data", "sops"})
    # Client dry-run can omit the field; Kubernetes then defaults it to Opaque.
    require(obj["apiVersion"] == "v1" and obj["kind"] == "Secret" and obj.get("type", "Opaque") == "Opaque")
    meta = obj["metadata"]
    require(isinstance(meta, dict) and set(meta) <= {"name", "namespace", "creationTimestamp"}
            and meta.get("name") == name and meta.get("namespace") == namespace
            and meta.get("creationTimestamp") in (None, "null"))
    data = obj["data"]
    require(isinstance(data, dict) and required <= data.keys()
            and (allowed is None or data.keys() <= allowed))
    require(all(isinstance(v, str) and ENC.fullmatch(v) for v in data.values()))
    sops = obj["sops"]
    require(isinstance(sops, dict) and sops.get("encrypted_regex") == "^(data|stringData)$"
            and isinstance(sops.get("mac"), str) and ENC.fullmatch(sops["mac"])
            and isinstance(sops.get("version"), str) and re.fullmatch(r"\d+\.\d+\.\d+", sops["version"])
            and isinstance(sops.get("lastmodified"), str)
            and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", sops["lastmodified"]))
    recipients = sops.get("age")
    require(isinstance(recipients, list) and recipients)
    require(all(isinstance(r, dict) and set(r) == {"recipient", "enc"}
                and isinstance(r["recipient"], str) and re.fullmatch(r"age1[a-z0-9]+", r["recipient"])
                and isinstance(r["enc"], str) and AGE.fullmatch(r["enc"]) for r in recipients))


def runtime_keys(s):
    raw, zdr = s["gates"]["api"]
    return {"PGPASSWORD", "QDRANT_API_KEY", TOKEN} | (
        {"OPENROUTER_API_KEY"} if zdr == "true" else set()) | {SOURCE_KEYS[n] for n in parse_sources(raw)}


def validate_credentials(s, runtime, backup_secret, mcp_secret):
    if s["postgres"] or runtime is not None:
        validate_encrypted_secret(runtime, "runtime", SECRET, "knowledge", runtime_keys(s),
                                  CORE_KEYS | {TOKEN} | set(SOURCE_KEYS.values()))
    if s["backup"] or backup_secret is not None:
        validate_encrypted_secret(backup_secret, "backup", "restic-repo", "knowledge", RESTIC_KEYS, RESTIC_KEYS)
    if s["mcp"]:
        validate_encrypted_secret(mcp_secret, "lab-mcp", "lab-mcp", "lab-mcp", {TOKEN})


def validate_fixture(m, *, retain_runtime=False, retain_backup=False):
    s = state(m)
    runtime = fake_encrypted_secret(SECRET, "knowledge", runtime_keys(s)) if s["postgres"] or retain_runtime else None
    mcp_secret = fake_encrypted_secret("lab-mcp", "lab-mcp", {TOKEN}) if s["mcp"] else None
    backup = fake_backup_secret() if s["backup"] or retain_backup else None
    return validate_candidate_settings(m, runtime=runtime, backup_secret=backup,
                                       mcp_secret=mcp_secret, network=fixture_network())


def fake_encrypted_secret(name, namespace, keys):
    encrypted = "ENC[AES256_GCM,data:c3ludGhldGlj,iv:aXY=,tag:dGFn,type:str]"
    return yaml.safe_dump({
        "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
        "metadata": {"name": name, "namespace": namespace},
        "data": dict.fromkeys(keys, encrypted),
        "sops": {"age": [{"recipient": "age1synthetic", "enc":
                          "-----BEGIN AGE ENCRYPTED FILE-----\nc3ludGhldGlj\n-----END AGE ENCRYPTED FILE-----\n"}],
                 "lastmodified": "2026-01-01T00:00:00Z", "version": "3.11.0",
                 "mac": encrypted, "encrypted_regex": "^(data|stringData)$"},
    })


@pytest.mark.parametrize("defect", ["missing", "wrong-name", "wrong-namespace", "partial",
                                    "plaintext", "no-mac", "wrong-regex", "duplicate-key",
                                    "extra-document", "malformed", "empty-value", "empty-envelope"])
def test_ci_refuses_invalid_runtime_secret(defect):
    m = after(4)
    required = CORE_KEYS | {TOKEN, SOURCE_KEYS["outline"]}
    text = fake_encrypted_secret(SECRET, "knowledge", required)
    if defect == "missing":
        text = None
    elif defect == "wrong-name":
        text = text.replace(SECRET, "other-secret")
    elif defect == "wrong-namespace":
        text = text.replace("namespace: knowledge", "namespace: other")
    elif defect == "partial":
        text = fake_encrypted_secret(SECRET, "knowledge", required - {SOURCE_KEYS["outline"]})
    elif defect == "plaintext":
        text = re.sub(r"(PGPASSWORD: ).*", r"\1synthetic-private-sentinel", text)
    elif defect == "no-mac":
        text = re.sub(r"  mac: .*\n", "", text)
    elif defect == "wrong-regex":
        text = text.replace("^(data|stringData)$", "^unused$")
    elif defect == "duplicate-key":
        line = next(line for line in text.splitlines() if "PGPASSWORD:" in line)
        text = text.replace(line, f"{line}\n{line}")
    elif defect == "extra-document":
        text = f"{text}---\n{text}"
    elif defect == "malformed":
        text = "data: [synthetic-private-sentinel"
    elif defect == "empty-value":
        text = text.replace("data:c3ludGhldGlj", "data:")
    elif defect == "empty-envelope":
        text = text.replace("-----BEGIN AGE ENCRYPTED FILE-----", "invalid age header")
    with pytest.raises(AssertionError, match="runtime Secret") as failure:
        validate_candidate_settings(m, runtime=text, backup_secret=fake_backup_secret())
    assert "synthetic-private-sentinel" not in str(failure.value)


@pytest.mark.parametrize("step,role", [(1, "runtime"), (7, "lab-mcp")])
@pytest.mark.parametrize("shape", ["omitted", "Opaque", "null", "tagged-null", "empty", "kubernetes.io/tls"])
def test_ci_accepts_only_opaque_or_omitted_secret_type(step, role, shape):
    m = after(step)
    keys = runtime_keys(state(m))
    runtime = fake_encrypted_secret(SECRET, "knowledge", keys)
    mcp = fake_encrypted_secret("lab-mcp", "lab-mcp", {TOKEN, "MCP_TOKEN"}) if step == 7 else None
    obj = yaml.safe_load(runtime if role == "runtime" else mcp)
    obj["metadata"]["creationTimestamp"] = None
    if shape == "omitted":
        del obj["type"]
    else:
        obj["type"] = {"null": None, "empty": "", "tagged-null": "Opaque"}.get(shape, shape)
    text = yaml.safe_dump(obj)
    if shape == "tagged-null":
        text = text.replace("\ntype: Opaque\n", "\ntype: !!null Opaque\n")
    if role == "runtime":
        runtime = text
    else:
        mcp = text
    kwargs = dict(runtime=runtime, backup_secret=fake_backup_secret() if step == 7 else None,
                  mcp_secret=mcp, network=fixture_network())
    if shape in {"omitted", "Opaque"}:
        assert validate_candidate_settings(m, **kwargs) == STEPS[step - 1][2]
    else:
        with pytest.raises(AssertionError, match=rf"{role} Secret"):
            validate_candidate_settings(m, **kwargs)


def test_runtime_secret_recipe_explicitly_uses_opaque():
    recipe = RUNBOOK.read_text().split("create_runtime() {", 1)[1].split("\n}", 1)[0]
    assert "--type=Opaque" in recipe


def fake_backup_secret():
    return fake_encrypted_secret("restic-repo", "knowledge", RESTIC_KEYS)


def test_ci_does_not_accept_target_without_backup_secret():
    m = after(2)
    runtime = fake_encrypted_secret(SECRET, "knowledge", CORE_KEYS - {"OPENROUTER_API_KEY"} | {TOKEN})
    with pytest.raises(AssertionError, match="backup Secret"):
        validate_candidate_settings(m, runtime=runtime)


@pytest.mark.parametrize("step", [0, 1, 2], ids=["stopped", "running", "enrolled"])
@pytest.mark.parametrize("shape", ["valid", "missing", "malformed", "partial"])
def test_backup_secret_standby_and_enrollment(step, shape):
    m = after(step)
    runtime = fake_encrypted_secret(SECRET, "knowledge", runtime_keys(state(m))) if step else None
    backup = {
        "valid": fake_backup_secret(), "missing": None, "malformed": "data: [invalid",
        "partial": fake_encrypted_secret("restic-repo", "knowledge", RESTIC_KEYS - {"RESTIC_PASSWORD"}),
    }[shape]
    if shape == "valid" or (shape == "missing" and step != 2):
        assert validate_candidate_settings(m, runtime=runtime, backup_secret=backup) == (
            STEPS[step - 1][2] if step else "off")
    else:
        with pytest.raises(AssertionError, match="invalid (?:or incomplete )?backup Secret"):
            validate_candidate_settings(m, runtime=runtime, backup_secret=backup)


def test_rebuild_keeps_backup_secret_from_drain_to_reenrollment():
    m = after(4)
    runtime = fake_encrypted_secret(SECRET, "knowledge", runtime_keys(state(m)))
    backup = fake_backup_secret()
    for move, phase in ((emergency_stop, "backed-up"), (drop_backup, "stores"), (stop_stores, "off"),
                        (step_stores, "stores"), (step_backup, "backed-up")):
        move(m)
        assert validate_candidate_settings(m, runtime=runtime, backup_secret=backup) == phase


def write_checkout_fixture(root, step):
    # No copying the real checkout wholesale, even when the release is off.
    paths = [KB / name for name in FILES] + [BACKUP_CRONJOB, LAB_MCP_DEPLOYMENT, RUNBOOK, SOURCES_PY, Path(__file__)]
    for path in paths:
        copy_to = root / path.relative_to(ROOT)
        copy_to.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, copy_to)

    def write(path, obj):
        dest = root / path.relative_to(ROOT)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(obj)

    m = after(step)
    for name, path in (("api", KB / "deployment.yaml"), ("sync", KB / "cronjob.yaml"),
                       ("backup", BACKUP_CRONJOB), ("mcp", LAB_MCP_DEPLOYMENT)):
        write(path, yaml.safe_dump(m[name]))
    for name in ("postgres", "qdrant"):
        path = KB / f"{name}.yaml"
        write(path, yaml.safe_dump_all([one(path, "Service", name), m[name]]))
    secrets = {KB / SECRET_FILE: fake_encrypted_secret(SECRET, "knowledge", runtime_keys(state(m))),
               BACKUP_SECRET: fake_backup_secret(),
               MCP_SECRET: fake_encrypted_secret("lab-mcp", "lab-mcp", {TOKEN})}
    for path, data in secrets.items():
        write(path, data)
    if step == 7:
        # The synthetic companion policy, not a dependency on the other PR.
        write(LAB / "lab-mcp/networkpolicy-knowledge.yaml", yaml.safe_dump({
            "apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
            **fixture_network()[-1],
        }))


def fixture_pytest(root, *names):
    # Select only leaf entry points; never run this subprocess test recursively.
    file = Path(__file__).relative_to(ROOT)
    run = subprocess.run([sys.executable, "-B", "-m", "pytest", "-p", "no:cacheprovider", "-q",
                          *(f"{file}::{name}" for name in names)],
                         cwd=root, capture_output=True, text=True, timeout=30)
    return run.returncode, run.stdout + run.stderr


@pytest.mark.parametrize("label,path,key,step", [
    ("runtime", KB / SECRET_FILE, "PGPASSWORD", 1),
    ("backup", BACKUP_SECRET, "RESTIC_PASSWORD", 1),  # Standby still validates.
    ("lab-mcp", MCP_SECRET, TOKEN, 7),
], ids=["runtime", "backup-standby", "mcp-active"])
@pytest.mark.parametrize("malformed", [True, False], ids=["malformed", "plaintext"])
def test_workflow_secret_diagnostics_exclude_yaml_input(tmp_path, label, path, key, step, malformed):
    write_checkout_fixture(tmp_path, step)
    commands = ("test_checkout_has_compatible_settings", "test_no_public_listener",
                "test_the_directory_holds_these_files_and_no_plaintext_secret")
    status, output = fixture_pytest(tmp_path, *commands)
    if status != 0 or "3 passed" not in output:
        pytest.fail("synthetic checkout control did not pass", pytrace=False)

    marker = "synthetic-output-canary"
    file = tmp_path / path.relative_to(ROOT)
    if malformed:
        file.write_text(f"data: [{marker}\n")
    else:
        obj = yaml.safe_load(file.read_text())
        data = obj.pop("data")
        data[key] = marker
        file.write_text(yaml.safe_dump({"data": {key: data.pop(key), **data}, **obj}, sort_keys=False))

    status, output = fixture_pytest(tmp_path, *commands)
    if marker in output:
        pytest.fail(f"workflow output exposed synthetic {label} Secret input", pytrace=False)
    diagnostic = f"invalid {label} Secret YAML" if malformed else f"invalid or incomplete {label} Secret manifest"
    if status != 1 or diagnostic not in output or "1 failed, 2 passed" not in output or "_ _ _ _ _" in output:
        pytest.fail(f"expected only a fixed {label} Secret diagnostic", pytrace=False)


@pytest.mark.parametrize("defect", ["ingress", "public-service", "host-port"])
def test_listener_gate_still_rejects_public_endpoints(tmp_path, defect):
    write_checkout_fixture(tmp_path, 1)
    base = tmp_path / KB.relative_to(ROOT)
    if defect == "ingress":
        (base / "ingress.yaml").write_text("kind: Ingress\n")
    else:
        path = base / ("service.yaml" if defect == "public-service" else "deployment.yaml")
        obj = yaml.safe_load(path.read_text())
        if defect == "public-service":
            obj["spec"]["type"] = "NodePort"
        else:
            containers(obj)[0]["ports"][0]["hostPort"] = 8080
        path.write_text(yaml.safe_dump(obj))
    status, output = fixture_pytest(tmp_path, "test_no_public_listener")
    assert status == 1 and "AssertionError" in output and "1 failed" in output


def test_the_directory_holds_these_files_and_no_plaintext_secret():
    present = {p.name for p in KB.iterdir()}
    assert present - {SECRET_FILE} == FILES
    for path in public_paths(KB.glob("*.yaml")):
        assert all(d["kind"] != "Secret" for d in load(path)), path


def test_the_namespace_enforces_baseline_so_the_root_restic_pod_is_admitted():
    labels = one(KB / "namespace.yaml", "Namespace", "knowledge")["metadata"]["labels"]
    assert labels == {"pod-security.kubernetes.io/enforce": "baseline",
                      "pod-security.kubernetes.io/enforce-version": "latest"}
    assert "knowledge" not in (plain(one(BACKUP_CRONJOB, "CronJob"), "RESTIC_NONROOT_NAMESPACES") or "").split()


def test_no_public_listener():
    for path in public_paths(KB.glob("*.yaml")):
        for d in load(path):
            assert d["kind"] not in {"Ingress", "IngressRoute", "Gateway", "HTTPRoute"}, path
            if d["kind"] == "Service":
                assert d["spec"].get("type", "ClusterIP") == "ClusterIP", d["metadata"]["name"]
            if d["kind"] in ("Deployment", "StatefulSet", "CronJob"):
                spec = template(d)["spec"]
                assert not spec.get("hostNetwork") and not spec.get("hostPID") and not spec.get("hostIPC")
                assert all("hostPort" not in p for c in spec["containers"] for p in c.get("ports", []))


def test_the_services():
    api = one(KB / "service.yaml", "Service", "knowledge")
    assert api["spec"]["selector"] == {"app.kubernetes.io/name": "knowledge"}
    assert [(p["port"], p["targetPort"]) for p in api["spec"]["ports"]] == [(80, 8080)]
    pg = one(KB / "postgres.yaml", "Service", "postgres")
    assert [(p["port"], p["targetPort"]) for p in pg["spec"]["ports"]] == [(5432, 5432)]
    qd = one(KB / "qdrant.yaml", "Service", "qdrant")
    assert [(p["port"], p["targetPort"]) for p in qd["spec"]["ports"]] == [(6333, 6333)], "no gRPC"
    m = checkout()
    labels = {k: template(m[k])["metadata"]["labels"]["app.kubernetes.io/name"] for k in WORKLOADS}
    assert (labels["api"], labels["sync"], labels["postgres"], labels["qdrant"]) == (
        "knowledge", "knowledge-sync", "postgres", "qdrant")
    assert pg["spec"]["selector"] == {"app.kubernetes.io/name": "postgres"}
    assert qd["spec"]["selector"] == {"app.kubernetes.io/name": "qdrant"}


WORKLOADS = ("api", "sync", "postgres", "qdrant")
IMAGES = {"api": API_IMAGE, "sync": API_IMAGE, "postgres": PG_IMAGE, "qdrant": QDRANT_IMAGE}


@pytest.mark.parametrize("name", WORKLOADS)
def test_every_pod_is_restricted_on_its_own(name):
    obj = checkout()[name]
    spec = template(obj)["spec"]
    assert spec["automountServiceAccountToken"] is False
    assert spec["enableServiceLinks"] is False
    sc = spec["securityContext"]
    assert sc["runAsNonRoot"] is True and sc["runAsUser"] > 0 and sc["seccompProfile"]["type"] == "RuntimeDefault"
    inits = spec.get("initContainers", [])
    assert [c["name"] for c in inits] == ([WAIT] if name == "sync" else []), "only the sync, and only one"
    for c in inits:
        assert not {"env", "envFrom", "volumeMounts", "ports", "readinessProbe", "livenessProbe",
                    "startupProbe"} & set(c), "the wait holds no credential, mount, port or probe"
    for c in [*spec["containers"], *inits]:
        csc = c["securityContext"]
        assert csc["allowPrivilegeEscalation"] is False and not csc.get("privileged")
        assert csc["capabilities"] == {"drop": ["ALL"]}
        assert csc["readOnlyRootFilesystem"] is True
        r = c["resources"]
        assert {"cpu", "memory"} <= set(r["requests"]) and "memory" in r["limits"]
        assert c["image"] == IMAGES[name]
        assert "envFrom" not in c, "every credential is named, one key at a time"


def test_the_api_runs_the_image_default_and_the_sync_runs_the_sync():
    m = checkout()
    (api,), (sync,) = containers(m["api"]), containers(m["sync"])
    assert "command" not in api and "args" not in api
    assert sync["command"] == ["python", "-m", "knowledge.sync"] and "args" not in sync
    assert [p["containerPort"] for p in api["ports"]] == [8080]
    assert m["api"]["spec"]["strategy"] == {"type": "Recreate"}


def validate_wait_shape(sync):
    (main,), init = containers(sync), wait_container(sync)
    assert set(init) == {"name", "image", "command", "args", "securityContext", "resources"}
    assert init["image"] == main["image"] and init["securityContext"] == main["securityContext"]
    assert init["command"] == ["python", "-B", "-c"]
    assert init["resources"] == {"requests": {"cpu": "50m", "memory": "32Mi"}, "limits": {"memory": "64Mi"}}
    script, *targets = init["args"]
    assert isinstance(script, str) and "\n" in script and targets and all(isinstance(t, str) for t in targets)
    assert targets[:2] == ["postgres.knowledge.svc.cluster.local:5432", "qdrant.knowledge.svc.cluster.local:6333"]
    validate_sync_targets(sync)  # The rule, not equality: a cleared source's target may stay.


def test_the_sync_waits_for_the_network_before_it_starts():
    validate_wait_shape(checkout()["sync"])


# The runbook's emergency stop, rollback and planned pause, one commit per undo, on the checkout itself.
UNDOS = [stop_mcp, stop_schedule, stop_api, gate("KNOWLEDGE_SOURCES", ""), gate("KNOWLEDGE_ZDR_VERIFIED", "false"),
         drop_backup, stop_stores]


@pytest.mark.parametrize("n", range(1, len(UNDOS) + 1))
def test_the_checkout_still_passes_its_wait_checks_after_each_stop_step_with_the_targets_left(n):
    m = checkout()
    for undo in UNDOS[:n]:
        undo(m)
    assert wait_targets(m["sync"]) == wait_targets(checkout()["sync"]), "the stop steps leave the targets"
    validate_wait_shape(m["sync"])
    validate_sync_shape(m["sync"], m["backup"])


# The wait script, run in-process from the manifest's own text with the network and the clock replaced.

WAIT_WORDS = {"bad_request", "failed", "internal", "ok"}


def wait_script():
    return wait_container(checkout()["sync"])["args"][0]


class Closeable:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class Runaway(BaseException):
    """Past the harness bounds. Not an Exception, so the script's own `except Exception` cannot swallow it."""


MAX_ATTEMPTS, MAX_CLOCK_READS = 1000, 5000  # Far above a 60 s run with 1 s sleeps (about 60 attempts per target).


def run_wait(monkeypatch, targets, connect=lambda address, timeout, n, advance: None):
    """Run the script. `connect` returns or raises per attempt and may move the fake clock; so does a fake sleep.

    A script that never sleeps, or keeps trying after its deadline, would loop on a clock that stands still:
    the bounds turn that into a failing test."""
    clock, attempts, sleeps, opened, reads = [1000.0], [], [], [], [0]

    def monotonic():
        reads[0] += 1
        if reads[0] > MAX_CLOCK_READS:
            raise Runaway("the script read the clock over and over without finishing")
        return clock[0]

    def create_connection(address, timeout=None, *args, **kwargs):
        if len(attempts) >= MAX_ATTEMPTS:
            raise Runaway("the script kept connecting without finishing")
        attempts.append((address, timeout, clock[0]))
        connect(address, timeout, len(attempts), advance)
        opened.append(Closeable())
        return opened[-1]

    def advance(seconds):
        clock[0] += seconds

    monkeypatch.setattr(socket, "create_connection", create_connection)
    monkeypatch.setattr(time, "monotonic", monotonic)
    monkeypatch.setattr(time, "sleep", lambda seconds: (sleeps.append(seconds), advance(seconds)))
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    monkeypatch.setattr(sys, "argv", ["-c", *targets])
    code = None
    try:
        exec(compile(wait_script(), "<wait-for-network>", "exec"), {"__name__": "__main__"})
    except SystemExit as stop:
        code = stop.code
    except Runaway as runaway:
        pytest.fail(f"{runaway} ({len(attempts)} attempts, {reads[0]} clock reads)")
    return {"code": code, "out": out.getvalue(), "err": err.getvalue(), "attempts": attempts,
            "sleeps": sleeps, "opened": opened, "start": 1000.0, "now": clock[0]}


def wait_line(run, *targets):
    """The one line: compact JSON, fixed words and non-negative integers, no host name."""
    assert run["out"] == "" and run["err"].endswith("\n") and run["err"].count("\n") == 1
    line = json.loads(run["err"])
    assert run["err"] == json.dumps(line, separators=(",", ":")) + "\n"
    assert line["event"] == "wait" and line["outcome"] in WAIT_WORDS
    assert all(type(v) is int and v >= 0 for k, v in line.items() if k not in ("event", "outcome"))
    assert not [t.split(":")[0] for t in targets if t.split(":")[0] in run["err"]]
    return line


T = ["postgres.knowledge.svc.cluster.local:5432", "qdrant.knowledge.svc.cluster.local:6333",
     "outline.notes.svc.cluster.local:80"]


def test_the_wait_returns_at_once_when_every_target_answers(monkeypatch):
    run = run_wait(monkeypatch, T)
    assert run["code"] == 0 and run["sleeps"] == []
    assert [a[0] for a in run["attempts"]] == [("postgres.knowledge.svc.cluster.local", 5432),
                                              ("qdrant.knowledge.svc.cluster.local", 6333),
                                              ("outline.notes.svc.cluster.local", 80)]
    assert all(c.closed for c in run["opened"]) and all(0 < a[1] <= 3 for a in run["attempts"])
    assert wait_line(run, *T) == {"event": "wait", "outcome": "ok", "targets": 3, "ms": 0}


@pytest.mark.parametrize("error", [ConnectionRefusedError(111, "x"), socket.gaierror(-2, "x"), TimeoutError("x"),
                                   OSError(113, "x")], ids=["refused", "name-lookup", "timeout", "no-route"])
def test_the_wait_retries_the_same_target_until_it_answers(monkeypatch, error):
    def connect(address, timeout, n, advance):
        if n <= 2:
            raise error

    run = run_wait(monkeypatch, T, connect)
    assert run["code"] == 0 and run["sleeps"] == [1, 1]
    assert [a[0][0] for a in run["attempts"]].count(T[0].split(":")[0]) == 3
    assert [a[0][0] for a in run["attempts"]][3:] == [t.split(":")[0] for t in T[1:]]
    assert wait_line(run, *T) == {"event": "wait", "outcome": "ok", "targets": 3, "ms": 2000}


@pytest.mark.parametrize("position", [1, 2, 3])
@pytest.mark.parametrize("hangs", [False, True], ids=["refused", "timed-out"])
def test_the_wait_gives_up_at_sixty_seconds_and_names_the_target(monkeypatch, position, hangs):
    def connect(address, timeout, n, advance):
        if address[0] == T[position - 1].split(":")[0]:
            if hangs:
                advance(timeout)
            raise TimeoutError("x") if hangs else ConnectionRefusedError(111, "x")
        advance(2.5)  # A slow success, so the last timeout is cut short.

    run = run_wait(monkeypatch, T, connect)
    assert run["code"] == 1 and run["now"] - run["start"] == 60
    assert wait_line(run, *T) == {"event": "wait", "outcome": "failed", "target": position, "ms": 60000}
    for address, timeout, at in run["attempts"]:
        left = run["start"] + 60 - at
        assert 0 < timeout <= 3 and timeout <= left and left > 0, "no attempt after the deadline, no long timeout"
    assert all(0 < s <= 1 for s in run["sleeps"])
    assert not [c for c in run["opened"] if not c.closed]
    assert run["attempts"][-1][0][0] == T[position - 1].split(":")[0]


def test_the_wait_never_sleeps_or_attempts_past_the_deadline(monkeypatch):
    def connect(address, timeout, n, advance):
        advance(min(0.3, timeout))  # A refusal that takes a moment, never longer than its timeout.
        raise ConnectionRefusedError(111, "x")

    run = run_wait(monkeypatch, T[:1], connect)
    assert run["code"] == 1 and 59 < run["now"] - run["start"] <= 60 + 1e-6
    assert max(run["sleeps"]) <= 1 and all(at < run["start"] + 60 for _, _, at in run["attempts"])
    assert wait_line(run, *T)["target"] == 1


@pytest.mark.parametrize("targets", [
    [], [""], ["outline"], ["outline:"], [":80"], ["outline:0"], ["outline:65536"], ["outline:-1"], ["outline:+80"],
    ["outline:8o"], ["outline:80:80"], ["outline:\u0663\u0663"], ["Outline:80"], ["-outline:80"], ["outline-:80"],
    [".outline:80"], ["out line:80"], ["outline:80 "], ["outline:80\n"], ["http://outline:80"], ["outline_x:80"],
    ["outline:99999999999999999999"], [T[0], "bad"], ["bad", T[0]], [T[0], ""],
], ids=repr)
def test_the_wait_refuses_a_missing_or_malformed_target_before_any_connection(monkeypatch, targets):
    run = run_wait(monkeypatch, targets)
    assert run["code"] == 2 and run["attempts"] == [] and run["sleeps"] == []
    assert wait_line(run) == {"event": "wait", "outcome": "bad_request"}


@pytest.mark.parametrize("target", ["a:1", "a.b-c.d:65535", "0a:80", "outline.notes.svc.cluster.local:80"])
def test_the_wait_accepts_well_formed_targets(monkeypatch, target):
    run = run_wait(monkeypatch, [target])
    assert run["code"] == 0 and [a[0] for a in run["attempts"]] == [(target.split(":")[0], int(target.split(":")[1]))]


@pytest.mark.parametrize("error", [RuntimeError("secret-host-text"), ValueError("secret-host-text"),
                                   UnicodeError("secret-host-text"), KeyError("secret-host-text")])
def test_the_wait_reports_an_unexpected_error_without_its_text(monkeypatch, error):
    def connect(address, timeout, n, advance):
        raise error

    run = run_wait(monkeypatch, T, connect)
    assert run["code"] == 1 and "secret-host-text" not in run["err"] and "Traceback" not in run["err"]
    assert wait_line(run, *T) == {"event": "wait", "outcome": "internal"}


def test_the_wait_over_a_real_loopback_socket_sends_nothing():
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(20)
    received = []

    def serve():
        conn, _ = listener.accept()
        with conn:
            conn.settimeout(10)
            received.append(conn.recv(1024))

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        run = subprocess.run([sys.executable, "-B", "-c", wait_script(), f"127.0.0.1:{listener.getsockname()[1]}"],
                             capture_output=True, text=True, timeout=30)
        thread.join(15)
    finally:
        listener.close()
    assert run.returncode == 0 and run.stdout == ""
    assert json.loads(run.stderr)["outcome"] == "ok" and run.stderr.count("\n") == 1
    assert received == [b""], "the listener saw a connection that closed without a byte"


def validate_sync_shape(sync, backup):
    validate_sync_targets(sync)
    spec = sync["spec"]
    assert spec["concurrencyPolicy"] == "Forbid"
    assert spec["timeZone"] == "Europe/Copenhagen"
    job = spec["jobTemplate"]["spec"]
    assert job["backoffLimit"] == 0 and 0 < job["activeDeadlineSeconds"] <= 4 * 3600
    assert template(sync)["spec"]["restartPolicy"] == "Never"
    assert not any(k in c for c in containers(sync) for k in ("readinessProbe", "livenessProbe", "startupProbe"))
    backup = backup["spec"]
    assert (backup["schedule"], backup["timeZone"]) == ("0 2 * * *", spec["timeZone"])
    minute, hours = spec["schedule"].split()[:2]
    for start in (h * 60 + int(minute) for h in expand(hours, 24)):
        end = start + job["activeDeadlineSeconds"] // 60
        assert 5 * 60 <= start and end <= 26 * 60, "every run starts after the backup and prune hours, ends before 02:00"
    assert spec["schedule"].split()[2:] == ["*", "*", "*"]


def expand(field, size):
    found = set()
    for part in field.split(","):
        span, _, step = part.partition("/")
        lo, hi = (0, size - 1) if span == "*" else map(int, (span.split("-") * 2)[:2])
        found |= set(range(lo, hi + 1, int(step or 1)))
    return sorted(found)


def probes(obj):
    return [c[k] for c in containers(obj) for k in ("readinessProbe", "livenessProbe") if k in c]


def test_probes_touch_only_unauthenticated_health_endpoints():
    m = checkout()
    api, qd, pg = probes(m["api"]), probes(m["qdrant"]), probes(m["postgres"])
    assert len(api) == 2 and all(p["httpGet"] == {"path": "/healthz", "port": 8080} for p in api)
    assert sorted(p["httpGet"]["path"] for p in qd) == ["/livez", "/readyz"]
    assert all(p["httpGet"]["port"] == 6333 for p in qd)
    assert len(pg) == 2 and all(p["exec"]["command"] ==
                                ["pg_isready", "-h", "127.0.0.1", "-p", "5432", "-U", "knowledge", "-d", "knowledge"]
                                for p in pg)


@pytest.mark.parametrize("name,token", [("api", True), ("sync", False)])
def test_the_runtime_env_is_the_contracts(name, token):
    obj = checkout()[name]
    e = env(obj)
    secrets = CORE_KEYS | ({TOKEN} if token else set())
    assert set(e) == set(PLAIN_ENV) | set(GATES) | secrets | set(SOURCE_KEYS.values())
    for var, value in PLAIN_ENV.items():
        assert e[var] == {"name": var, "value": value}
    for var in GATES:
        assert set(e[var]) == {"name", "value"}
    for var in secrets | set(SOURCE_KEYS.values()):
        ref = e[var]["valueFrom"]["secretKeyRef"]
        assert (ref["name"], ref["key"]) == (SECRET, var) and "value" not in e[var]
        assert ref.get("optional", False) is (var in SOURCE_KEYS.values()), var
    assert "KNOWLEDGE_URL" not in e


def mounts(obj):
    (c,) = containers(obj)
    volumes = {v["name"]: v for v in template(obj)["spec"].get("volumes", [])}
    claims = {t["metadata"]["name"] for t in obj["spec"].get("volumeClaimTemplates", [])}
    return {m["mountPath"]: ("claim" if m["name"] in claims else next(iter(set(volumes[m["name"]]) - {"name"})))
            for m in c["volumeMounts"]}


@pytest.mark.parametrize("name", ("api", "sync"))
def test_the_api_and_sync_write_only_to_tmp(name):
    assert mounts(checkout()[name]) == {"/tmp": "emptyDir"}


def test_postgres_runtime():
    pg = checkout()["postgres"]
    e, (c,) = env(pg), containers(pg)
    assert e["POSTGRES_USER"]["value"] == e["POSTGRES_DB"]["value"] == "knowledge"
    assert e["POSTGRES_PASSWORD"]["valueFrom"]["secretKeyRef"] == {"name": SECRET, "key": "PGPASSWORD"}
    # Upstream's 18+ layout: PGDATA stays /var/lib/postgresql/18/docker under the claim.
    assert set(e) == {"POSTGRES_USER", "POSTGRES_DB", "POSTGRES_PASSWORD", "POSTGRES_INITDB_ARGS"}
    assert e["POSTGRES_INITDB_ARGS"] == {"name": "POSTGRES_INITDB_ARGS", "value": "--auth-host=scram-sha-256"}
    # Content-free logs: no statement text, DETAIL or CONTEXT on an error.
    assert c["args"] == ["-c", "log_error_verbosity=terse", "-c", "log_min_error_statement=panic"]
    assert template(pg)["spec"]["securityContext"]["runAsUser"] == 70
    assert mounts(pg) == {"/var/lib/postgresql": "claim", "/run/postgresql": "emptyDir", "/tmp": "emptyDir"}


def test_qdrant_runtime():
    qd = checkout()["qdrant"]
    e, (c,) = env(qd), containers(qd)
    assert {k: v.get("value") for k, v in e.items() if k != "QDRANT__SERVICE__API_KEY"} == QDRANT_ENV
    assert e["QDRANT__SERVICE__API_KEY"]["valueFrom"]["secretKeyRef"] == {"name": SECRET, "key": "QDRANT_API_KEY"}
    assert [p["containerPort"] for p in c["ports"]] == [6333]
    assert mounts(qd) == {"/qdrant/storage": "claim", "/qdrant/snapshots": "emptyDir", "/qdrant/init": "emptyDir"}
    assert QDRANT_ENV["QDRANT_INIT_FILE_PATH"].startswith("/qdrant/init/")


STORE_CLAIMS = [("postgres", "data", "5Gi"), ("qdrant", "storage", "10Gi")]


def validate_store_claim(obj, claim, size):
    sts = obj["spec"]
    (t,) = sts["volumeClaimTemplates"]
    assert t["metadata"]["name"] == claim
    assert t["spec"]["storageClassName"] == "ceph-block" and t["spec"]["accessModes"] == ["ReadWriteOnce"]
    assert t["spec"]["resources"]["requests"]["storage"] == size
    assert sts["persistentVolumeClaimRetentionPolicy"] == {"whenDeleted": "Retain", "whenScaled": "Retain"}


def test_the_quota_holds_every_workload_plus_a_manual_sync_and_the_backup():
    hard = {k: quantity(v) for k, v in one(KB / "resourcequota.yaml", "ResourceQuota", "knowledge")["spec"]["hard"].items()}
    m = checkout()
    pods = [m["api"], m["sync"], m["sync"], m["postgres"], m["qdrant"]]

    def total(pod, section, key):
        # Kubernetes counts a pod as the larger of its containers together and its largest init container.
        spec = template(pod)["spec"]
        use = lambda c: quantity(c["resources"][section][key])
        return max(sum(map(use, spec["containers"])), max(map(use, spec.get("initContainers", [])), default=0))

    req = lambda key: sum(total(p, "requests", key) for p in pods)
    lim = sum(total(p, "limits", "memory") for p in pods)
    driver = BACKUP_DRIVER.read_text()
    assert all(f"{k}: {v}" in driver for k, v in (("cpu", RESTIC["cpu"]), ("memory", RESTIC["memory"]),
                                                   ("memory", RESTIC["limit"])))
    assert hard["pods"] >= len(pods) + 1
    assert hard["requests.cpu"] >= req("cpu") + quantity(RESTIC["cpu"])
    assert hard["requests.memory"] >= req("memory") + quantity(RESTIC["memory"])
    assert hard["limits.memory"] >= lim + quantity(RESTIC["limit"])
    claims = [t["spec"]["resources"]["requests"]["storage"] for k in ("postgres", "qdrant")
              for t in m[k]["spec"]["volumeClaimTemplates"]]
    pg_claim = m["postgres"]["spec"]["volumeClaimTemplates"][0]["spec"]["resources"]["requests"]["storage"]
    assert hard["persistentvolumeclaims"] == len(claims) + 1, "the two stores and the backup's clone"
    assert hard["requests.storage"] == sum(map(quantity, claims)) + quantity(pg_claim)
    assert hard["services"] == 3 and hard["services.nodeports"] == 0 and hard["services.loadbalancers"] == 0
    assert hard["count/ingresses.networking.k8s.io"] == 0


# Backup preparation: the binding lands now, the target only at its step.

def test_the_backup_driver_role_narrows_direct_secret_get():
    cluster_role = one(BACKUP_RBAC, "ClusterRole", "backup-driver")["rules"]
    role = one(KB_BACKUP_RBAC, "Role", "backup-driver")
    assert role["metadata"]["namespace"] == "knowledge"
    narrowed = [dict(r, resourceNames=["restic-repo"]) if r["resources"] == ["secrets"] else r for r in cluster_role]
    assert role["rules"] == narrowed, "the cluster role changed: change this Role the same way"
    assert plain(one(BACKUP_CRONJOB, "CronJob"), "RESTIC_SECRET") == "restic-repo"
    binding = one(KB_BACKUP_RBAC, "RoleBinding", "backup-driver")
    assert binding["metadata"]["namespace"] == "knowledge"
    assert binding["roleRef"] == {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "backup-driver"}
    assert binding["subjects"] == [{"kind": "ServiceAccount", "name": "backup-driver", "namespace": "backup"}]
    assert not [d for d in load(BACKUP_RBAC) if d["metadata"].get("namespace") == "knowledge"]


def validate_backup_target(pg, backup):
    claim = pg["spec"]["volumeClaimTemplates"][0]["metadata"]["name"]
    assert BACKUP_TARGET == f"knowledge/{claim}-{pg['metadata']['name']}-0"
    assert "knowledge" not in (plain(backup, "RESTIC_NONROOT_NAMESPACES") or "").split(), \
        "Postgres's files are uid 70, mode 0700: only a root restic reads them"
    assert BACKUP_TARGET in RUNBOOK.read_text()


def test_pod_logs_reach_the_raw_log_table():
    dropped = re.findall(r'selector\s*=\s*"\{namespace=\\"([^\\"]+)\\"\}"', ALLOY.read_text())
    assert dropped and "knowledge" not in dropped


def test_the_alert_watches_only_an_enabled_schedule():
    rule = one(KB / "alerts.yaml", "PrometheusRule", "knowledge")
    assert rule["metadata"]["namespace"] == "knowledge"
    (group,) = rule["spec"]["groups"]
    (alert,) = group["rules"]
    assert alert["alert"] == "KnowledgeSyncStale" and alert["labels"] == {"severity": "warning"}
    expr = " ".join(alert["expr"].split())
    sel = '{namespace="knowledge", cronjob="knowledge-sync"}'
    assert f"kube_cronjob_spec_suspend{sel}) == 0" in expr
    assert f"kube_cronjob_status_last_successful_time{sel}" in expr
    # A missing success series leaves the enabled schedule in the result of
    # `unless`; a recent success removes it until the 24h comparison expires.
    assert "unless on (namespace, cronjob) time() -" in expr and expr.endswith("< 86400")
    assert alert["for"] == "6h"
    assert "never" in alert["annotations"]["description"] and "30 hours" in alert["annotations"]["description"]
    assert set(alert["annotations"]) == {"summary", "description"}


# The network, evaluated as Kubernetes evaluates NetworkPolicy (L3/L4 only).

POD_IP = "10.42.0.10"


@functools.cache
def policies():
    found = []
    for path in sorted(public_paths(LAB.glob("*/*.yaml"))):
        found += [d for d in yaml.safe_load_all(path.read_text()) if d and d.get("kind") == "NetworkPolicy"]
    return tuple(found)


def selects(selector, labels):
    if selector is None:
        return True
    if any(labels.get(k) != v for k, v in (selector.get("matchLabels") or {}).items()):
        return False
    for e in selector.get("matchExpressions") or []:
        has, value = e["key"] in labels, labels.get(e["key"])
        ok = {"In": has and value in e.get("values", []), "NotIn": not has or value not in e.get("values", []),
              "Exists": has, "DoesNotExist": not has}[e["operator"]]
        if not ok:
            return False
    return True


def peer_matches(peer, policy_ns, other):
    if "ipBlock" in peer:
        ip, block = ipaddress.ip_address(other["ip"]), peer["ipBlock"]
        return ip in ipaddress.ip_network(block["cidr"]) and not any(
            ip in ipaddress.ip_network(x) for x in block.get("except", []))
    if "ns" not in other:
        return False
    if "namespaceSelector" in peer:
        if not selects(peer["namespaceSelector"], {"kubernetes.io/metadata.name": other["ns"]}):
            return False
    elif other["ns"] != policy_ns:
        return False
    return selects(peer.get("podSelector"), other["labels"])


def port_matches(ports, port, protocol, dst):
    for p in ports or [{}]:
        want = p.get("port")
        if isinstance(want, str):
            want = next((c["containerPort"] for c in dst.get("ports", []) if c.get("name") == want), None)
        if p.get("protocol", "TCP") == protocol and want in (None, port):
            return True
    return False


def types(policy):
    return policy["spec"].get("policyTypes") or ["Ingress"] + (["Egress"] if "egress" in policy["spec"] else [])


def fixture_network():
    # Companion rule shape, intentionally independent of its release in the
    # actual checkout. Real activation checks the actual policies instead.
    return policies() + ({
        "metadata": {"namespace": "lab-mcp"},
        "spec": {"podSelector": {}, "policyTypes": ["Egress"], "egress": [{
            "to": [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "knowledge"}},
                    "podSelector": {"matchLabels": {"app.kubernetes.io/name": "knowledge"}}}],
            "ports": [{"port": 8080, "protocol": "TCP"}],
        }]},
    },)


def validate_mcp_access(m, network):
    (server,) = containers(m["mcp"])
    assert {"secretRef": {"name": "lab-mcp"}} in server.get("envFrom", []) and TOKEN not in env(m["mcp"]), \
        "lab-mcp must get the bearer from its Secret"
    src = pod("lab-mcp", m["mcp"])
    assert allowed(src, pod("knowledge", m["api"]), 8080, network=network), "lab-mcp needs its API egress rule"
    for store, port in (("postgres", 5432), ("qdrant", 6333), ("qdrant", 6334)):
        assert not allowed(src, pod("knowledge", m[store]), port, network=network)


def admits(pod, other, port, protocol, kind, dst, network=None):
    rules, peers = ("ingress", "from") if kind == "Ingress" else ("egress", "to")
    applying = [p for p in (policies() if network is None else network) if p["metadata"]["namespace"] == pod["ns"]
                and selects(p["spec"]["podSelector"], pod["labels"]) and kind in types(p)]
    return not applying or any(
        (not r.get(peers) or any(peer_matches(x, pod["ns"], other) for x in r[peers]))
        and port_matches(r.get("ports"), port, protocol, dst)
        for p in applying for r in p["spec"].get(rules) or [])


def allowed(src, dst, port, protocol="TCP", *, network=None):
    return ("ns" not in src or admits(src, dst, port, protocol, "Egress", dst, network)) and (
        "ns" not in dst or admits(dst, src, port, protocol, "Ingress", dst, network))


def pod(ns, obj):
    return {"ns": ns, "labels": template(obj)["metadata"]["labels"], "ip": POD_IP,
            "ports": [p for c in containers(obj) for p in c.get("ports", [])]}


def workload(path, name):
    (obj,) = [d for d in load(path) if d["kind"] in ("Deployment", "StatefulSet")
              and template(d)["metadata"]["labels"].get("app.kubernetes.io/name") == name]
    return obj


@functools.cache
def pods():
    m = checkout()
    found = {k: pod("knowledge", m[k]) for k in WORKLOADS}
    found["lab-mcp"] = pod("lab-mcp", m["mcp"])
    for ns, name, path in (("notes", "outline", "deployment.yaml"), ("notes", "outline-postgres", "postgres.yaml"),
                           ("paperless", "paperless", "deployment.yaml"), ("karakeep", "karakeep", "deployment.yaml"),
                           ("vikunja", "vikunja", "deployment.yaml")):
        found[name] = pod(ns, workload(LAB / ns / path, name))
    found.update({
        "restic": {"ns": "knowledge", "ip": POD_IP,
                   "labels": {"app.kubernetes.io/name": "restic-backup", "app.kubernetes.io/part-of": "backup"}},
        "dns": {"ns": "kube-system", "labels": {"k8s-app": "kube-dns"}, "ip": POD_IP},
        "ingress-nginx": {"ns": "ingress-nginx", "labels": {"app.kubernetes.io/name": "ingress-nginx"}, "ip": POD_IP},
        "agent": {"ns": "agents", "labels": {"app.kubernetes.io/name": "slot-1"}, "ip": POD_IP},
        "lab-mcp-neighbour": {"ns": "lab-mcp", "labels": {"app.kubernetes.io/name": "other"}, "ip": POD_IP},
        # Documentation and private addresses only (RFC 5737, RFC 1918, RFC 6598, RFC 3927).
        "internet": {"ip": "203.0.113.10"}, "lan": {"ip": "192.168.0.50"}, "private": {"ip": "10.0.0.5"},
        "carrier": {"ip": "100.64.0.1"}, "link-local": {"ip": "169.254.169.254"},
    })
    return found


SOURCE_PORTS = {"outline": 3000, "paperless": 8000, "karakeep": 3000, "vikunja": 3456}
OPEN = [(c, "postgres", 5432, "TCP") for c in ("api", "sync")] + [
    (c, "qdrant", 6333, "TCP") for c in ("api", "sync")] + [
    (c, "dns", 53, proto) for c in ("api", "sync", "restic") for proto in ("UDP", "TCP")] + [
    (c, "internet", 443, "TCP") for c in ("api", "sync", "restic")] + [
    (c, s, port, "TCP") for c in ("api", "sync") for s, port in SOURCE_PORTS.items()] + [
    ("lab-mcp", "outline", 3000, "TCP"), ("ingress-nginx", "outline", 3000, "TCP"),
    ("ingress-nginx", "paperless", 8000, "TCP"), ("lab-mcp", "vikunja", 3456, "TCP"),
]
CLOSED = [(c, "qdrant", 6334, "TCP") for c in ("api", "sync")] + [
    (c, "internet", 80, "TCP") for c in ("api", "sync", "restic")] + [
    (c, dst, 443, "TCP") for c in ("api", "sync", "restic") for dst in ("lan", "private", "carrier", "link-local")] + [
    (c, "outline-postgres", 5432, "TCP") for c in ("api", "sync")] + [
    (c, "outline", 5432, "TCP") for c in ("api", "sync")] + [
    (c, s, port, "TCP") for c in ("restic", "postgres", "qdrant") for s, port in SOURCE_PORTS.items()] + [
    (store, dst, port, proto) for store in ("postgres", "qdrant")
    for dst, port, proto in (("internet", 443, "TCP"), ("dns", 53, "UDP"), ("dns", 53, "TCP"),
                             ("postgres", 5432, "TCP"), ("qdrant", 6333, "TCP"), ("api", 8080, "TCP"))
    if dst != store] + [
    ("sync", "api", 8080, "TCP"), ("restic", "postgres", 5432, "TCP"), ("restic", "qdrant", 6333, "TCP"),
    ("agent", "outline", 3000, "TCP"), ("agent", "api", 8080, "TCP"), ("ingress-nginx", "api", 8080, "TCP"),
    ("lab-mcp", "postgres", 5432, "TCP"), ("lab-mcp", "qdrant", 6333, "TCP"),
    ("lab-mcp-neighbour", "api", 8080, "TCP"),
]


@pytest.mark.parametrize("src,dst,port,proto", OPEN, ids=[f"{s}->{d}:{p}/{x}" for s, d, p, x in OPEN])
def test_open_paths(src, dst, port, proto):
    assert allowed(pods()[src], pods()[dst], port, proto)


@pytest.mark.parametrize("src,dst,port,proto", CLOSED, ids=[f"{s}->{d}:{p}/{x}" for s, d, p, x in CLOSED])
def test_closed_paths(src, dst, port, proto):
    assert not allowed(pods()[src], pods()[dst], port, proto)


CALLER_SIDE = [c for c in CLOSED if c[0] in ("api", "sync")]


@pytest.mark.parametrize("src,dst,port,proto", CALLER_SIDE, ids=[f"{s}->{d}:{p}/{x}" for s, d, p, x in CALLER_SIDE])
def test_the_api_and_sync_refuse_closed_paths_on_their_own_side_too(src, dst, port, proto):
    assert not admits(pods()[src], pods()[dst], port, proto, "Egress", pods()[dst])


def test_the_api_admits_lab_mcp_and_nothing_else():
    p = pods()
    api = p["api"]
    assert admits(api, p["lab-mcp"], 8080, "TCP", "Ingress", api)
    others = [k for k in p if k not in ("lab-mcp", "api") and "ns" in p[k]]
    assert not [k for k in others if admits(api, p[k], 8080, "TCP", "Ingress", api)]
    for store, port in (("postgres", 5432), ("qdrant", 6333)):
        callers = {k for k in p if "ns" in p[k] and admits(p[store], p[k], port, "TCP", "Ingress", p[store])}
        assert callers == {"api", "sync"}, store


def test_the_namespace_denies_by_default():
    defaults = [p for p in policies() if p["metadata"]["namespace"] == "knowledge" and p["spec"]["podSelector"] == {}]
    assert len(defaults) == 1 and set(types(defaults[0])) == {"Ingress", "Egress"}
    assert not defaults[0]["spec"].get("ingress") and not defaults[0]["spec"].get("egress")
    assert not (KB / "networkpolicy-no-nas.yaml").exists(), "an allow-all-but-the-NAS file would widen this"


@pytest.mark.parametrize("ns,name", [("notes", "outline"), ("karakeep", "karakeep"), ("vikunja", "vikunja")])
def test_each_source_door_only_widens_an_existing_ingress_list(ns, name):
    door = one(LAB / ns / "networkpolicy-knowledge.yaml", "NetworkPolicy", "knowledge")
    assert door["metadata"]["namespace"] == ns and types(door) == ["Ingress"]
    target = pods()[name]
    assert selects(door["spec"]["podSelector"], target["labels"])
    existing = [p for p in policies() if p["metadata"]["namespace"] == ns and p is not door
                and p["metadata"]["name"] != "knowledge" and "Ingress" in types(p)
                and selects(p["spec"]["podSelector"], target["labels"])]
    assert existing, f"a door on an open {name} would close it to everyone else"


def test_paperless_takes_no_door_because_it_has_no_ingress_list():
    target = pods()["paperless"]
    assert not [p for p in policies() if p["metadata"]["namespace"] == "paperless"
                and "Ingress" in types(p) and selects(p["spec"]["podSelector"], target["labels"])]
    assert not (LAB / "paperless/networkpolicy-knowledge.yaml").exists()


# Every upstream runtime behaviour the manifests lean on is cited at the pinned version.

def test_pinned_upstream_behaviour_is_cited_at_the_pinned_versions():
    text = (KB / "README.md").read_text()
    section = text.split("## Pinned upstream behaviour", 1)[1].split("\n## ", 1)[0]
    qtag = re.search(r":(v[\d.]+)@", QDRANT_IMAGE)[1]
    pg_major, alpine = re.search(r":(\d+)\.\d+-(alpine[\d.]+)@", PG_IMAGE).groups()
    links = re.findall(r"\]\((https://[^)\s]+)\)", section)
    assert len(links) >= 6
    for link in links:
        if link.startswith("https://github.com/qdrant/qdrant/blob/"):
            assert f"/blob/{qtag}/" in link, link
        elif link.startswith("https://github.com/docker-library/postgres/blob/"):
            assert f"/blob/{PG_COMMIT}/{pg_major}/{alpine}/" in link, link
        else:
            assert link.startswith(f"https://www.postgresql.org/docs/{pg_major}/"), link
    used = [*QDRANT_ENV, "QDRANT__SERVICE__API_KEY", "/livez", "/readyz", "log_error_verbosity",
            "log_min_error_statement", "PGDATA", "/run/postgresql"]
    assert not [u for u in used if f"`{u}`" not in section]


# The docs.

RUNBOOK_STEPS = [name for name, _, _ in STEPS]


def test_runbook_preserves_operator_gates():
    text = RUNBOOK.read_text()
    assert "python -m knowledge.provider --smoke" in text and "two 403s" in text and "chat/completions" not in text
    assert "allow_safety_retention_openai" in text and "SOURCES.md" in text and "projects/read_one" in text
    assert "restic stats" in text and "total_file_count" in text and "total_size" in text
    assert "6 hours" in text and "30 hours" in text
    assert "--cascade=foreground" in text and "VolumeSnapshot" in text
    assert "/dashboard/" in text and "/collections" in text and "404" in text and "401" in text


def test_secret_preparation_never_redirects_into_the_checkout():
    text = RUNBOOK.read_text()
    assert "umask 077" in text and "mktemp -d" in text and "trap" in text
    assert "set -euo pipefail" in text and "sops filestatus" in text and "--value-stdin" in text
    assert "--from-literal" not in text
    assert not re.search(r">[^\n]*clusters/lab/[^\n]*\.sops\.yaml", text)


def test_the_backup_role_documents_workload_creation_as_secret_access():
    for path in (KB_BACKUP_RBAC, KB / "README.md", RUNBOOK):
        text = path.read_text()
        assert "direct GET" in text and re.search(r"trusted with\s+(?:every |all )?(?:namespace )?Secrets", text)


def test_the_runbook_walks_the_steps_in_order():
    text = RUNBOOK.read_text()
    assert re.findall(r"^## Step \d+: (.+)$", text, re.M) == RUNBOOK_STEPS
    assert [int(n) for n in re.findall(r"^## Step (\d+):", text, re.M)] == list(range(1, len(STEPS) + 1))
    for needle in ("## Before you start", "## Rollback", "## Restore", "## Monitoring", "## More sources",
                   "KNOWLEDGE_ZDR_VERIFIED", "Safety Retention", "kubectl -n knowledge create job --from=cronjob/knowledge-sync",
                   "restic-repo", "gateway", "sops"):
        assert needle in text, needle
    step = lambda title: text.split(f"## Step {RUNBOOK_STEPS.index(title) + 1}: {title}", 1)[1].split("\n## ", 1)[0]
    for title in ("Index the first source", "Add the next source"):
        assert WAIT in step(title), f"{title}: name the wait target added with the source"
    assert "kubectl -n knowledge logs job/knowledge-sync-first -c wait-for-network" in step("Index the first source")
    assert WAIT in text.split("\n## More sources", 1)[1], "a retired source's target goes with it"


def test_the_readme_carries_the_service_checklist():
    text = (KB / "README.md").read_text()
    start = text.split("## The start of a sync", 1)[1].split("\n## ", 1)[0]
    assert WAIT in start and "KubeJobFailed" in start and "60 seconds" in start
    section = text.split("## Service checklist", 1)[1].split("\n## ", 1)[0]
    for needle in ("backup", "Pocket ID", "ClickHouse", "lab-mcp"):
        assert needle in section, needle
    assert "docs/runbooks/knowledge.md" in text and "0012" in text


def test_the_decision_is_recorded_and_indexed():
    assert ADR.read_text().splitlines()[0].startswith("# 0012")
    assert "Status: accepted" in ADR.read_text()
    index = (ROOT / "docs/decisions/README.md").read_text()
    assert re.search(rf"^- \[0012 — [^\]]+\]\({re.escape(ADR.name)}\)$", index, re.M)
    readme = (ROOT / "README.md").read_text()
    assert "clusters/lab/knowledge/README.md" in readme and "knowledge base" in readme


PRIVATE = ("." + "workspace", "/" + "Users/", "homelab" + "-private", "homelab" + "-trees")


def test_public_files_name_no_private_paths():
    paths = [p for base in PUBLIC_FILES for p in ([base] if base.is_file() else base.rglob("*")) if p.is_file()]
    for path in public_paths(paths):
        if path.suffix in (".md", ".yaml", ".py", ".txt"):
            text = path.read_text()
            assert not [n for n in PRIVATE if n in text], path
