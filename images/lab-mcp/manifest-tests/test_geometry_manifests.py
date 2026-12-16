"""The geometry worker's manifests and their docs, read as data.

Nothing here can reach a cluster or build an image: it parses the files and
checks the promises clusters/lab/geometry/README.md and the runbook make
about them - a worker that ships switched off and is turned on and off only
through the runbook's phases, one replica at most that is
replaced rather than doubled, no privileges and no network out, a ClusterIP
on port 80 to the pod's 8080, a network door that both sides agree on, low
requests under a 4 CPU / 6 GiB ceiling, and an order for turning it on and
off that the manifests can actually follow.

It needs pytest, PyYAML and lab-mcp's own requirements (to start lab_mcp
with each phase's switches), on the checkout rather than in the image (the
lab-mcp workflow runs it so, with requirements.txt next to it; the image
holds only lab_mcp/), from the repository root:

    PYTHONDONTWRITEBYTECODE=1 uv run --no-project --python 3.13 \\
      --with-requirements images/lab-mcp/manifest-tests/requirements.txt \\
      pytest -q -p no:cacheprovider images/lab-mcp/manifest-tests
"""

from __future__ import annotations

import copy
import itertools
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
GEOMETRY = ROOT / "clusters/lab/geometry"
LAB_MCP = ROOT / "clusters/lab/lab-mcp"
LAB_MCP_SRC = ROOT / "images/lab-mcp"
AGENTS_PRIORITY = ROOT / "clusters/lab/agents/priorityclass.yaml"
RUNBOOK = ROOT / "docs/runbooks/geometry-worker.md"
DECISIONS = ROOT / "docs/decisions"
ADR = DECISIONS / "0011-geometry-runs-as-a-gated-worker-with-no-network.md"

IMAGE = "ghcr.io/baakhoff/geometry:0.1.0"
LAB_MCP_REPO = "ghcr.io/baakhoff/lab-mcp"
FIRST_LAB_MCP_WITH_TOOLS = (0, 3, 0)
SERVICE_URL = "http://geometry.geometry.svc.cluster.local"
GEOMETRY_POD = {"app.kubernetes.io/name": "geometry"}
LAB_MCP_POD = {"app.kubernetes.io/name": "lab-mcp"}
URL_ENV = "GEOMETRY_WORKER_URL"
SAVE_ENV = "MANYFOLD_PACKAGE_SAVE_ENABLED"
FILES = {"namespace.yaml", "priorityclass.yaml", "deployment.yaml", "service.yaml",
         "networkpolicy.yaml", "README.md"}


def load(path):
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


def one(path, kind):
    docs = [d for d in load(path) if d.get("kind") == kind]
    assert len(docs) == 1, f"{path.name}: {len(docs)} {kind} documents"
    return docs[0]


def quantity(value):
    """CPU in cores or memory in bytes, for the units these files use."""
    text = str(value)
    units = {"m": 1e-3, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30}
    for suffix, factor in units.items():
        if text.endswith(suffix):
            return float(text[: -len(suffix)]) * factor
    return float(text)


def section(text, title):
    """The body of one '## title' section of a Markdown file."""
    match = re.search(rf"^## {re.escape(title)}\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    assert match, f"no '## {title}' section"
    return match.group(1)


@pytest.fixture(scope="module")
def deployment():
    return one(GEOMETRY / "deployment.yaml", "Deployment")


@pytest.fixture(scope="module")
def pod(deployment):
    return deployment["spec"]["template"]["spec"]


@pytest.fixture(scope="module")
def container(pod):
    assert len(pod["containers"]) == 1, "one container: the supervisor, nothing beside it"
    return pod["containers"][0]


@pytest.fixture(scope="module")
def lab_mcp_deployment():
    return one(LAB_MCP / "deployment.yaml", "Deployment")


def lab_mcp_box(dep):
    (box,) = dep["spec"]["template"]["spec"]["containers"]
    return box


# --- What is in the directory -------------------------------------------------


def test_the_directory_holds_exactly_the_documented_files():
    assert {p.name for p in GEOMETRY.iterdir()} == FILES


def test_nothing_secret_and_no_way_in_from_outside():
    for path in GEOMETRY.glob("*.yaml"):
        kinds = {d.get("kind") for d in load(path)}
        assert not kinds & {"Secret", "Ingress", "PersistentVolumeClaim", "ServiceAccount",
                            "Role", "RoleBinding", "ClusterRole", "ClusterRoleBinding"}, path.name
    assert not list(GEOMETRY.glob("*.sops.yaml"))


def test_namespace_is_pod_security_restricted():
    ns = one(GEOMETRY / "namespace.yaml", "Namespace")
    assert ns["metadata"]["name"] == "geometry"
    labels = ns["metadata"]["labels"]
    assert labels["pod-security.kubernetes.io/enforce"] == "restricted"
    assert labels["pod-security.kubernetes.io/enforce-version"] == "latest"


# --- The gate --------------------------------------------------------------------
#
# The switches move through four phases, in the runbook's order: each commit
# of "Turning it on" moves one phase right, each commit of "Turning it off"
# one phase left. The checkout may be in any of them, so turning it on needs
# no change here; any other combination fails. The release ships "off".

SWITCHES = ("replicas", URL_ENV, SAVE_ENV)
PHASES = {
    "off": (0, "", "false"),
    "worker": (1, "", "false"),
    "tools": (1, SERVICE_URL, "false"),
    "saving": (1, SERVICE_URL, "true"),
}
ORDER = list(PHASES)


def gate(docs):
    """(replicas, worker URL, package switch) of the two Deployments."""
    geometry, lab_mcp = docs
    env = lab_mcp_box(lab_mcp).get("env", [])
    values = []
    for name in (URL_ENV, SAVE_ENV):
        # In git and in the diff, not in the Secret; and `env` wins over the
        # Secret's `envFrom` if a key of the same name is ever put there.
        entries = [e for e in env if e.get("name") == name]
        assert len(entries) == 1, f"{name}: {len(entries)} entries in lab-mcp's env"
        assert set(entries[0]) == {"name", "value"}, f"{name} must be a plain value"
        values.append(entries[0]["value"])
    return (geometry["spec"].get("replicas"), *values)


def phase_of(state):
    """The documented phase of a switch state; types count (1, not true or "1")."""
    for name, values in PHASES.items():
        if all(type(got) is type(want) and got == want for got, want in zip(state, values, strict=True)):
            return name
    replicas, url, save = state
    raise AssertionError(f"not a documented phase: replicas={replicas!r}, {URL_ENV}={url!r}, {SAVE_ENV}={save!r}")


def switch(docs, name, value):
    """A copy of the Deployments with one switch set, as one runbook commit sets it."""
    geometry, lab_mcp = copy.deepcopy(docs)
    if name == "replicas":
        assert "replicas" in geometry["spec"]
        geometry["spec"]["replicas"] = value
    else:
        (entry,) = [e for e in lab_mcp_box(lab_mcp).get("env", []) if e.get("name") == name]
        entry["value"] = value
    return geometry, lab_mcp


def runbook_steps():
    """Each commit of the runbook as (switch, value): the YAML of "Turning it on" and
    the inline values of "Turning it off"'s numbered steps."""
    text = RUNBOOK.read_text()
    on = []
    for block in re.findall(r"^```yaml\n(.*?)^```", section(text, "Turning it on"), re.M | re.S):
        doc = yaml.safe_load(block)
        (entry,) = [{"name": "replicas", "value": doc["replicas"]}] if isinstance(doc, dict) else doc
        on.append((entry["name"], entry["value"]))
    off = []
    for item in re.findall(r"^\d+\. (.*?)(?=^\d+\. |\Z)", section(text, "Turning it off"), re.M | re.S):
        spans = re.findall(r"`([^`\n]+)`", item)
        if spans[0] in (URL_ENV, SAVE_ENV):
            off.append((spans[0], yaml.safe_load(spans[1])["value"]))
        else:
            off.append(("replicas", yaml.safe_load(spans[0])["replicas"]))
    return on, off


def walk(docs, steps):
    """The phases met when applying the steps in order, starting with the one before."""
    phases = [phase_of(gate(docs))]
    for name, value in steps:
        docs = switch(docs, name, value)
        phases.append(phase_of(gate(docs)))
    return docs, phases


@pytest.fixture(scope="module")
def checkout(deployment, lab_mcp_deployment):
    return deployment, lab_mcp_deployment


@pytest.fixture(scope="module")
def phases(checkout):
    """The Deployments of the checkout carried into each phase by the runbook's own steps."""
    on, off = runbook_steps()
    docs, _ = walk(checkout, off)
    found = {"off": docs}
    for (name, value), phase in zip(on, ORDER[1:], strict=True):
        docs = switch(docs, name, value)
        found[phase] = docs
    return found


def test_the_checkout_is_in_a_documented_phase(checkout):
    assert phase_of(gate(checkout)) in ORDER


def test_the_runbook_sets_each_switch_once_on_and_back_in_reverse():
    on, off = runbook_steps()
    assert on == [(name, value) for name, value in zip(SWITCHES, PHASES["saving"], strict=True)]
    assert off == [(name, value) for name, value in zip(SWITCHES, PHASES["off"], strict=True)][::-1]


def test_the_runbook_steps_move_the_checkout_one_phase_at_a_time(checkout):
    """From whatever the checkout holds: off step by step, on step by step, off again."""
    on, off = runbook_steps()
    docs, down = walk(checkout, off)
    indexes = [ORDER.index(phase) for phase in down]
    assert all(b - a in (0, -1) for a, b in itertools.pairwise(indexes)), down
    assert down[-1] == "off"
    docs, up = walk(docs, on)
    assert up == ORDER
    _, back = walk(docs, off)
    assert back == ORDER[::-1]


def emergency_steps():
    """The "Turning it off" steps the emergency stop sends the reader to, in its order."""
    text = section(RUNBOOK.read_text(), "Emergency stop")
    found = re.search(r'(?:steps|commits)\s+(\d+(?:,\s+\d+)*(?:,?\s+and\s+\d+)?)\s+of\s+"Turning\s+it\s+off"', text)
    assert found, 'the emergency stop names no steps of "Turning it off"'
    return [int(number) for number in re.findall(r"\d+", found[1])]


@pytest.mark.parametrize("start", ["saving", "tools"])
def test_the_emergency_stop_follows_every_step_of_turning_it_off_in_order(phases, start):
    """After the immediate stop, the commits it names take saving or tools to off
    through documented phases only: package saving first, then the URL, then replicas."""
    _, off = runbook_steps()
    numbers = emergency_steps()
    _, seen = walk(phases[start], [off[number - 1] for number in numbers])
    indexes = [ORDER.index(phase) for phase in seen]
    assert all(b - a in (0, -1) for a, b in itertools.pairwise(indexes)), seen
    assert seen[-1] == "off", seen
    assert numbers == list(range(1, len(off) + 1)), numbers
    assert off[numbers[0] - 1][0] == SAVE_ENV


def test_the_emergency_stop_runs_its_two_commands_one_fence_each():
    text = section(RUNBOOK.read_text(), "Emergency stop")
    fences = [block.strip() for block in re.findall(r"^```bash\n(.*?)^```", text, re.M | re.S)]
    assert fences == ["kubectl -n geometry scale deploy/geometry --replicas=0",
                      "kubectl -n geometry wait --for=delete pod -l app.kubernetes.io/name=geometry --timeout=2m"]


@pytest.mark.parametrize("state", [
    pytest.param((0, SERVICE_URL, "false"), id="tools-without-a-worker"),
    pytest.param((0, SERVICE_URL, "true"), id="saving-without-a-worker"),
    pytest.param((1, "", "true"), id="saving-without-the-tools"),
    pytest.param((0, "", "true"), id="saving-alone"),
    pytest.param((2, "", "false"), id="two-replicas"),
    pytest.param((2, SERVICE_URL, "false"), id="two-replicas-with-the-tools"),
    pytest.param((None, "", "false"), id="no-replica-count"),
    pytest.param((True, "", "false"), id="replicas-as-a-boolean"),
    pytest.param(("1", "", "false"), id="replicas-as-a-string"),
    pytest.param((1, SERVICE_URL + "/", "false"), id="url-with-a-slash"),
    pytest.param((1, "http://geometry.geometry", "false"), id="another-url"),
    pytest.param((1, " " + SERVICE_URL, "false"), id="url-with-a-space"),
    pytest.param((1, SERVICE_URL, "yes"), id="saving-as-yes"),
    pytest.param((1, SERVICE_URL, "True"), id="saving-capitalised"),
    pytest.param((1, SERVICE_URL, True), id="saving-as-a-boolean"),
    pytest.param((0, "", False), id="off-as-a-boolean"),
    pytest.param((0, "", ""), id="off-as-empty"),
])
def test_any_other_switch_state_fails(phases, state):
    docs = phases["off"]
    for name, value in zip(SWITCHES, state, strict=True):
        docs = switch(docs, name, value)
    with pytest.raises(AssertionError, match="not a documented phase"):
        phase_of(gate(docs))


@pytest.mark.parametrize("name", [URL_ENV, SAVE_ENV])
@pytest.mark.parametrize("change", ["missing", "twice", "from-a-secret"])
def test_a_switch_that_is_not_one_plain_value_fails(phases, name, change):
    geometry, lab_mcp = copy.deepcopy(phases["tools"])
    env = lab_mcp_box(lab_mcp)["env"]
    (entry,) = [e for e in env if e["name"] == name]
    if change == "missing":
        env.remove(entry)
    elif change == "twice":
        env.append(dict(entry))
    else:
        entry["valueFrom"] = {"secretKeyRef": {"name": "lab-mcp", "key": name}}
    with pytest.raises(AssertionError, match=name):
        gate((geometry, lab_mcp))


# Each phase, built from the checkout's own Deployments, started as lab-mcp
# starts: the switches are read when lab_mcp is imported. The models_save
# switch from the Secret is on, so only the package switch holds saving off.
_REGISTERED = """
import json
from lab_mcp import geometry, packages, tools
names = {fn.__name__ for fn in tools.TOOLS}
print(json.dumps([len(names & geometry.TOOL_NAMES), len(geometry.TOOL_NAMES), packages._enabled()]))
"""


def registered(docs, work):
    _, url, save = gate(docs)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("GEOMETRY_", "MANYFOLD_", "PYTHON"))}
    env.update({URL_ENV: url, SAVE_ENV: save, "MANYFOLD_SAVE_ENABLED": "true", "PYTHONPATH": str(LAB_MCP_SRC),
                "PYTHONDONTWRITEBYTECODE": "1", "WORK_DIR": str(work), "MCP_TOKEN": "t" * 32})
    out = subprocess.run([sys.executable, "-c", _REGISTERED], cwd=LAB_MCP_SRC, env=env, capture_output=True,
                         text=True, timeout=120, check=False)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout)


@pytest.mark.parametrize("phase", ["checkout", *ORDER])
def test_each_phase_offers_what_it_says(phase, checkout, phases, tmp_path):
    docs = checkout if phase == "checkout" else phases[phase]
    phase = phase_of(gate(docs))
    offered, total, saving = registered(docs, tmp_path)
    assert total > 0
    assert offered == (total if phase in ("tools", "saving") else 0), phase
    assert saving is (phase == "saving"), phase


def test_lab_mcp_runs_its_current_release_with_the_geometry_tools(lab_mcp_deployment):
    """The tag follows images/lab-mcp/VERSION, bumped in the same commit (its README)."""
    version = (LAB_MCP_SRC / "VERSION").read_text().strip()
    assert re.fullmatch(r"\d+\.\d+\.\d+", version)
    assert tuple(map(int, version.split("."))) >= FIRST_LAB_MCP_WITH_TOOLS
    assert lab_mcp_box(lab_mcp_deployment)["image"] == f"{LAB_MCP_REPO}:{version}"


# --- The Deployment --------------------------------------------------------------


def test_one_replica_at_most_replaced_not_doubled(deployment):
    spec = deployment["spec"]
    assert deployment["metadata"] == {"name": "geometry", "namespace": "geometry"}
    assert spec["strategy"] == {"type": "Recreate"}
    assert spec["selector"]["matchLabels"] == GEOMETRY_POD
    assert spec["template"]["metadata"]["labels"] == GEOMETRY_POD


def test_runs_the_pinned_image_as_the_worker_entry_point(container):
    assert container["name"] == "geometry"
    assert container["image"] == IMAGE
    assert container["command"] == ["python", "-m", "geometry_worker"]
    assert "args" not in container
    assert container["ports"] == [{"name": "http", "containerPort": 8080}]


def test_no_credentials_and_no_api_token(pod, container):
    assert pod["automountServiceAccountToken"] is False
    assert pod["enableServiceLinks"] is False
    assert "envFrom" not in container
    for env in container.get("env", []):
        assert set(env) == {"name", "value"}, env["name"]
    assert "imagePullSecrets" not in pod


def test_no_privileges(pod, container):
    assert pod["securityContext"] == {
        "runAsNonRoot": True,
        "runAsUser": 10001,
        "runAsGroup": 10001,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }
    for key in ("hostNetwork", "hostPID", "hostIPC", "initContainers", "shareProcessNamespace"):
        assert key not in pod, key


def test_the_only_writable_path_is_a_bounded_scratch_on_disk(pod, container):
    (volume,) = pod["volumes"]
    assert set(volume) == {"name", "emptyDir"}
    # On the node's disk, not in memory, where it would count against the
    # 6 GiB the jobs need.
    assert "medium" not in volume["emptyDir"]
    assert 0 < quantity(volume["emptyDir"]["sizeLimit"]) <= 4 * 2**30
    assert container["volumeMounts"] == [{"name": volume["name"], "mountPath": "/tmp"}]
    env = {e["name"]: e["value"] for e in container.get("env", [])}
    assert env["TMPDIR"] == "/tmp"
    assert env["HOME"] == "/tmp"


def test_low_requests_under_a_four_core_six_gib_ceiling(container):
    res = container["resources"]
    assert quantity(res["limits"]["cpu"]) == 4
    assert quantity(res["limits"]["memory"]) == 6 * 2**30
    # The supervisor idles; a job's room is borrowed while it runs, never
    # reserved.
    assert quantity(res["requests"]["cpu"]) <= 0.1
    assert quantity(res["requests"]["memory"]) <= 256 * 2**20
    assert set(res["limits"]) == {"cpu", "memory"}


def test_probes_ask_the_supervisor_for_health(container):
    for probe in ("readinessProbe", "livenessProbe"):
        assert container[probe]["httpGet"] == {"path": "/health", "port": "http"}, probe
    live = container["livenessProbe"]
    # A job runs in a child process; the supervisor answers while it runs.
    # Two minutes of silence is a wedged supervisor, not a long job.
    assert live["periodSeconds"] * live["failureThreshold"] >= 120


def test_low_priority_that_never_preempts(pod):
    pc = one(GEOMETRY / "priorityclass.yaml", "PriorityClass")
    agents = one(AGENTS_PRIORITY, "PriorityClass")
    assert pod["priorityClassName"] == pc["metadata"]["name"] == "geometry"
    assert pc["preemptionPolicy"] == "Never"
    assert pc["globalDefault"] is False
    # Below every service (0) and above the agent pods (-100) in value; the
    # kubelet's eviction order also weighs usage against requests.
    assert agents["value"] < pc["value"] < 0


# --- The network ----------------------------------------------------------------


def test_service_is_a_cluster_ip_on_80_to_the_pods_8080(container):
    svc = one(GEOMETRY / "service.yaml", "Service")
    assert svc["metadata"] == {"name": "geometry", "namespace": "geometry"}
    assert svc["spec"].get("type", "ClusterIP") == "ClusterIP"
    assert svc["spec"]["selector"] == GEOMETRY_POD
    assert svc["spec"]["ports"] == [{"name": "http", "port": 80, "targetPort": "http"}]
    assert SERVICE_URL == f"http://{svc['metadata']['name']}.{svc['metadata']['namespace']}.svc.cluster.local"


def test_only_lab_mcp_pods_reach_the_worker_and_it_reaches_nothing():
    pol = one(GEOMETRY / "networkpolicy.yaml", "NetworkPolicy")
    spec = pol["spec"]
    assert pol["metadata"]["namespace"] == "geometry"
    assert spec["podSelector"] == {}
    assert spec["policyTypes"] == ["Ingress", "Egress"]
    # No DNS, no API server, no internet, no NAS: so no networkpolicy-no-nas.
    assert spec["egress"] == []
    assert spec["ingress"] == [{
        "from": [{
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "lab-mcp"}},
            "podSelector": {"matchLabels": LAB_MCP_POD},
        }],
        "ports": [{"protocol": "TCP", "port": 8080}],
    }]


def test_lab_mcp_has_the_matching_egress_door_to_the_worker_pods_only():
    pol = one(LAB_MCP / "networkpolicy.yaml", "NetworkPolicy")
    doors = [r for r in pol["spec"]["egress"]
             if any(t.get("namespaceSelector", {}).get("matchLabels", {})
                    .get("kubernetes.io/metadata.name") == "geometry" for t in r.get("to", []))]
    assert doors == [{
        "to": [{
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "geometry"}},
            "podSelector": {"matchLabels": GEOMETRY_POD},
        }],
        "ports": [{"protocol": "TCP", "port": 8080}],
    }]


def test_the_doors_name_labels_the_pods_really_carry():
    dep = one(LAB_MCP / "deployment.yaml", "Deployment")
    labels = dep["spec"]["template"]["metadata"]["labels"]
    assert all(labels.get(k) == v for k, v in LAB_MCP_POD.items())


# --- The docs --------------------------------------------------------------------


def test_the_readme_has_the_sections_of_its_neighbours():
    text = (GEOMETRY / "README.md").read_text()
    for title in ("Who reaches it", "What it can reach", "What it keeps", "Limits", "Its logs",
                  "Turning it on and off"):
        section(text, title)
    assert "docs/runbooks/geometry-worker.md" in text
    assert IMAGE in text and SERVICE_URL in text


def test_the_runbook_turns_it_on_worker_first_and_off_in_reverse():
    text = RUNBOOK.read_text()
    on, off = section(text, "Turning it on"), section(text, "Turning it off")
    on_steps = [on.index("replicas: 1"), on.index(f"{URL_ENV}"), on.index(f"{SAVE_ENV}")]
    assert on_steps == sorted(on_steps), "replicas, then the URL, then package saving"
    assert f"value: {SERVICE_URL}" in on
    assert f'{SAVE_ENV}\n  value: "true"' in on
    off_steps = [off.index(f"{SAVE_ENV}"), off.index(f"{URL_ENV}"), off.index("replicas: 0")]
    assert off_steps == sorted(off_steps), "package saving, then the URL, then replicas"
    assert 'value: ""' in off and 'value: "false"' in off
    section(text, "Before turning it on")
    section(text, "Verification checklist")


def test_the_runbook_commands_name_the_real_objects():
    text = RUNBOOK.read_text()
    for command in ("kubectl -n geometry rollout status deploy/geometry",
                    "kubectl -n geometry port-forward deploy/geometry 8080:8080",
                    "curl -fsS http://127.0.0.1:8080/health",
                    "kubectl -n geometry scale deploy/geometry --replicas=0",
                    "kubectl get priorityclass geometry"):
        assert command in text, command


def test_the_decision_is_recorded_and_indexed():
    text = ADR.read_text()
    assert text.startswith("# 0011 — ")
    assert re.search(r"^- Status: (proposed|accepted)$", text, re.M)
    assert re.search(r"^- Date: 2026-12-16$", text, re.M)
    for title in ("Context", "Decision", "Consequences"):
        section(text, title)
    index = (DECISIONS / "README.md").read_text()
    assert f"]({ADR.name})" in index


def test_lab_mcp_readme_lists_the_worker_where_its_checklist_says():
    text = (LAB_MCP / "README.md").read_text()
    assert re.search(r"^\| 3D geometry \| the geometry worker \|", text, re.M)
    ingress_list = section(text, "Adding a service")
    assert "geometry" in ingress_list.lower()
    assert URL_ENV in text and SAVE_ENV in text


def test_the_repo_readme_lists_the_worker_and_its_runbook():
    text = (ROOT / "README.md").read_text()
    assert "clusters/lab/geometry/README.md" in text
    layout = section(text, "Repo layout")
    assert "geometry worker" in layout
