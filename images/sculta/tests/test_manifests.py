"""The Sculta worker's manifests, workflow and Dockerfile, read as data.

Nothing here can reach a cluster or build an image: it parses the files and
checks the promises the README makes about them - one stateless replica with
no privileges and no egress, a ClusterIP on port 80 to the pod's 8080, a
network door that both sides agree on, the admin gate on exactly two read-only
paths, and a workflow that publishes only an image it has tested.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
SCULTA = ROOT / "clusters/lab/sculta"
DOCKERFILE = ROOT / "images/sculta/Dockerfile"
WORKFLOW = ROOT / ".github/workflows/sculta-image.yml"
LAB_MCP = ROOT / "clusters/lab/lab-mcp"

SERVER_SHA256 = "44f50cf72e04ef63150faeb989f119b1d04b74bc9764dc081d1601bd00494123"
GATE_AUTH_URL = "http://oauth2-proxy.oauth2-proxy.svc.cluster.local/oauth2/auth?allowed_groups=lab-admins"
GATE_SIGNIN = "https://auth.lab.baakhoff.com/oauth2/start?rd=$scheme://$host$request_uri"
SCULTA_POD = {"app.kubernetes.io/name": "sculta"}
LAB_MCP_POD = {"app.kubernetes.io/name": "lab-mcp"}


def load(path):
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


def one(path, kind):
    docs = [d for d in load(path) if d.get("kind") == kind]
    assert len(docs) == 1, f"{path.name}: {len(docs)} {kind} documents"
    return docs[0]


def dockerfile_arg(name):
    m = re.search(rf"^ARG {name}=(\S+)$", DOCKERFILE.read_text(), re.M)
    assert m, f"Dockerfile has no ARG {name}="
    return m.group(1)


@pytest.fixture(scope="module")
def deployment():
    return one(SCULTA / "deployment.yaml", "Deployment")


@pytest.fixture(scope="module")
def pod(deployment):
    return deployment["spec"]["template"]["spec"]


@pytest.fixture(scope="module")
def container(pod):
    assert len(pod["containers"]) == 1
    return pod["containers"][0]


# -- what is in the folder -----------------------------------------------


def test_the_folder_holds_the_five_manifests_and_a_readme_and_nothing_stateful():
    names = sorted(p.name for p in SCULTA.iterdir())
    assert names == ["README.md", "deployment.yaml", "ingress.yaml", "namespace.yaml", "networkpolicy.yaml", "service.yaml"]
    kinds = sorted(d["kind"] for p in SCULTA.glob("*.yaml") for d in load(p))
    assert kinds == ["Deployment", "Ingress", "Namespace", "NetworkPolicy", "Service"]


def test_every_object_is_in_the_sculta_namespace():
    for path in SCULTA.glob("*.yaml"):
        for doc in load(path):
            if doc["kind"] == "Namespace":
                assert doc["metadata"]["name"] == "sculta"
            else:
                assert doc["metadata"]["namespace"] == "sculta", f"{path.name}: {doc['kind']}"


def test_the_namespace_enforces_the_restricted_pod_security_profile():
    labels = one(SCULTA / "namespace.yaml", "Namespace")["metadata"]["labels"]
    assert labels["pod-security.kubernetes.io/enforce"] == "restricted"
    assert labels["pod-security.kubernetes.io/enforce-version"] == "latest"


# -- the Deployment ------------------------------------------------------


def test_one_replica_of_the_pinned_image(deployment, container):
    assert deployment["spec"]["replicas"] == 1
    version = dockerfile_arg("SCULTA_VERSION")
    assert container["image"] == f"ghcr.io/baakhoff/sculta:{version}"
    assert deployment["spec"]["selector"]["matchLabels"] == SCULTA_POD
    assert deployment["spec"]["template"]["metadata"]["labels"] == SCULTA_POD


def test_no_token_no_volumes_no_host_access(pod):
    assert pod["automountServiceAccountToken"] is False
    assert pod["enableServiceLinks"] is False
    assert "volumes" not in pod
    for key in ("hostNetwork", "hostPID", "hostIPC", "serviceAccountName", "initContainers"):
        assert key not in pod, key


def test_runs_as_the_images_user_with_nothing_to_escalate_to(pod, container):
    sc = pod["securityContext"]
    assert sc["runAsNonRoot"] is True
    assert sc["seccompProfile"] == {"type": "RuntimeDefault"}
    user = re.search(r"^USER (\d+):(\d+)$", DOCKERFILE.read_text(), re.M)
    assert user, "the Dockerfile sets no numeric USER"
    assert (sc["runAsUser"], sc["runAsGroup"]) == (int(user.group(1)), int(user.group(2)))
    csc = container["securityContext"]
    assert csc["allowPrivilegeEscalation"] is False
    assert csc["readOnlyRootFilesystem"] is True
    assert csc["capabilities"] == {"drop": ["ALL"]}
    assert "privileged" not in csc
    assert "volumeMounts" not in container


def test_listens_on_8080_with_a_bounded_worker_pool(container):
    assert container["ports"] == [{"name": "http", "containerPort": 8080}]
    env = {e["name"]: e["value"] for e in container["env"]}
    assert env["FORMA_BIND"] == "0.0.0.0:8080"
    assert 1 <= int(env["FORMA_WORKERS"]) <= 4
    assert set(env) == {"FORMA_BIND", "FORMA_WORKERS"}
    assert "envFrom" not in container


def test_ci_checks_the_worker_with_the_clusters_worker_count(container):
    env = {e["name"]: e["value"] for e in container["env"]}
    text = WORKFLOW.read_text()
    assert f"--env FORMA_WORKERS={env['FORMA_WORKERS']}" in text
    assert f"--workers {env['FORMA_WORKERS']}" in text


def test_memory_and_cpu_are_capped(container):
    res = container["resources"]
    assert set(res["requests"]) == {"cpu", "memory"}
    assert set(res["limits"]) == {"cpu", "memory"}


def test_probes_ask_health_on_the_named_port(container):
    for probe in ("readinessProbe", "livenessProbe"):
        get = container[probe]["httpGet"]
        assert get == {"path": "/health", "port": "http"}, probe
        assert container[probe]["timeoutSeconds"] >= 1
    live = container["livenessProbe"]
    # A pool held by one script for this long is restarted (README, "Limits").
    assert live["periodSeconds"] * live["failureThreshold"] <= 180


# -- the Service ----------------------------------------------------------


def test_cluster_ip_port_80_to_the_pods_8080(container):
    svc = one(SCULTA / "service.yaml", "Service")
    assert svc["metadata"]["name"] == "sculta"
    assert svc["spec"].get("type", "ClusterIP") == "ClusterIP"
    assert svc["spec"]["selector"] == SCULTA_POD
    (port,) = svc["spec"]["ports"]
    assert port["port"] == 80
    named = {p["name"]: p["containerPort"] for p in container["ports"]}
    assert named.get(port["targetPort"], port["targetPort"]) == 8080


# -- the network: both halves of the one door -----------------------------


def peers_and_ports(rule, side):
    return rule[side], sorted((p.get("protocol", "TCP"), p["port"]) for p in rule["ports"])


def test_the_worker_has_no_egress_at_all():
    pol = one(SCULTA / "networkpolicy.yaml", "NetworkPolicy")
    assert pol["spec"]["podSelector"] == {}
    assert sorted(pol["spec"]["policyTypes"]) == ["Egress", "Ingress"]
    assert not pol["spec"].get("egress")


def test_only_lab_mcp_pods_and_the_gate_reach_the_worker():
    pol = one(SCULTA / "networkpolicy.yaml", "NetworkPolicy")
    rules = [peers_and_ports(r, "from") for r in pol["spec"]["ingress"]]
    lab_mcp = [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "lab-mcp"}}, "podSelector": {"matchLabels": LAB_MCP_POD}}]
    gate = [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "ingress-nginx"}}}]
    assert sorted(rules, key=str) == sorted([(lab_mcp, [("TCP", 8080)]), (gate, [("TCP", 8080)])], key=str)


def test_lab_mcp_has_the_matching_egress_door_to_the_worker_pods_only():
    pol = one(LAB_MCP / "networkpolicy.yaml", "NetworkPolicy")
    doors = [
        peers_and_ports(r, "to")
        for r in pol["spec"]["egress"]
        if any(p.get("namespaceSelector", {}).get("matchLabels", {}).get("kubernetes.io/metadata.name") == "sculta" for p in r["to"])
    ]
    want = [{"namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "sculta"}}, "podSelector": {"matchLabels": SCULTA_POD}}]
    assert doors == [(want, [("TCP", 8080)])]


def test_the_door_names_the_labels_the_lab_mcp_pods_really_carry():
    dep = one(LAB_MCP / "deployment.yaml", "Deployment")
    labels = dep["spec"]["template"]["metadata"]["labels"]
    assert all(labels.get(k) == v for k, v in LAB_MCP_POD.items())


# -- the gate -------------------------------------------------------------


def test_admin_gate_on_health_and_spec_only():
    ing = one(SCULTA / "ingress.yaml", "Ingress")
    ann = ing["metadata"]["annotations"]
    assert ann["nginx.ingress.kubernetes.io/auth-url"] == GATE_AUTH_URL
    assert ann["nginx.ingress.kubernetes.io/auth-signin"] == GATE_SIGNIN
    (rule,) = ing["spec"]["rules"]
    paths = {(p["path"], p["pathType"]) for p in rule["http"]["paths"]}
    assert paths == {("/health", "Exact"), ("/spec", "Exact")}
    for p in rule["http"]["paths"]:
        assert p["backend"] == {"service": {"name": "sculta", "port": {"number": 80}}}
    assert "tls" not in ing["spec"]


def test_the_homepage_tile_opens_the_spec_on_the_gated_host():
    ing = one(SCULTA / "ingress.yaml", "Ingress")
    ann = ing["metadata"]["annotations"]
    host = ing["spec"]["rules"][0]["host"]
    assert host == "sculta.lab.baakhoff.com"
    assert ann["gethomepage.dev/enabled"] == "true"
    assert ann["gethomepage.dev/href"] == f"https://{host}/spec"
    assert ann["gethomepage.dev/group"] in {"Home", "Tools", "Platform", "Data", "Play"}


# -- the image and the workflow -------------------------------------------


def test_the_dockerfile_pins_and_checks_the_release_binary():
    text = DOCKERFILE.read_text()
    assert dockerfile_arg("SCULTA_VERSION") == "0.4.6"
    assert dockerfile_arg("SERVER_SHA256") == SERVER_SHA256
    assert "forma-server-linux-x86_64-musl.tar.gz" in text
    assert "sha256sum -c" in text
    froms = re.findall(r"^FROM (\S+)", text, re.M)
    assert froms[-1] == "scratch"
    assert all(":" in f and not f.endswith(":latest") for f in froms[:-1])
    assert re.search(r'^ENTRYPOINT \["/usr/local/bin/forma-server"\]$', text, re.M)


def test_the_workflow_publishes_only_from_main_and_only_after_the_test():
    wf = yaml.safe_load(WORKFLOW.read_text())
    on = wf.get("on", wf.get(True))
    assert on["push"]["branches"] == ["main"]
    assert "pull_request" in on
    assert wf["permissions"] == {"contents": "read"}
    test, publish = wf["jobs"]["test"], wf["jobs"]["publish"]
    assert "permissions" not in test
    assert publish["needs"] == "test"
    gate = "github.ref == 'refs/heads/main' && (github.event_name == 'push' || github.event_name == 'workflow_dispatch')"
    assert publish["if"] == gate
    assert publish["concurrency"] == {"group": "sculta-production-publish", "cancel-in-progress": False}
    assert publish["permissions"] == {"contents": "read", "packages": "write"}
    steps = publish["steps"]
    pushes = [s for s in steps if "docker push" in s.get("run", "")]
    assert len(pushes) == 1 and "docker build" not in str(steps)
    upload = next(s for s in test["steps"] if "upload-artifact" in s.get("uses", ""))
    save = next(s for s in test["steps"] if "docker save" in s.get("run", ""))
    assert upload["if"] == save["if"] == gate
    assert '"$RUNNER_TEMP/sculta.tar" sculta:tested' in save["run"]
    download = next(s for s in steps if "download-artifact" in s.get("uses", ""))
    assert download["with"]["name"] == upload["with"]["name"]
    assert download["with"]["path"] == "${{ runner.temp }}"
    check = next(s for s in steps if "check_ghcr_tag.py" in s.get("run", ""))
    scan = next(s for s in steps if "aquasec/trivy:" in s.get("run", ""))
    push, = pushes
    assert steps.index(download) < steps.index(check) < steps.index(scan) < steps.index(push)
    assert scan["if"] == push["if"] == f"steps.{check['id']}.outputs.absent == 'true'"
    assert '$RUNNER_TEMP/sculta.tar,dst=/scan/sculta.tar,readonly' in scan["run"]
    assert "image --input /scan/sculta.tar" in scan["run"] and "--exit-code 1" in scan["run"]
    assert "0.76.1@sha256:790fd66d1697395d8693d1acaa1ea702406a20f109b6fc7bac8db623eca6c06c" in scan["run"]
    assert "continue-on-error" not in scan
    assert 'docker load --input "$RUNNER_TEMP/sculta.tar"' in push["run"]


def test_a_change_to_what_goes_into_the_image_publishes_it():
    wf = yaml.safe_load(WORKFLOW.read_text())
    on = wf.get("on", wf.get(True))
    push = set(on["push"]["paths"])
    copied = re.findall(r"^COPY (?!--from)(\S+) ", DOCKERFILE.read_text(), re.M)
    assert copied, "the Dockerfile copies nothing from the build context"
    for src in copied:
        assert (DOCKERFILE.parent / src).is_file(), src
        assert f"images/sculta/{src}" in push, src
    assert {"images/sculta/Dockerfile", "images/sculta/check_ghcr_tag.py", ".github/workflows/sculta-image.yml"} <= push
    pr = set(on["pull_request"]["paths"])
    assert {"images/sculta/**", "clusters/lab/sculta/**", "clusters/lab/lab-mcp/networkpolicy.yaml",
            "clusters/lab/lab-mcp/deployment.yaml", ".github/workflows/sculta-image.yml"} <= pr


def test_the_workflow_runs_the_checks_on_the_real_worker_with_no_network():
    wf = yaml.safe_load(WORKFLOW.read_text())
    runs = "\n".join(s.get("run", "") for s in wf["jobs"]["test"]["steps"])
    assert "--network none" in runs
    assert "--network container:sculta-worker" in runs
    assert "worker_checks.py http://127.0.0.1:8080" in runs
    assert "--read-only" in runs and "--cap-drop ALL" in runs and "--user 10001:10001" in runs
    assert "pytest" in runs


def test_the_workflow_runs_lab_mcps_tool_tests_on_the_real_worker_with_no_network():
    wf = yaml.safe_load(WORKFLOW.read_text())
    on = wf.get("on", wf.get(True))
    assert "images/lab-mcp/**" in on["pull_request"]["paths"]
    runs = [s.get("run", "") for s in wf["jobs"]["test"]["steps"]]
    started = next(i for i, run in enumerate(runs) if "--name sculta-worker" in run)
    built = [i for i, run in enumerate(runs) if "docker build" in run and "lab-mcp:worker-tests" in run]
    # The test image gets its packages while there is still a network; the tests then run without one.
    assert built and built[0] < started
    tested = [i for i, run in enumerate(runs) if "SCULTA_WORKER_URL=http://127.0.0.1:8080" in run]
    assert len(tested) == 1 and tested[0] > started
    run = runs[tested[0]]
    assert "--network container:sculta-worker" in run and "lab-mcp:worker-tests" in run
    assert "--read-only" in run and "--cap-drop ALL" in run
    assert "pip" not in run
    for test in ("tests/test_sculta_worker.py", "tests/test_revisions.py"):
        assert test in run and (ROOT / "images/lab-mcp" / test).is_file(), test
    # A test meant for the real worker that skips (no SCULTA_WORKER_URL) fails the step instead.
    assert "grep -qi skipped" in run
