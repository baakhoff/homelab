"""The geometry worker's manifests and their docs, read as data.

Nothing here can reach a cluster or build an image: it parses the files and
checks the promises clusters/lab/geometry/README.md and the runbook make
about them - a worker that ships switched off, one replica at most that is
replaced rather than doubled, no privileges and no network out, a ClusterIP
on port 80 to the pod's 8080, a network door that both sides agree on, low
requests under a 4 CPU / 6 GiB ceiling, and an order for turning it on and
off that the manifests can actually follow.

It needs only pytest and PyYAML, on the checkout rather than in the image
(the lab-mcp workflow runs it so, with requirements.txt next to it; the
image holds only lab_mcp/), from the repository root:

    PYTHONDONTWRITEBYTECODE=1 uv run --no-project --python 3.13 \\
      --with-requirements images/lab-mcp/manifest-tests/requirements.txt \\
      pytest -q -p no:cacheprovider images/lab-mcp/manifest-tests
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
GEOMETRY = ROOT / "clusters/lab/geometry"
LAB_MCP = ROOT / "clusters/lab/lab-mcp"
AGENTS_PRIORITY = ROOT / "clusters/lab/agents/priorityclass.yaml"
RUNBOOK = ROOT / "docs/runbooks/geometry-worker.md"
DECISIONS = ROOT / "docs/decisions"
ADR = DECISIONS / "0011-geometry-runs-as-a-gated-worker-with-no-network.md"

IMAGE = "ghcr.io/baakhoff/geometry:0.1.0"
LAB_MCP_IMAGE = "ghcr.io/baakhoff/lab-mcp:0.3.0"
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
def lab_mcp_env():
    dep = one(LAB_MCP / "deployment.yaml", "Deployment")
    (box,) = dep["spec"]["template"]["spec"]["containers"]
    return {e["name"]: e for e in box.get("env", [])}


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


def test_it_ships_switched_off(deployment, lab_mcp_env):
    """Off on both sides until the owner's opt-in commits (the runbook).

    Turning it on changes these three values, and this test, in those commits.
    """
    assert deployment["spec"]["replicas"] == 0
    assert lab_mcp_env[URL_ENV]["value"] == ""
    assert lab_mcp_env[SAVE_ENV]["value"] == "false"


def test_the_gate_values_are_only_ever_off_or_on(deployment, lab_mcp_env):
    assert deployment["spec"]["replicas"] in (0, 1)
    assert lab_mcp_env[URL_ENV]["value"] in ("", SERVICE_URL)
    assert lab_mcp_env[SAVE_ENV]["value"] in ("false", "true")


def test_the_tools_never_point_at_a_worker_that_is_not_running(deployment, lab_mcp_env):
    if lab_mcp_env[URL_ENV]["value"]:
        assert deployment["spec"]["replicas"] == 1


def test_the_switches_are_plain_values_in_the_deployment(lab_mcp_env):
    # In git and in the diff, not in the Secret; and `env` wins over the
    # Secret's `envFrom` if a key of the same name is ever put there.
    for name in (URL_ENV, SAVE_ENV):
        assert set(lab_mcp_env[name]) == {"name", "value"}, name


def test_lab_mcp_runs_the_first_release_with_the_geometry_tools():
    dep = one(LAB_MCP / "deployment.yaml", "Deployment")
    (box,) = dep["spec"]["template"]["spec"]["containers"]
    assert box["image"] == LAB_MCP_IMAGE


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
    # Below every service (0); the agent pods stay the first to go, as
    # their PriorityClass and ADR 0006 say.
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
