"""Music Assistant's manifests, guard script, stages and docs, read as data.

Nothing here talks to a cluster or runs the server's image. It parses
clusters/lab/music-assistant/, the backup driver's files and the staged
activation files under activation/music-assistant/, replays the documented
stage steps on temporary copies of those (non-secret) files, and runs the
guard script against temporary directories and a stand-in for the server's
modules. The real image is exercised by image_smoke.py, in CI only.
"""
from __future__ import annotations

import http.server
import json
import os
import runpy
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
LAB = ROOT / "clusters/lab"
MA_REL = Path("clusters/lab/music-assistant")
ACT_REL = Path("activation/music-assistant")
MA = ROOT / MA_REL
ACT = ROOT / ACT_REL
NAMESPACE = "music-assistant"
SERVER_LABEL = {"app.kubernetes.io/name": "music-assistant"}
# By digest (the 2.11.1 index), so neither the entrypoint the guard relies on
# nor the code it was read against can change under the tag.
IMAGE = ("ghcr.io/music-assistant/server:2.11.1"
         "@sha256:bc5fc89e943cd4821ee8af1c810a426c95121d9021cc4d8c7fd1105463bf84cc")
# The image's own PATH (its config, linux/amd64 and arm64 of the 2.11.1 index
# sha256:bc5fc89e...), with the guard's bin first so the entrypoint's `mass`
# is the guard's wrapper.
IMAGE_PATH = "/app/venv/bin:/usr/local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
GUARDED_PATH = "/guard/bin:" + IMAGE_PATH
VERIFIED_REVISION = "a94178f4a6bf5df58244fea618fc6e459e044150"

# Pod Security baseline as pod-security-admission v0.36.4 policy/check_*.go
# states it, for the checks below that predict what baseline admits.
BASELINE_CAPS = {
    "AUDIT_WRITE", "CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "KILL", "MKNOD",
    "NET_BIND_SERVICE", "SETFCAP", "SETGID", "SETPCAP", "SETUID", "SYS_CHROOT",
}
BASELINE_SYSCTLS = {
    "kernel.shm_rmid_forced", "net.ipv4.ip_local_port_range", "net.ipv4.ip_unprivileged_port_start",
    "net.ipv4.tcp_syncookies", "net.ipv4.ping_group_range", "net.ipv4.ip_local_reserved_ports",
    "net.ipv4.tcp_keepalive_time", "net.ipv4.tcp_fin_timeout", "net.ipv4.tcp_keepalive_intvl",
    "net.ipv4.tcp_keepalive_probes", "net.ipv4.tcp_rmem", "net.ipv4.tcp_wmem",
}
SELINUX_TYPES = {"", "container_t", "container_init_t", "container_kvm_t", "container_engine_t"}
PROFILE_TYPES = {"RuntimeDefault", "Localhost"}
APPARMOR_ANNOTATION = "container.apparmor.security.beta.kubernetes.io/"


def load(path: Path) -> list[dict]:
    return [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if d]


def objects(directory: Path) -> list[tuple[str, dict]]:
    return [(p.name, d) for p in sorted(directory.glob("*.yaml")) for d in load(p)]


def one(objs, kind: str, name: str) -> dict:
    found = [d for _, d in objs if d["kind"] == kind and d["metadata"]["name"] == name]
    assert len(found) == 1, f"expected one {kind}/{name}, found {len(found)}"
    return found[0]


def pod_template(obj: dict) -> tuple[dict, dict] | None:
    """(metadata, spec) of the pods an object makes, or None if it makes none."""
    kind = obj["kind"]
    if kind == "Pod":
        return obj.get("metadata", {}), obj["spec"]
    if kind in {"Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Job"}:
        tpl = obj["spec"]["template"]
        return tpl.get("metadata", {}), tpl["spec"]
    if kind == "CronJob":
        tpl = obj["spec"]["jobTemplate"]["spec"]["template"]
        return tpl.get("metadata", {}), tpl["spec"]
    return None


def containers(spec: dict) -> list[dict]:
    return (spec.get("initContainers", []) + spec["containers"]
            + spec.get("ephemeralContainers", []))


def handler_hosts(c: dict) -> list[str]:
    hosts = []
    handlers = [c.get(p) for p in ("livenessProbe", "readinessProbe", "startupProbe")]
    handlers += [c.get("lifecycle", {}).get(h) for h in ("postStart", "preStop")]
    for h in filter(None, handlers):
        for kind in ("httpGet", "tcpSocket"):
            if h.get(kind, {}).get("host"):
                hosts.append(h[kind]["host"])
    return hosts


def baseline_violations(meta: dict, spec: dict) -> list[str]:
    """What Pod Security baseline would refuse in this pod, in words."""
    out = []
    for field in ("hostNetwork", "hostPID", "hostIPC"):
        if spec.get(field):
            out.append(field)
    psc = spec.get("securityContext", {})
    if psc.get("windowsOptions", {}).get("hostProcess"):
        out.append("hostProcess")
    if psc.get("seccompProfile", {}).get("type", "RuntimeDefault") not in PROFILE_TYPES:
        out.append("seccomp")
    if psc.get("appArmorProfile", {}).get("type", "RuntimeDefault") not in PROFILE_TYPES:
        out.append("appArmor")
    se = psc.get("seLinuxOptions", {})
    if se.get("user") or se.get("role") or se.get("type", "") not in SELINUX_TYPES:
        out.append("seLinuxOptions")
    for s in psc.get("sysctls", []):
        if s["name"] not in BASELINE_SYSCTLS:
            out.append(f"sysctl {s['name']}")
    for v in spec.get("volumes", []):
        if "hostPath" in v:
            out.append(f"hostPath {v['name']}")
    for k, v in meta.get("annotations", {}).items():
        if k.startswith(APPARMOR_ANNOTATION) and not (
                v in ("", "runtime/default") or v.startswith("localhost/")):
            out.append("appArmor annotation")
    for c in containers(spec):
        sc = c.get("securityContext", {})
        if sc.get("privileged"):
            out.append(f"{c['name']} privileged")
        added = set(sc.get("capabilities", {}).get("add", [])) - BASELINE_CAPS
        if added:
            out.append(f"{c['name']} adds {sorted(added)}")
        if sc.get("procMount", "Default") != "Default":
            out.append(f"{c['name']} procMount")
        if sc.get("seccompProfile", {}).get("type", "RuntimeDefault") not in PROFILE_TYPES:
            out.append(f"{c['name']} seccomp")
        if sc.get("appArmorProfile", {}).get("type", "RuntimeDefault") not in PROFILE_TYPES:
            out.append(f"{c['name']} appArmor")
        if sc.get("windowsOptions", {}).get("hostProcess"):
            out.append(f"{c['name']} hostProcess")
        cse = sc.get("seLinuxOptions", {})
        if cse.get("user") or cse.get("role") or cse.get("type", "") not in SELINUX_TYPES:
            out.append(f"{c['name']} seLinuxOptions")
        for p in c.get("ports", []):
            if p.get("hostPort"):
                out.append(f"{c['name']} hostPort {p['hostPort']}")
        if handler_hosts(c):
            out.append(f"{c['name']} probe or lifecycle host")
    return out


def server_deployment(objs) -> dict:
    return one(objs, "Deployment", "music-assistant")


def server_container(dep: dict) -> dict:
    (c,) = dep["spec"]["template"]["spec"]["containers"]
    return c


def env_of(container: dict) -> dict[str, str]:
    return {e["name"]: e.get("value") for e in container.get("env", [])}


# --- Stages: one marker, exact copies, nothing partial ------------------------------------

STAGES = ("setup", "admission", "pod-security", "host-network")
STEP_DIRS = {"admission": "step-1-admission", "pod-security": "step-2-pod-security",
             "host-network": "step-3-host-network"}
SETUP_FILES = frozenset({
    "README.md", "STAGE", "deployment.yaml", "guard.yaml", "namespace.yaml",
    "networkpolicy-no-nas.yaml", "networkpolicy-setup-no-ingress.yaml", "pot-provider.yaml",
    "pvc.yaml"})
PATCH_REL = ACT_REL / "backup/backup-target.patch"
TARGET = "music-assistant/music-assistant-data"


def stage_of(root: Path) -> str:
    return (root / MA_REL / "STAGE").read_text(encoding="utf-8").strip()


def step_tree(root: Path, stage: str) -> Path:
    return root / ACT_REL / STEP_DIRS[stage] / MA_REL


def step_files(root: Path, stage: str) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(step_tree(root, stage).iterdir()) if p.is_file()}


def step_removals(root: Path, stage: str) -> list[str]:
    path = root / ACT_REL / STEP_DIRS[stage] / "REMOVE"
    if not path.exists():
        return []
    names = path.read_text(encoding="utf-8").split()
    assert all(Path(n).parent == MA_REL for n in names), names
    return [Path(n).name for n in names]


def planned(root: Path, stage: str) -> tuple[set[str], dict[str, bytes]]:
    """The files the Flux root holds at a stage, and the content each step fixes."""
    names, content = set(SETUP_FILES), {}
    for s in STAGES[1:STAGES.index(stage) + 1]:
        files = step_files(root, s)
        names |= set(files)
        content.update(files)
        for gone in step_removals(root, s):
            names.discard(gone)
            content.pop(gone, None)
    return names, content


def stage_problems(root: Path) -> list[str]:
    stage = stage_of(root)
    if stage not in STAGES:
        return [f"STAGE says {stage!r}, not one of {STAGES}"]
    out = []
    for s in STAGES[1:]:
        if step_files(root, s).get("STAGE", b"").decode().strip() != s:
            out.append(f"{STEP_DIRS[s]}/.../STAGE does not say {s}")
    ma = root / MA_REL
    names, content = planned(root, stage)
    actual = {p.name for p in ma.iterdir()}
    if actual != names:
        out.append(f"{stage}: unplanned {sorted(actual - names)}, missing {sorted(names - actual)}")
    for name, data in sorted(content.items()):
        if (ma / name).is_file() and (ma / name).read_bytes() != data:
            out.append(f"{stage}: {name} differs from its step's copy")
    for later in STAGES[STAGES.index(stage) + 1:]:
        for name, data in step_files(root, later).items():
            if name != "STAGE" and (ma / name).is_file() and (ma / name).read_bytes() == data:
                out.append(f"{stage}: {name} is already {later}'s")
    return out


def flux_root_problems(root: Path) -> list[str]:
    """What each stage must hold, read from the manifests themselves."""
    stage = stage_of(root)
    n = STAGES.index(stage)
    objs = objects(root / MA_REL)
    out = []
    labels = one(objs, "Namespace", NAMESPACE)["metadata"]["labels"]
    psa = {k.rsplit("/", 1)[1]: v for k, v in labels.items()
           if k.startswith("pod-security.kubernetes.io/") and not k.endswith("-version")}
    want = {"enforce": "baseline"} if n < 2 else {
        "enforce": "privileged", "warn": "baseline", "audit": "baseline"}
    if psa != want:
        out.append(f"{stage}: namespace Pod Security {psa}, want {want}")
    policies = [o["kind"] for _, o in objs if o["kind"].startswith("ValidatingAdmissionPolicy")]
    if sorted(policies) != (["ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding"]
                            if n >= 1 else []):
        out.append(f"{stage}: admission policy objects {policies}")
    for name, obj in objs:
        tpl = pod_template(obj)
        if tpl is None:
            continue
        is_server = obj["kind"] == "Deployment" and obj["metadata"]["name"] == "music-assistant"
        allowed = ["hostNetwork"] if (n == 3 and is_server) else []
        if baseline_violations(*tpl) != allowed:
            out.append(f"{stage}: {name} {baseline_violations(*tpl)}")
    guard_stage = env_of(server_container(server_deployment(objs))).get("MA_GUARD_STAGE")
    if guard_stage != ("open" if n == 3 else "setup"):
        out.append(f"{stage}: server guard stage {guard_stage!r}")
    exposed = [o["kind"] for _, o in objs if o["kind"] == "Ingress"
               or (o["kind"] == "Service" and o["spec"].get("selector") == SERVER_LABEL)]
    locked = any(o["kind"] == "NetworkPolicy" and o["metadata"]["name"] == "setup-no-ingress"
                 for _, o in objs)
    if n < 3 and (exposed or not locked):
        out.append(f"{stage}: server exposed by {exposed} or ingress lock missing")
    if n == 3 and (sorted(exposed) != ["Ingress", "Service"] or locked):
        out.append(f"{stage}: server should be routed and unlocked")
    return out


def backup_env(root: Path = ROOT) -> dict[str, str]:
    (cron,) = [d for d in load(root / "clusters/lab/backup/cronjob-backup.yaml")
               if d["kind"] == "CronJob"]
    (driver,) = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]
    return {e["name"]: e.get("value", "") for e in driver["env"]}


def git_apply_check(root: Path, *flags: str) -> bool:
    return subprocess.run(["git", "apply", "--check", *flags, str(root / PATCH_REL)],
                          cwd=root, capture_output=True).returncode == 0


def backup_state(root: Path) -> str:
    """staged or enrolled - the patch's own two states - or unplanned."""
    forward, reverse = git_apply_check(root), git_apply_check(root, "-R")
    if forward and not reverse:
        state = "staged"
    elif reverse and not forward:
        state = "enrolled"
    else:
        return "unplanned"
    listed = TARGET in backup_env(root)["BACKUP_TARGETS"].split()
    return state if listed == (state == "enrolled") else "unplanned"


def test_stage_marker_names_a_planned_stage_and_the_files_match_it():
    assert stage_problems(ROOT) == []


def test_flux_root_holds_what_its_stage_needs():
    assert flux_root_problems(ROOT) == []


def test_backup_is_staged_or_enrolled_by_its_patch_only():
    assert backup_state(ROOT) in {"staged", "enrolled"}


# Temporary copies of the non-secret files the stages touch: the documented
# steps are replayed on them, whole and in part.

def fixture_tree(tmp: Path) -> Path:
    root = tmp / "repo"
    shutil.copytree(MA, root / MA_REL)
    shutil.copytree(ACT, root / ACT_REL)
    (root / "clusters/lab/backup").mkdir(parents=True)
    for name in ("cronjob-backup.yaml", "README.md"):
        shutil.copy2(LAB / "backup" / name, root / "clusters/lab/backup" / name)
    assert not list(root.rglob("*.sops.yaml"))
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    return root


def apply_step(root: Path, stage: str, *, marker: bool = True, files: bool = True,
               removals: bool = True) -> None:
    """What the activation README says to do for a step, from the repository root."""
    for name, data in step_files(root, stage).items():
        if (name == "STAGE" and marker) or (name != "STAGE" and files):
            (root / MA_REL / name).write_bytes(data)
    if removals:
        for name in step_removals(root, stage):
            (root / MA_REL / name).unlink()


def all_problems(root: Path) -> list[str]:
    out = stage_problems(root)
    return out or flux_root_problems(root)


def remaining_steps() -> list[str]:
    return list(STAGES[STAGES.index(stage_of(ROOT)) + 1:])


def test_every_remaining_step_leads_to_a_planned_stage(tmp_path):
    root = fixture_tree(tmp_path)
    assert all_problems(root) == []
    for stage in remaining_steps():
        apply_step(root, stage)
        assert stage_of(root) == stage
        assert all_problems(root) == [], stage


@pytest.mark.parametrize("break_it", [
    "marker only", "files only", "skip a step", "edit after copy", "unplanned file",
    "keep the removed file"])
def test_partial_or_mixed_activation_is_refused(tmp_path, break_it):
    steps = remaining_steps()
    if not steps:
        pytest.skip("the last stage is active; nothing left to apply")
    root = fixture_tree(tmp_path)
    nxt = steps[0]
    if break_it == "marker only":
        apply_step(root, nxt, files=False)
    elif break_it == "files only":
        apply_step(root, nxt, marker=False)
    elif break_it == "skip a step":
        if len(steps) < 2:
            pytest.skip("one step left")
        apply_step(root, steps[1])
    elif break_it == "edit after copy":
        apply_step(root, nxt)
        name = sorted(n for n in step_files(root, nxt) if n.endswith(".yaml"))[0]
        path = root / MA_REL / name
        path.write_text(path.read_text() + "# hand edit\n")
    elif break_it == "unplanned file":
        (root / MA_REL / "extra.yaml").write_text("apiVersion: v1\nkind: ConfigMap\n")
    elif break_it == "keep the removed file":
        for stage in steps:
            apply_step(root, stage, removals=stage != "host-network")
        if "host-network" not in steps:
            pytest.skip("step 3 already applied")
    assert all_problems(root) != []


def test_backup_patch_moves_between_its_two_states_only(tmp_path):
    root = fixture_tree(tmp_path)
    start = backup_state(root)
    assert start in {"staged", "enrolled"}
    flags = [] if start == "staged" else ["-R"]
    subprocess.run(["git", "apply", *flags, str(root / PATCH_REL)], cwd=root, check=True)
    assert backup_state(root) == {"staged": "enrolled", "enrolled": "staged"}[start]
    # A hand edit of one file - the list without the README row - is neither.
    root2 = fixture_tree(tmp_path / "half")
    cron = root2 / "clusters/lab/backup/cronjob-backup.yaml"
    text = cron.read_text()
    if start == "staged":
        anchor = "                    knowledge/data-postgres-0\n"
        assert anchor in text
        cron.write_text(text.replace(anchor, anchor + f"                    {TARGET}\n"))
    else:
        cron.write_text(text.replace(f"                    {TARGET}\n", ""))
    assert backup_state(root2) == "unplanned"


# --- The setup stage's own files -----------------------------------------------------------


def setup_stage_deployment() -> dict:
    if stage_of(ROOT) == "host-network":
        pytest.skip("step 3 replaced the setup stage's Deployment")
    return server_deployment(objects(MA))


def test_server_pod_keeps_its_hardening_on_the_pod_network():
    dep = setup_stage_deployment()
    spec = dep["spec"]["template"]["spec"]
    assert dep["spec"]["replicas"] == 1
    assert dep["spec"]["strategy"]["type"] == "Recreate"
    assert dep["spec"]["template"]["metadata"]["labels"] == SERVER_LABEL
    assert "hostNetwork" not in spec
    assert spec.get("dnsPolicy", "ClusterFirst") == "ClusterFirst"
    assert spec["automountServiceAccountToken"] is False
    assert spec["enableServiceLinks"] is False
    psc = spec["securityContext"]
    assert psc["runAsNonRoot"] is True
    assert (psc["runAsUser"], psc["runAsGroup"], psc["fsGroup"]) == (1000, 1000, 1000)
    assert psc["seccompProfile"] == {"type": "RuntimeDefault"}
    for c in containers(spec):
        assert c["image"] == IMAGE
        assert c["securityContext"] == {"allowPrivilegeEscalation": False,
                                        "capabilities": {"drop": ["ALL"]}}
    claims = [v["persistentVolumeClaim"]["claimName"] for v in spec["volumes"]
              if "persistentVolumeClaim" in v]
    assert claims == ["music-assistant-data"]


def test_volume_is_kept_as_it_was():
    pvc = one(objects(MA), "PersistentVolumeClaim", "music-assistant-data")
    assert pvc["metadata"]["namespace"] == NAMESPACE
    assert pvc["spec"]["accessModes"] == ["ReadWriteOnce"]
    assert pvc["spec"]["storageClassName"] == "ceph-block"
    assert pvc["spec"]["resources"]["requests"]["storage"] == "10Gi"


def test_helper_stays_on_the_pod_network():
    pot = one(objects(MA), "Deployment", "pot-provider")
    spec = pot["spec"]["template"]["spec"]
    assert not spec.get("hostNetwork")
    assert baseline_violations(pot["spec"]["template"]["metadata"], spec) == []


POT_NODE_SOURCES = frozenset({
    "10.42.0.0/32", "10.42.0.1/32",  # node02: flannel.1, cni0
    "10.42.1.0/32", "10.42.1.1/32",  # node03
    "10.42.2.0/32", "10.42.2.1/32",  # node04
})


def test_helper_runs_and_admits_only_the_node_addresses():
    # The PO token helper runs once the YouTube Music source is set up. Its
    # HTTP endpoint has no authentication, and the server that calls it is on
    # the host network, so the single ingress policy admits port 4416 only,
    # and only from the addresses the server's requests arrive under: the
    # flannel.1 (.0) and cni0 (.1) address of each node it can run on. Pod
    # addresses (from .2 up in those blocks) are not in the list.
    objs = objects(MA)
    pot = one(objs, "Deployment", "pot-provider")
    assert pot["spec"]["replicas"] == 1
    labels = pot["spec"]["template"]["metadata"]["labels"]
    assert labels == {"app.kubernetes.io/name": "pot-provider"}
    assert one(objs, "Service", "pot-provider")["spec"]["selector"] == labels
    assert not [o for _, o in objs if o["kind"] == "NetworkPolicy"
                and o["metadata"]["name"] == "pot-provider-no-ingress"]
    admitting = [o for _, o in objs if o["kind"] == "NetworkPolicy"
                 and o["spec"].get("ingress")]
    policy = one(objs, "NetworkPolicy", "pot-provider-from-server")
    assert admitting == [policy]
    assert policy["metadata"]["namespace"] == NAMESPACE
    assert policy["spec"]["podSelector"] == {"matchLabels": labels}
    assert policy["spec"]["policyTypes"] == ["Ingress"]
    (rule,) = policy["spec"]["ingress"]
    assert rule["ports"] == [{"protocol": "TCP", "port": 4416}]
    assert len(rule["from"]) == len(POT_NODE_SOURCES)
    assert all(set(b) == {"ipBlock"} and set(b["ipBlock"]) == {"cidr"}
               for b in rule["from"])
    assert {b["ipBlock"]["cidr"] for b in rule["from"]} == POT_NODE_SOURCES
    # no activation step starts, exposes or reopens it: each step's root keeps it stopped
    for step in STEP_DIRS:
        for name, obj in objects(step_tree(ROOT, step)):
            assert name != "pot-provider.yaml", step
            assert "pot-provider" not in obj["metadata"]["name"], step
            assert obj["kind"] != "NetworkPolicy", step
    assert "pot-provider" not in (ACT / STEP_DIRS["host-network"] / "REMOVE").read_text()


def test_docs_describe_the_started_helper_and_its_rule():
    act = section(ACT_README.read_text(), "The PO token helper")
    for needed in ("replicas: 1", "pot-provider-from-server", "10.42.2.1",
                   "10.42.2.0", "4416"):
        assert needed in act, needed
    svc = README.read_text()
    assert "`pot-provider-...` pod `1/1 Running`" in svc
    assert "The PO token helper" in section(svc, "Setup, in this order")
    assert "replicas: 1" in svc and "pot-provider-from-server" in svc
    assert "cluster-only" not in ADR.read_text()


def guard_volume_ok(spec: dict) -> None:
    (vol,) = [v for v in spec["volumes"] if v["name"] == "guard"]
    cm = vol["configMap"]
    assert cm["name"] == GUARD_CM
    assert cm["defaultMode"] == 0o444
    assert cm["items"] == [{"key": "guard.py", "path": "guard.py"},
                           {"key": "mass", "path": "bin/mass", "mode": 0o555}]


def guarded_launch_ok(dep: dict, stage: str) -> None:
    """The image's own entrypoint runs, and its `mass` is the guard's wrapper."""
    spec = dep["spec"]["template"]["spec"]
    server = server_container(dep)
    # tini and entrypoint.sh as the image has them: no command or args of ours
    assert "command" not in server and "args" not in server
    env = env_of(server)
    assert env["PATH"] == GUARDED_PATH
    assert env["MA_GUARD_STAGE"] == stage
    # the guard's test overrides never reach a pod
    assert {k for k in env if k.startswith("MA_GUARD_")} == {"MA_GUARD_STAGE"}
    assert "SUPERVISOR_TOKEN" not in env
    mounts = {m["mountPath"]: m for m in server["volumeMounts"]}
    assert mounts["/guard"]["name"] == "guard" and mounts["/guard"]["readOnly"] is True
    assert mounts["/data"]["name"] == "data"
    # no init container: the guard runs at every start of the server process
    assert "initContainers" not in spec
    guard_volume_ok(spec)


def test_setup_stage_launches_the_server_through_the_guard():
    guarded_launch_ok(setup_stage_deployment(), "setup")


def test_setup_stage_probes_run_the_guard_inside_the_pod():
    """kubelet's HTTP probes dial the pod IP, which a loopback server never answers."""
    server = server_container(setup_stage_deployment())
    for probe in ("startupProbe", "readinessProbe", "livenessProbe"):
        p = server[probe]
        assert set(p) & {"httpGet", "tcpSocket", "grpc"} == set(), probe
        assert p["exec"]["command"] == ["python", "/guard/guard.py", "probe"], probe
    http_port = {p["name"]: p["containerPort"] for p in server["ports"]}["http"]
    assert http_port == 8095


# --- The guard: setup pinned to loopback, open only with an admin -------------------------

GUARD_CM = "music-assistant-guard"
LOOPBACK = "127.0.0.1"
# The keys Music Assistant 2.11.1 writes for a new installation
# (music_assistant/controllers/config/controller.py:343-358, constants.py:129-146).
NEW_INSTALL_CONSTANTS = {
    "CONF_PLAYER_SPLIT_SESSION_ONLY": "player_split_session_only",
    "CONF_PLAYER_SPLIT_TREE": "player_split_tree",
    "CONF_AIRPLAY_SYNC_ADJUST_SIGN_MIGRATED": "airplay_sync_adjust_sign_migrated",
    "CONF_SENDSPIN_ONE_OUTPUT_MIGRATED": "sendspin_one_output_migrated",
    "CONF_CAST_SENDSPIN_STATIC_DELAYS_MIGRATED": "cast_sendspin_static_delays_migrated",
    "CONF_SMART_FADES_BELOW_RECOMMENDED_MIGRATED": "smart_fades_below_recommended_migrated",
    "CONF_LOCAL_FILES_ALBUM_ARTIST_MIGRATED": "local_files_album_artist_migrated",
    "CONF_LOCAL_FILES_FILE_NAMES_MIGRATED": "local_files_file_names_migrated",
    "CONF_LOCAL_FILES_FOLDER_NAMES_MIGRATED": "local_files_folder_names_migrated",
}
# A stand-in for the server's modules with 2.11.1's names. Its Webserver.setup
# does what music_assistant/helpers/webserver.py:136-155 does: a failed bind
# on the configured address is retried on all interfaces.
STUB = {
    "music_assistant/__init__.py": "",
    "music_assistant/constants.py": "".join(
        f"{k} = {v!r}\n" for k, v in NEW_INSTALL_CONSTANTS.items()) + (
        'CONF_BIND_IP = "bind_ip"\nCONF_BIND_PORT = "bind_port"\n'
        'WILDCARD_BIND_IPS = ("0.0.0.0", "::")\n'),
    "music_assistant/controllers/__init__.py": "",
    "music_assistant/controllers/config/__init__.py": "",
    "music_assistant/controllers/config/player_split.py": (
        "from music_assistant.constants import CONF_PLAYER_SPLIT_SESSION_ONLY, CONF_PLAYER_SPLIT_TREE\n"
        "def mark_player_split_done(data):\n"
        "    data[CONF_PLAYER_SPLIT_SESSION_ONLY] = True\n"
        "    data[CONF_PLAYER_SPLIT_TREE] = True\n"),
    "music_assistant/controllers/webserver/__init__.py": "",
    "music_assistant/controllers/webserver/controller.py":
        "from music_assistant.helpers.webserver import Webserver\n",
    "music_assistant/helpers/__init__.py": "",
    "music_assistant/helpers/webserver.py": '''
import asyncio
from music_assistant.constants import WILDCARD_BIND_IPS


class Webserver:
    def __init__(self, logger=None, enable_dynamic_routes=False):
        self.servers = []

    async def setup(self, bind_ip, bind_port, base_url=None, static_routes=None,
                    static_content=None, ingress_tcp_site_params=None, app_state=None,
                    ssl_context=None, response_prepare_hooks=None):
        loop = asyncio.get_running_loop()
        host = None if bind_ip in WILDCARD_BIND_IPS else bind_ip
        try:
            self.servers.append(await loop.create_server(asyncio.Protocol, host, bind_port))
        except OSError:
            if host is None:
                raise
            print(f"Could not bind to {host}, will start on all interfaces as fallback!",
                  flush=True)
            self.servers.append(await loop.create_server(asyncio.Protocol, None, bind_port))
        if ingress_tcp_site_params:
            self.servers.append(await loop.create_server(asyncio.Protocol,
                                                         *ingress_tcp_site_params))

    async def close(self):
        for s in self.servers:
            s.close()
''',
    "music_assistant/__main__.py": '''
import argparse, asyncio, json, os, sys


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir")
    parser.add_argument("--cache-dir")
    args = parser.parse_args()
    with open(os.path.join(args.data_dir, "settings.json")) as f:
        values = json.load(f)["core"]["webserver"]["values"]
    # What the server binds when it does not use settings.json as the guard
    # left it: its defaults, or settings.json.backup.
    values = {**values, **json.loads(os.environ.get("STUB_BIND") or "{}")}
    print(f"stub: argv {sys.argv}", flush=True)
    if os.environ.get("STUB_DRY"):
        print(f"stub: would bind {values['bind_ip']}:{values['bind_port']}", flush=True)
        return
    from music_assistant.controllers.webserver import controller

    async def run():
        server = controller.Webserver(None, enable_dynamic_routes=True)
        await server.setup(bind_ip=values["bind_ip"], bind_port=values["bind_port"],
                           ingress_tcp_site_params=values.get("ingress"))
        print(f"stub: serving {values['bind_ip']}:{values['bind_port']}", flush=True)
        await server.close()

    asyncio.run(run())
''',
    "music_assistant-2.11.1.dist-info/METADATA":
        "Metadata-Version: 2.1\nName: music_assistant\nVersion: 2.11.1\n",
}
BUILD_INFO = {"version": "2.11.1", "revision": VERIFIED_REVISION, "wheel_sha256": "x"}
ENTRYPOINT_SH = ('#!/bin/sh\nfor path in /usr/lib/*/libjemalloc.so.2; do\n'
                 '    [ -f "$path" ] && export LD_PRELOAD="$path" && break\ndone\n'
                 'exec mass "$@"\n')


def guard_configmap(directory: Path = MA) -> dict:
    return one(objects(directory), "ConfigMap", GUARD_CM)["data"]


def guard_source() -> str:
    return guard_configmap()["guard.py"]


def free_port() -> int:
    with socket.socket() as s:
        s.bind((LOOPBACK, 0))
        return s.getsockname()[1]


@pytest.fixture
def guard(tmp_path):
    script = tmp_path / "guard.py"
    script.write_text(guard_source())
    data = tmp_path / "data"
    data.mkdir()
    stub = tmp_path / "stub"
    for rel, text in STUB.items():
        (stub / rel).parent.mkdir(parents=True, exist_ok=True)
        (stub / rel).write_text(text)
    image = tmp_path / "image"
    (image / "app").mkdir(parents=True)
    (image / "app/build_info.json").write_text(json.dumps(BUILD_INFO))
    (image / "usr/local/bin").mkdir(parents=True)
    (image / "usr/local/bin/entrypoint.sh").write_text(ENTRYPOINT_SH)
    port = free_port()
    launch = ["--data-dir", str(data), "--cache-dir", str(data / ".cache")]

    def run(*args, env=None, with_stub=True, source=None):
        path = script
        if source is not None:
            path = tmp_path / "guard-other.py"
            path.write_text(source)
        full = {"PATH": os.environ.get("PATH", ""), "MA_GUARD_DATA_DIR": str(data),
                "MA_GUARD_IMAGE_ROOT": str(image), "MA_GUARD_PORT": str(port)}
        if with_stub:
            full["PYTHONPATH"] = str(stub)
        full.update(env or {})
        return subprocess.run([sys.executable, "-B", str(path), *args], env=full,
                              capture_output=True, text=True, timeout=60)

    def serve(stage, env=None, **kw):
        return run("serve", *launch, env={"MA_GUARD_STAGE": stage, **(env or {})}, **kw)

    return SimpleNamespace(run=run, serve=serve, data=data, tmp=tmp_path, stub=stub,
                           image=image, port=port, script=script,
                           settings=data / "settings.json")


def web_values(settings: Path) -> dict:
    return json.loads(settings.read_text())["core"]["webserver"]["values"]


def test_seed_pins_a_new_install_to_loopback_and_8095(guard):
    r = guard.run("seed")
    assert r.returncode == 0, r.stderr
    data = json.loads(guard.settings.read_text())
    assert data["core"]["webserver"]["domain"] == "webserver"
    assert data["core"]["webserver"]["values"] == {"bind_ip": LOOPBACK, "bind_port": guard.port}
    # a new install, as the server itself would have written it
    for key in NEW_INSTALL_CONSTANTS.values():
        assert data[key] is True, key


def test_seed_repins_an_existing_install_and_keeps_the_rest(guard):
    before = {
        "server_id": "abc", "providers": {"x": {"domain": "x"}},
        "core": {"webserver": {"domain": "webserver",
                               "values": {"bind_ip": "0.0.0.0", "bind_port": 9000}},
                 "streams": {"domain": "streams", "values": {"bind_ip": "0.0.0.0"}}},
    }
    guard.settings.write_text(json.dumps(before))
    r = guard.run("seed")
    assert r.returncode == 0, r.stderr
    after = json.loads(guard.settings.read_text())
    assert web_values(guard.settings) == {"bind_ip": LOOPBACK, "bind_port": guard.port}
    after["core"]["webserver"]["values"] = before["core"]["webserver"]["values"]
    assert after == before
    assert not list(guard.data.glob("*.guard-tmp"))


@pytest.mark.parametrize("content", ["{not json", "[]", '{"core": []}',
                                     '{"core": {"webserver": "x"}}',
                                     '{"core": {"webserver": {"values": []}}}'])
def test_seed_refuses_settings_it_cannot_read(guard, content):
    guard.settings.write_text(content)
    r = guard.run("seed")
    assert r.returncode != 0
    assert guard.settings.read_text() == content


def test_seed_refuses_when_only_the_backup_exists(guard):
    # The server would start from settings.json.backup, whatever it binds.
    backup = guard.data / "settings.json.backup"
    backup.write_text('{"core": {"webserver": {"values": {"bind_ip": "0.0.0.0"}}}}')
    r = guard.run("seed")
    assert r.returncode != 0
    assert not guard.settings.exists()


def test_seed_fails_closed_without_the_servers_modules(guard):
    r = guard.run("seed", with_stub=False)
    assert r.returncode != 0
    assert not guard.settings.exists()


def test_unknown_or_missing_command_fails(guard):
    assert guard.run().returncode != 0
    assert guard.run("open-sesame").returncode != 0
    assert guard.run("release").returncode != 0


# serve: what the image's entrypoint starts as `mass`, at every start

def test_serve_setup_pins_and_starts_the_server_on_loopback(guard):
    guard.settings.write_text(json.dumps({"core": {"webserver": {
        "domain": "webserver", "values": {"bind_ip": "0.0.0.0", "bind_port": 9000}}}}))
    r = guard.serve("setup")
    assert r.returncode == 0, r.stderr
    assert f"guard: armed: web server held to {LOOPBACK}:{guard.port}" in r.stdout
    assert f"stub: serving {LOOPBACK}:{guard.port}" in r.stdout
    # the server sees the image's own arguments, as `mass`
    assert f"stub: argv ['mass', '--data-dir', '{guard.data}'" in r.stdout
    assert web_values(guard.settings) == {"bind_ip": LOOPBACK, "bind_port": guard.port}


def test_serve_setup_stops_the_servers_own_fallback_to_all_interfaces(guard):
    # Something already holds loopback:port, so the server's bind there fails and
    # it retries on all interfaces (helpers/webserver.py:136-155). The guard must
    # stop the process at that bind, before anything listens.
    with socket.socket() as blocker:
        blocker.bind((LOOPBACK, guard.port))
        blocker.listen()
        r = guard.serve("setup")
    assert r.returncode == 70, (r.stdout, r.stderr)
    assert "will start on all interfaces as fallback" in r.stdout
    assert "guard: refused" in r.stderr and "listener on" in r.stderr
    assert "stub: serving" not in r.stdout


@pytest.mark.parametrize("bind", [
    {"bind_ip": "0.0.0.0"}, {"bind_ip": "::"}, {"bind_ip": "::1"}, {"bind_ip": "10.10.42.10"},
    {"bind_ip": "localhost"}, {"bind_port": 9000}, {"ingress": ["127.0.0.1", 8094]}])
def test_serve_setup_refuses_any_other_web_bind_the_server_asks_for(guard, bind):
    # As if the server read its defaults or settings.json.backup instead of the
    # pinned file: the guard refuses before the bind, not after.
    r = guard.serve("setup", env={"STUB_BIND": json.dumps(bind)})
    assert r.returncode == 70, (r.stdout, r.stderr)
    assert "guard: refused" in r.stderr
    assert "stub: serving" not in r.stdout


def test_serve_setup_refuses_the_home_assistant_add_on_mode(guard):
    r = guard.serve("setup", env={"SUPERVISOR_TOKEN": "x"})
    assert r.returncode != 0
    assert "stub:" not in r.stdout


@pytest.mark.parametrize("stage", [None, "", "bogus", "SETUP"])
def test_serve_refuses_without_a_known_stage(guard, stage):
    env = {} if stage is None else {"MA_GUARD_STAGE": stage}
    r = guard.run("serve", "--data-dir", str(guard.data), "--cache-dir",
                  str(guard.data / ".cache"), env=env)
    assert r.returncode != 0
    assert "stub:" not in r.stdout
    assert not guard.settings.exists()


def test_serve_refuses_arguments_other_than_the_images(guard):
    r = guard.run("serve", "--data-dir", str(guard.tmp / "elsewhere"),
                  env={"MA_GUARD_STAGE": "setup"})
    assert r.returncode != 0
    assert "stub:" not in r.stdout


@pytest.mark.parametrize("break_it", ["revision", "version", "metadata", "entrypoint",
                                      "controller", "signature", "keys"])
def test_serve_refuses_a_server_it_was_not_verified_against(guard, break_it):
    if break_it == "revision":
        (guard.image / "app/build_info.json").write_text(
            json.dumps({**BUILD_INFO, "revision": "0" * 40}))
    elif break_it == "version":
        (guard.image / "app/build_info.json").write_text(
            json.dumps({**BUILD_INFO, "version": "2.12.0"}))
    elif break_it == "metadata":
        meta = guard.stub / "music_assistant-2.11.1.dist-info/METADATA"
        meta.write_text(meta.read_text().replace("2.11.1", "2.11.2"))
    elif break_it == "entrypoint":
        (guard.image / "usr/local/bin/entrypoint.sh").write_text(
            ENTRYPOINT_SH.replace("exec mass", "exec /app/venv/bin/mass"))
    elif break_it == "controller":
        (guard.stub / "music_assistant/controllers/webserver/controller.py").write_text(
            "class Webserver:\n    pass\n")
    elif break_it == "signature":
        ws = guard.stub / "music_assistant/helpers/webserver.py"
        ws.write_text(ws.read_text().replace("bind_ip, bind_port,", "host, port,"))
    elif break_it == "keys":
        c = guard.stub / "music_assistant/constants.py"
        c.write_text(c.read_text().replace('"bind_ip"', '"listen_ip"'))
    for stage in ("setup", "open"):
        r = guard.serve(stage, env={"STUB_DRY": "1"})
        assert r.returncode != 0, (stage, r.stdout)
        assert "stub:" not in r.stdout
    assert guard.run("contract").returncode != 0


def test_contract_passes_on_the_verified_names(guard):
    r = guard.run("contract")
    assert r.returncode == 0, r.stderr
    assert "guard: contract ok" in r.stdout


# The users table exactly as Music Assistant 2.11.1 creates it
# (controllers/webserver/auth.py:2124-2136).
USERS_DDL = """
CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, role TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, display_name TEXT,
    avatar_url TEXT, preferences json NOT NULL DEFAULT '{}',
    player_filter json NOT NULL DEFAULT '[]', provider_filter json NOT NULL DEFAULT '[]')
"""


def auth_db(data: Path, users: list[tuple[str, str, int]]) -> None:
    con = sqlite3.connect(data / "auth.db")
    con.execute(USERS_DDL)
    con.executemany(
        "INSERT INTO users (user_id, username, role, enabled, created_at) VALUES (?, ?, ?, ?, ?)",
        [(f"id-{i}", u, r, e, "2026-01-01T00:00:00+00:00") for i, (u, r, e) in enumerate(users)])
    con.commit()
    con.close()


def settings_pinned(guard) -> dict:
    data = {"server_id": "abc", "core": {"webserver": {
        "domain": "webserver", "values": {"bind_ip": LOOPBACK, "bind_port": guard.port}}}}
    guard.settings.write_text(json.dumps(data))
    return data


def test_serve_open_starts_on_all_interfaces_once_an_admin_exists(guard):
    before = settings_pinned(guard)
    auth_db(guard.data, [("homeassistant_system", "service", 1), ("owner", "admin", 1)])
    r = guard.serve("open", env={"STUB_DRY": "1"})
    assert r.returncode == 0, r.stderr
    assert f"stub: would bind 0.0.0.0:{guard.port}" in r.stdout
    after = json.loads(guard.settings.read_text())
    after["core"]["webserver"]["values"]["bind_ip"] = LOOPBACK
    assert after == before


@pytest.mark.parametrize("users", [
    [],
    [("homeassistant_system", "service", 1)],
    [("homeassistant_system", "admin", 1)],
    [("owner", "admin", 0)],
    [("guest", "user", 1), ("svc", "service", 1)],
])
def test_serve_open_refuses_without_an_enabled_admin(guard, users):
    settings_pinned(guard)
    auth_db(guard.data, users)
    r = guard.serve("open", env={"STUB_DRY": "1"})
    assert r.returncode != 0
    assert "stub:" not in r.stdout
    assert web_values(guard.settings)["bind_ip"] == LOOPBACK


def test_serve_open_rechecks_at_every_start_and_refuses_a_lost_database(guard):
    settings_pinned(guard)
    auth_db(guard.data, [("owner", "admin", 1)])
    assert guard.serve("open", env={"STUB_DRY": "1"}).returncode == 0
    # Same pod, next start of the container: the database is gone. The server
    # would make a new one and offer its setup page again (auth.py:171-189).
    (guard.data / "auth.db").unlink()
    r = guard.serve("open", env={"STUB_DRY": "1"})
    assert r.returncode != 0
    assert "stub:" not in r.stdout
    assert not (guard.data / "auth.db").exists()


def test_serve_open_refuses_a_database_without_users_table(guard):
    settings_pinned(guard)
    sqlite3.connect(guard.data / "auth.db").close()
    assert guard.serve("open", env={"STUB_DRY": "1"}).returncode != 0


@pytest.mark.parametrize("content", [None, "{not json", "[]"])
def test_serve_open_refuses_settings_it_cannot_read(guard, content):
    auth_db(guard.data, [("owner", "admin", 1)])
    if content is not None:
        guard.settings.write_text(content)
    r = guard.serve("open", env={"STUB_DRY": "1"})
    assert r.returncode != 0
    if content is None:
        assert not guard.settings.exists()
    else:
        assert guard.settings.read_text() == content


def test_wrapper_hands_the_images_arguments_to_the_guard():
    cm = guard_configmap()
    assert set(cm) == {"guard.py", "mass"}
    lines = [l for l in cm["mass"].splitlines() if l and not l.startswith("#")]
    assert cm["mass"].startswith("#!/bin/sh\n")
    assert lines == ['exec /app/venv/bin/python /guard/guard.py serve "$@"']


def test_guard_is_verified_for_the_pinned_image():
    src = guard_source()
    assert f'VERIFIED_IMAGE = "{IMAGE}"' in src
    assert f'VERIFIED_REVISION = "{VERIFIED_REVISION}"' in src
    assert 'PORT = int(os.environ.get("MA_GUARD_PORT", "8095"))' in src


# probe: the setup stage's startup, readiness and liveness probe

class _Info(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        code = 200 if self.path == "/info" else 404
        self.send_response(code)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


@pytest.fixture
def info_server():
    srv = http.server.HTTPServer((LOOPBACK, 0), _Info)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def fake_proc(tmp: Path, tcp: list[str], tcp6: list[str], cmdlines: list[list[str]]) -> Path:
    proc = tmp / "proc"
    (proc / "net").mkdir(parents=True, exist_ok=True)
    head = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid\n"
    for name, lines in (("tcp", tcp), ("tcp6", tcp6)):
        (proc / "net" / name).write_text(
            head + "".join(f"   {i}: {line}\n" for i, line in enumerate(lines)))
    for pid, argv in enumerate(cmdlines, start=7):
        (proc / str(pid)).mkdir(exist_ok=True)
        (proc / str(pid) / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")
    return proc


def entry(addr_hex: str, port: int, state: str = "0A") -> str:
    return f"{addr_hex}:{port:04X} 00000000:0000 {state} 00000000:00000000 00:00000000 00000000  1000"


V4_LOOPBACK = "0100007F"
V4_ANY = "00000000"
V4_POD = "0A2A0A0A"  # 10.10.42.10
V6_ANY = "0" * 32
V6_LOOPBACK = "00000000000000000000000001000000"


def served(guard) -> list[str]:
    return ["/app/venv/bin/python", "-B", str(guard.script), "serve", "--data-dir", "/data"]


@pytest.mark.parametrize("tcp,tcp6,ok", [
    ([("lo", "0A")], [], True),
    ([("lo", "0A"), ("pod", "06")], [], True),        # a TIME_WAIT is not a listener
    ([], [("lo6", "0A")], True),
    ([("any", "0A")], [], False),
    ([("pod", "0A")], [], False),
    ([("lo", "0A")], [("any6", "0A")], False),
    ([], [], False),                                   # nothing listens: not ready
])
def test_probe_accepts_only_a_loopback_listener(guard, info_server, tcp, tcp6, ok):
    addrs = {"lo": V4_LOOPBACK, "any": V4_ANY, "pod": V4_POD, "lo6": V6_LOOPBACK, "any6": V6_ANY}
    proc = fake_proc(guard.tmp, [entry(addrs[a], info_server, s) for a, s in tcp],
                     [entry(addrs[a], info_server, s) for a, s in tcp6], [served(guard)])
    r = guard.run("probe", env={"MA_GUARD_PROC": str(proc), "MA_GUARD_PORT": str(info_server)})
    assert (r.returncode == 0) is ok, r.stderr


def test_probe_fails_when_the_server_runs_without_the_guard(guard, info_server):
    # e.g. an image whose entrypoint stopped starting `mass` from PATH
    proc = fake_proc(guard.tmp, [entry(V4_LOOPBACK, info_server)], [],
                     [["/app/venv/bin/python", "/app/venv/bin/mass", "--data-dir", "/data"]])
    r = guard.run("probe", env={"MA_GUARD_PROC": str(proc), "MA_GUARD_PORT": str(info_server)})
    assert r.returncode != 0
    assert "guard" in r.stderr


def test_probe_fails_when_the_server_does_not_answer(guard):
    port = free_port()
    proc = fake_proc(guard.tmp, [entry(V4_LOOPBACK, port)], [], [served(guard)])
    r = guard.run("probe", env={"MA_GUARD_PROC": str(proc), "MA_GUARD_PORT": str(port)})
    assert r.returncode != 0


# --- Backup: prerequisites staged, the target enrolled only by its patch -------------------

BACKUP = LAB / "backup"
# Existence only: the encrypted file is the owner's and is never opened here.
RESTIC_SECRET_FILE = BACKUP / "restic-repo-music-assistant.sops.yaml"
NAS = "192.168.68.105/32"


def test_backup_prerequisites_are_staged():
    bindings = [d for d in load(BACKUP / "rbac.yaml")
                if d["kind"] == "RoleBinding" and d["metadata"]["namespace"] == NAMESPACE]
    assert len(bindings) == 1
    (rb,) = bindings
    assert rb["metadata"]["name"] == "backup-driver"
    assert rb["roleRef"] == {"apiGroup": "rbac.authorization.k8s.io",
                             "kind": "ClusterRole", "name": "backup-driver"}
    assert rb["subjects"] == [{"kind": "ServiceAccount", "name": "backup-driver",
                               "namespace": "backup"}]
    assert RESTIC_SECRET_FILE.is_file()
    one(objects(MA), "PersistentVolumeClaim", "music-assistant-data")


def restic_pod(nonroot: bool) -> tuple[dict, dict]:
    """The restic Job's pod as driver-script.yaml:247-296 writes it."""
    psc = {"runAsUser": 0}
    csc = {}
    if nonroot:
        psc = {"runAsNonRoot": True, "runAsUser": 1000, "runAsGroup": 1000,
               "seccompProfile": {"type": "RuntimeDefault"}}
        csc = {"securityContext": {"allowPrivilegeEscalation": False,
                                   "capabilities": {"drop": ["ALL"]}}}
    meta = {"labels": {"app.kubernetes.io/name": "restic-backup",
                       "app.kubernetes.io/part-of": "backup"}}
    spec = {"restartPolicy": "Never", "securityContext": psc,
            "containers": [{"name": "restic", "image": "restic/restic", **csc}],
            "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "x"}}]}
    return meta, spec


def test_restic_worker_is_admitted_as_root_or_as_uid_1000():
    script = (BACKUP / "driver-script.yaml").read_text()
    assert 'podsec="        runAsUser: 0"' in script
    for word in ("privileged", "hostNetwork", "hostPath", "hostPID", "hostIPC"):
        assert word not in script, word
    assert NAMESPACE not in backup_env()["RESTIC_NONROOT_NAMESPACES"].split()
    assert backup_env()["RESTIC_NONROOT_UID"] == "1000"
    for nonroot in (False, True):
        assert baseline_violations(*restic_pod(nonroot)) == []


def test_restic_worker_keeps_its_network_paths():
    objs = objects(MA)
    nonas = one(objs, "NetworkPolicy", "no-nas")
    assert nonas["spec"]["podSelector"] == {}
    assert nonas["spec"]["policyTypes"] == ["Egress"]
    (rule,) = nonas["spec"]["egress"]
    assert {"ipBlock": {"cidr": "0.0.0.0/0", "except": [NAS]}} in rule["to"]
    labels = restic_pod(False)[0]["labels"]
    for _, np in objs:
        if np["kind"] == "NetworkPolicy" and np["metadata"]["name"] == "setup-no-ingress":
            selected = np["spec"]["podSelector"]["matchLabels"]
            assert not all(labels.get(k) == v for k, v in selected.items())


def test_backup_readme_says_staged_until_the_patch_lists_it():
    text = (BACKUP / "README.md").read_text()
    row = f"| 32 | `{TARGET}` |"
    if backup_state(ROOT) == "staged":
        assert row not in text
        staged = [p for p in text.split("\n\n") if TARGET in p]
        assert staged and all("staged" in p.lower() for p in staged), staged
    else:
        assert row in text


def test_backup_enrolment_patch_only_enrols():
    patch = ACT / "backup/backup-target.patch"
    added = sorted(l[1:] for l in patch.read_text().splitlines()
                   if l.startswith("+") and not l.startswith("+++"))
    assert added == sorted([
        f"                    {TARGET}",
        f"| 32 | `{TARGET}` | Music Assistant's library, accounts "
        "and tokens, and play history; caches can be fetched again |"])


# --- Activation files: staged outside the Flux root ----------------------------------------

STEP1 = step_tree(ROOT, "admission")
STEP2 = step_tree(ROOT, "pod-security")
STEP3 = step_tree(ROOT, "host-network")
VERIFY = ACT / "verify/pods"
POLICY = "music-assistant-pod-security"
RS_CONTROLLER = "system:serviceaccount:kube-system:replicaset-controller"


def test_activation_is_outside_flux():
    sync = load(LAB / "flux-system/gotk-sync.yaml")
    paths = [d["spec"]["path"] for d in sync if d["kind"] == "Kustomization"]
    assert paths == ["./clusters/lab"]
    assert not str(ACT_REL).startswith("clusters/")


def test_admission_policy_is_scoped_and_fails_closed():
    objs = objects(STEP1)
    vap = one(objs, "ValidatingAdmissionPolicy", POLICY)
    binding = one(objs, "ValidatingAdmissionPolicyBinding", POLICY)
    only_here = {"matchLabels": {"kubernetes.io/metadata.name": NAMESPACE}}
    assert vap["spec"]["failurePolicy"] == "Fail"
    assert vap["spec"]["matchConstraints"]["namespaceSelector"] == only_here
    assert binding["spec"]["matchResources"]["namespaceSelector"] == only_here
    assert binding["spec"]["policyName"] == POLICY
    assert binding["spec"]["validationActions"] == ["Deny"]
    rules = vap["spec"]["matchConstraints"]["resourceRules"]
    assert {(tuple(r["resources"]), tuple(r["operations"])) for r in rules} == {
        (("pods",), ("CREATE",)), (("pods/ephemeralcontainers",), ("UPDATE",))}
    assert [o["kind"] for _, o in objs] == ["ValidatingAdmissionPolicy",
                                             "ValidatingAdmissionPolicyBinding"]
    for v in vap["spec"]["validations"]:
        assert v["message"].startswith("music-assistant: "), v["message"]


def policy_text() -> tuple[str, dict[str, str]]:
    vap = one(objects(STEP1), "ValidatingAdmissionPolicy", POLICY)
    variables = {v["name"]: v["expression"] for v in vap["spec"]["variables"]}
    text = " ".join(v["expression"] for v in vap["spec"]["validations"])
    return text + " " + " ".join(variables.values()), variables


def test_admission_policy_covers_the_baseline_checks_of_v0_36_4():
    text, _ = policy_text()
    for field in ("hostNetwork", "hostPID", "hostIPC", "privileged", "capabilities.add",
                  "hostPath", "hostPort", "procMount", "seccompProfile", "appArmorProfile",
                  APPARMOR_ANNOTATION, "seLinuxOptions", "sysctls", "hostProcess"):
        assert field in text, field
    for cap in BASELINE_CAPS:
        assert f"'{cap}'" in text, cap
    for sysctl in BASELINE_SYSCTLS:
        assert f"'{sysctl}'" in text, sysctl
    # check_hostProbesAndhostLifecycle.go (baseline from 1.34): every probe and
    # lifecycle handler, of containers and of ephemeral containers alike
    for handler in ("livenessProbe", "readinessProbe", "startupProbe", "lifecycle.postStart",
                    "lifecycle.preStop"):
        assert text.count(f".map(c, c.{handler})") == 2, handler
    for handlers in ("variables.probes.all(h,", "variables.lifecycleHandlers.all(h,"):
        assert handlers in text, handlers
    assert "h.httpGet.host == ''" in text and "h.tcpSocket.host == ''" in text
    # check_appArmorProfile.go: an allowlist, for the field and the old annotation
    assert "'runtime/default'" in text and "startsWith('localhost/')" in text
    assert "['RuntimeDefault', 'Localhost']" in text


def test_admission_exception_is_the_replicaset_controller_and_a_hardened_server():
    text, variables = policy_text()
    assert variables["isServerLabel"] == (
        "has(object.metadata.labels) && 'app.kubernetes.io/name' in object.metadata.labels"
        " && object.metadata.labels['app.kubernetes.io/name'] == 'music-assistant'")
    server = variables["isServer"]
    assert f"request.userInfo.username == '{RS_CONTROLLER}'" in server
    # k3s v1.36.4+k3s1 runs the controller manager with
    # use-service-account-credentials (pkg/daemons/control/server.go:125), so no
    # shared controller-manager identity is accepted, and nothing rests on
    # ownerReferences.
    assert "kube-controller-manager" not in text and "ownerReferences" not in text
    # Containers, init and ephemeral containers are different object types to
    # the policy's type check: each list is made dyn before they are joined.
    assert "ephemeralContainers" not in variables["containers"]
    assert variables["containers"].count("map(c, dyn(c))") == 2
    assert "map(c, dyn(c))" in variables["ephemeralContainers"]
    hardened = variables["serverHardened"]
    for needle in ("runAsNonRoot == true", "runAsUser != 0", "c.securityContext.runAsNonRoot",
                   "c.securityContext.runAsUser", "allowPrivilegeEscalation == false",
                   "'ALL' in c.securityContext.capabilities.drop",
                   "automountServiceAccountToken == false",
                   "size(variables.ephemeralContainers) == 0"):
        assert needle in hardened, needle


def test_pod_security_moves_to_the_policy_only_in_this_namespace():
    (ns,) = load(STEP2 / "namespace.yaml")
    labels = ns["metadata"]["labels"]
    assert ns["metadata"]["name"] == NAMESPACE
    assert labels["pod-security.kubernetes.io/enforce"] == "privileged"
    assert labels["pod-security.kubernetes.io/warn"] == "baseline"
    assert labels["pod-security.kubernetes.io/audit"] == "baseline"
    assert sorted(p.name for p in STEP2.iterdir()) == ["STAGE", "namespace.yaml"]


def test_host_network_server_keeps_its_hardening():
    dep = one(objects(STEP3), "Deployment", "music-assistant")
    meta, spec = dep["spec"]["template"]["metadata"], dep["spec"]["template"]["spec"]
    assert dep["spec"]["selector"] == {"matchLabels": SERVER_LABEL}
    assert meta["labels"] == SERVER_LABEL
    assert spec["hostNetwork"] is True
    assert spec["dnsPolicy"] == "ClusterFirstWithHostNet"
    # baseline, except for the host network itself
    assert baseline_violations(meta, spec) == ["hostNetwork"]
    assert spec["automountServiceAccountToken"] is False
    psc = spec["securityContext"]
    assert psc["runAsNonRoot"] is True
    assert (psc["runAsUser"], psc["runAsGroup"], psc["fsGroup"]) == (1000, 1000, 1000)
    for c in containers(spec):
        assert c["image"] == IMAGE
        assert c["securityContext"] == {"allowPrivilegeEscalation": False,
                                        "capabilities": {"drop": ["ALL"]}}
    assert all({"persistentVolumeClaim", "emptyDir", "configMap"} & set(v) for v in spec["volumes"])
    claims = [v["persistentVolumeClaim"]["claimName"] for v in spec["volumes"]
              if "persistentVolumeClaim" in v]
    assert claims == ["music-assistant-data"]


def test_host_network_server_rechecks_the_admin_at_every_start():
    guarded_launch_ok(one(objects(STEP3), "Deployment", "music-assistant"), "open")


def test_host_network_server_declares_its_lan_ports():
    server = server_container(one(objects(STEP3), "Deployment", "music-assistant"))
    ports = {p["name"]: p["containerPort"] for p in server["ports"]}
    # web 8095, stream 8097 (streams/constants.py:385), Sendspin 8927
    # (providers/sendspin/constants.py:47), all Music Assistant 2.11.1 defaults
    assert ports == {"http": 8095, "stream": 8097, "sendspin": 8927}
    assert not any(p.get("hostPort") for p in server["ports"])


def test_step_3_routes_to_the_server_and_lifts_the_setup_lock():
    objs = objects(STEP3)
    svc = one(objs, "Service", "music-assistant")
    assert svc["spec"]["selector"] == SERVER_LABEL
    ing = one(objs, "Ingress", "music-assistant")
    (rule,) = ing["spec"]["rules"]
    assert rule["host"] == "music.lab.baakhoff.com"
    remove = (ACT / "step-3-host-network/REMOVE").read_text().split()
    assert remove == [str(MA_REL / "networkpolicy-setup-no-ingress.yaml")]
    for _, obj in objs:
        assert obj["metadata"].get("namespace") == NAMESPACE


def test_step_files_mirror_paths_in_the_flux_root():
    for step in STEP_DIRS.values():
        top = ACT / step
        assert {p.name for p in top.iterdir()} <= {"clusters", "REMOVE"}, step
        for f in (top / "clusters").rglob("*"):
            if f.is_file():
                assert (ROOT / f.relative_to(top)).parent == MA, f


# Test pods for the owner's server-side dry runs. "before-cutover" ones are
# admitted by baseline, so only the policy can refuse them: that refusal is
# the proof the policy is live before the namespace label moves.
VERIFY_PODS = {
    "allow-restic-root": [],
    "allow-restic-uid-1000": [],
    "allow-server-as-replicaset-controller": ["hostNetwork"],
    "deny-before-cutover-server-with-token": [],
    "deny-before-cutover-server-runs-as-root": [],
    "deny-server-not-hardened": None,
    "deny-server-container-runs-as-root": None,
    "deny-host-network-job-pod": None,
    "deny-privileged": None,
    "deny-host-path": None,
    "deny-added-capability": None,
    "deny-host-probe": None,
    "deny-apparmor-annotation": None,
}


@pytest.mark.parametrize("path", sorted(VERIFY.glob("*.yaml")), ids=lambda p: p.name)
def test_verify_pods_match_what_baseline_says(path):
    (pod,) = load(path)
    assert pod["kind"] == "Pod" and "namespace" not in pod["metadata"]
    assert pod["metadata"]["name"] == path.stem
    expected = VERIFY_PODS[path.stem]
    found = baseline_violations(pod["metadata"], pod["spec"])
    if expected is None:
        assert found, f"{path.stem}: baseline would admit it; name it deny-before-cutover-"
    else:
        assert found == expected
    if path.stem.startswith("deny-before-cutover-"):
        assert pod["metadata"]["labels"] == SERVER_LABEL


def test_verify_pods_cover_the_exception_and_its_limits():
    assert {p.stem for p in VERIFY.glob("*.yaml")} == set(VERIFY_PODS)


# --- Docs say what the files do ------------------------------------------------------------

README = MA / "README.md"
ACT_README = ACT / "README.md"
ADR = ROOT / "docs/decisions/0013-music-assistant-on-the-host-network.md"
NETWORK = ROOT / "docs/network.md"
PORT_FORWARD = "kubectl -n music-assistant port-forward deploy/music-assistant 8095:8095"


def section(text: str, heading: str) -> str:
    start = text.index(f"\n## {heading}")
    end = text.find("\n## ", start + 1)
    return text[start:end if end != -1 else None]


def test_readme_has_no_secret_recipe():
    for path in (README, ADR, NETWORK, ACT_README):
        text = path.read_text()
        for needle in ("sops -d", "sops --decrypt", "sops --encrypt", "restic-repo-vaultwarden"):
            assert needle not in text, f"{path.name}: {needle}"


def test_readme_first_admin_is_made_through_the_port_forward():
    text = README.read_text()
    login = section(text, "Login")
    assert PORT_FORWARD in login
    assert "http://localhost:8095" in login
    assert "127.0.0.1" in login
    assert "first visitor" not in text.lower()
    stages = section(text, "Stages")
    assert "`STAGE`" in stages and "activation/music-assistant/README.md" in stages


def test_readme_home_assistant_uses_the_url_the_browser_can_open():
    ha = [p for p in section(README.read_text(), "Setup, in this order").split("\n\n")
          if "Home Assistant" in p][0]
    assert "https://music.lab.baakhoff.com" in ha
    assert "music-assistant.music-assistant.svc.cluster.local" not in ha
    assert "/login" in ha


def test_docs_name_the_sendspin_port():
    for path in (README, ADR, NETWORK):
        text = path.read_text()
        for port in ("8095", "8097", "8927"):
            assert port in text, f"{path.name}: {port}"


def test_docs_describe_admission_and_the_restic_pods():
    adr = ADR.read_text()
    assert "ValidatingAdmissionPolicy" in adr
    assert "Pod Security `baseline`, not `restricted`" not in adr
    assert "restic" in adr and "no-nas" in adr
    assert "root" in adr and "restricted" in adr
    net = NETWORK.read_text()
    para = [p for p in net.split("\n\n") if "Music Assistant" in p]
    assert para and any("restic" in p for p in para)


def test_docs_do_not_claim_full_baseline_parity():
    for path in (README, ADR, ACT_README, STEP1 / "admission-policy.yaml"):
        text = path.read_text().lower()
        for claim in ("full baseline", "every baseline control", "all baseline controls",
                      "the baseline controls"):
            assert claim not in text, f"{path.name}: {claim}"


def test_backup_section_points_to_the_enrolment_steps():
    backup = section(README.read_text(), "Backup")
    state = backup_state(ROOT)
    other = {"staged": "enrolled", "enrolled": "staged"}[state]
    assert state in backup.lower() and other not in backup.lower()
    assert "activation/music-assistant/README.md" in backup


def test_backup_enrolment_waits_for_flux_admission_and_mounted_data():
    text = ACT_README.read_text()
    assert "flux get kustomizations" in section(text, "After each merge")
    enrol = section(text, "Backup enrolment")
    assert "flux get kustomizations" in enrol
    assert "verify/pods/allow-restic-" in enrol and "--dry-run=server" in enrol
    assert "exec deploy/music-assistant -c music-assistant -- ls /data" in enrol
    assert enrol.index("ls /data") < enrol.index("git apply")


def test_step_1_needs_the_policys_own_refusal_before_step_2():
    text = ACT_README.read_text()
    step1 = section(text, "Step 1")
    assert "observedGeneration" in step1
    assert "verify/pods/deny-before-cutover-" in step1
    assert "ValidatingAdmissionPolicy 'music-assistant-pod-security'" in step1
    assert "violates PodSecurity" in step1      # named as not being the proof
    step2 = section(text, "Step 2")
    assert f"--as={RS_CONTROLLER}" in step2


def test_activation_steps_move_the_stage_marker():
    text = ACT_README.read_text()
    for heading, step in (("Step 1", "step-1-admission"), ("Step 2", "step-2-pod-security"),
                          ("Step 3", "step-3-host-network")):
        body = section(text, heading)
        assert f"cp -R activation/music-assistant/{step}/clusters/. clusters/" in body, heading
    assert "git rm $(cat activation/music-assistant/step-3-host-network/REMOVE)" in section(
        text, "Step 3")


# --- The real-image check: bounded, isolated, run by CI only -------------------------------

SMOKE = ROOT / "tests/music-assistant/image_smoke.py"
WORKFLOW = ROOT / ".github/workflows/music-assistant.yml"


def test_image_check_runs_in_ci_after_the_static_tests():
    wf = yaml.safe_load(WORKFLOW.read_text())
    assert wf["permissions"] == {"contents": "read"}
    jobs = wf["jobs"]
    assert set(jobs) == {"test", "image"}
    image = jobs["image"]
    assert image["needs"] == "test"
    assert image["timeout-minutes"] <= 30
    steps = image["steps"]
    assert steps[0]["uses"] == "actions/checkout@v7"
    assert steps[0]["with"] == {"persist-credentials": False}
    assert jobs["test"]["steps"][0]["with"] == {"persist-credentials": False}
    runs = [s.get("run", "") for s in steps]
    assert "python -B tests/music-assistant/image_smoke.py" in runs
    assert not any("secrets." in json.dumps(s) for s in steps)


def test_image_check_keeps_its_containers_unprivileged_and_offline():
    src = SMOKE.read_text()
    for banned in ("--privileged", "--publish", '"-p"', "-p ", "docker.sock", '"--pid"', "--pid=",
                   '"--ipc"', "--ipc=", '"host"', "--network=host", "--userns", "--device",
                   "seccomp=unconfined", "apparmor=unconfined", "systempaths", "SYS_ADMIN",
                   "NET_ADMIN", "NET_RAW", "secrets", "GITHUB_TOKEN"):
        assert banned not in src, banned
    assert '"--internal"' in src
    assert '"--cap-drop", "ALL"' in src and '"no-new-privileges"' in src
    assert '"--user", "1000:1000"' in src
    # the one root container only chowns the empty volume, with no network
    assert src.count('"--user", "0:0"') == 1 and src.count('"--cap-add"') == 1
    assert '"--cap-add", "CHOWN"' in src
    # the guard is the only thing mounted from the checkout, read-only
    assert src.count("type=bind") == 1 and "readonly" in src
    assert "sha256:bc5fc89e943cd4821ee8af1c810a426c95121d9021cc4d8c7fd1105463bf84cc" in src


def test_image_check_runs_the_server_as_the_setup_deployment_does():
    # The server's env (the guard's PATH, its stage, HOME) comes from the
    # Flux root's Deployment, not from a copy that could drift from it.
    src = SMOKE.read_text()
    assert '"clusters/lab/music-assistant/deployment.yaml"' in src
    assert "/guard/bin:" not in src and "GUARDED_PATH" not in src
    assert "MA_GUARD_STAGE" in src
    # both guard modes run at every stage, activated or not
    assert 'server_env("setup")' in src and 'server_env("open")' in src


# The guard stage the Flux root's Deployment declares at each STAGE marker.
GUARD_STAGE_AT = {"setup": "setup", "admission": "setup", "pod-security": "setup",
                  "host-network": "open"}
STEP3_DEPLOYMENT = step_tree(ROOT, "host-network") / "deployment.yaml"


def guard_stage_entry(docs: list) -> dict:
    (dep,) = [d for d in docs if d["kind"] == "Deployment"]
    (server,) = [c for c in dep["spec"]["template"]["spec"]["containers"]
                 if c["name"] == "music-assistant"]
    (entry,) = [e for e in server["env"] if e["name"] == "MA_GUARD_STAGE"]
    return entry


def deployment_declaring(tmp_path: Path, guard_stage: str) -> Path:
    """A server Deployment that declares `guard_stage`, whatever the Flux root's stage.

    The real file where the tree has one: the Flux root's own, or step 3's for
    `open`. Once step 3 has replaced the setup Deployment, a copy of the Flux
    root's with only MA_GUARD_STAGE changed stands in for it."""
    for real in (MA / "deployment.yaml", STEP3_DEPLOYMENT):
        if real.exists():
            docs = [d for d in yaml.safe_load_all(real.read_text()) if d]
            if guard_stage_entry(docs)["value"] == guard_stage:
                return real
    docs = [d for d in yaml.safe_load_all((MA / "deployment.yaml").read_text()) if d]
    guard_stage_entry(docs)["value"] = guard_stage
    synthetic = tmp_path / f"deployment-{guard_stage}.yaml"
    synthetic.write_text(yaml.safe_dump_all(docs, sort_keys=False), encoding="utf-8")
    return synthetic


def smoke_root(tmp_path: Path, marker: str, guard_stage: str) -> Path:
    """A Flux root with only its STAGE marker and a Deployment declaring `guard_stage`."""
    source = deployment_declaring(tmp_path, guard_stage)
    root = tmp_path / "music-assistant"
    root.mkdir()
    shutil.copyfile(source, root / "deployment.yaml")
    (root / "STAGE").write_text(marker + "\n", encoding="utf-8")
    docs = [d for d in yaml.safe_load_all((root / "deployment.yaml").read_text()) if d]
    assert guard_stage_entry(docs)["value"] == guard_stage
    return root / "deployment.yaml"


def smoke_server_env():
    return runpy.run_path(str(SMOKE))["server_env"]


def test_image_check_takes_the_env_of_the_flux_root_as_it_is():
    # the live Deployment must declare what its live marker needs
    docs = [d for d in yaml.safe_load_all((MA / "deployment.yaml").read_text()) if d]
    assert guard_stage_entry(docs)["value"] == GUARD_STAGE_AT[stage_of(ROOT)]
    server_env = smoke_server_env()
    for mode in ("setup", "open"):
        env = dict(a.split("=", 1) for a in server_env(mode)[1::2])
        assert env["MA_GUARD_STAGE"] == mode


@pytest.mark.parametrize("marker", STAGES)
def test_image_check_runs_both_guard_modes_at_every_stage(tmp_path, marker):
    deployment = smoke_root(tmp_path, marker, GUARD_STAGE_AT[marker])
    server_env = smoke_server_env()
    for mode in ("setup", "open"):
        args = server_env(mode, deployment)
        assert args[0::2] == ["--env"] * (len(args) // 2)
        env = dict(a.split("=", 1) for a in args[1::2])
        assert env["MA_GUARD_STAGE"] == mode
        assert env["PATH"] == GUARDED_PATH and env["HOME"] == "/data"


@pytest.mark.parametrize("marker, guard_stage", [
    ("setup", "open"),
    ("admission", "open"),
    ("pod-security", "open"),
    ("host-network", "setup"),
    ("activated", "setup"),
    ("", "setup"),
])
def test_image_check_refuses_a_deployment_its_stage_does_not_declare(tmp_path, marker,
                                                                     guard_stage):
    path = smoke_root(tmp_path, marker, guard_stage)
    server_env = smoke_server_env()
    with pytest.raises(SystemExit, match="STAGE"):
        server_env("setup", path)


def test_image_check_refuses_a_flux_root_without_its_stage(tmp_path):
    path = smoke_root(tmp_path, "setup", "setup")
    path.with_name("STAGE").unlink()
    with pytest.raises(SystemExit, match="STAGE"):
        smoke_server_env()("setup", path)


def test_image_check_refuses_an_unknown_guard_mode():
    with pytest.raises(SystemExit):
        smoke_server_env()("release")
