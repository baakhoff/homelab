"""Music Assistant's manifests, guard script and docs, read as data.

Nothing here talks to a cluster. It parses clusters/lab/music-assistant/, the
backup driver's files and the staged activation files under
activation/music-assistant/, and runs the guard script against temporary
directories. It checks what the files say; whether the cluster runs them is the
owner's check (the README's commands).
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
LAB = ROOT / "clusters/lab"
MA = LAB / "music-assistant"
NAMESPACE = "music-assistant"
SERVER_LABEL = {"app.kubernetes.io/name": "music-assistant"}
IMAGE = "ghcr.io/music-assistant/server:2.11.1"

# Pod Security baseline's allowed capability additions and sysctls
# (kubernetes.io/docs/concepts/security/pod-security-standards/#baseline).
BASELINE_CAPS = {
    "AUDIT_WRITE", "CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "KILL", "MKNOD",
    "NET_BIND_SERVICE", "SETFCAP", "SETGID", "SETPCAP", "SETUID", "SYS_CHROOT",
}
BASELINE_SYSCTLS = {
    "kernel.shm_rmid_forced", "net.ipv4.ip_local_port_range", "net.ipv4.ip_unprivileged_port_start",
    "net.ipv4.tcp_syncookies", "net.ipv4.ping_group_range", "net.ipv4.ip_local_reserved_ports",
    "net.ipv4.tcp_keepalive_time", "net.ipv4.tcp_fin_timeout", "net.ipv4.tcp_keepalive_intvl",
    "net.ipv4.tcp_keepalive_probes",
}
SELINUX_TYPES = {"", "container_t", "container_init_t", "container_kvm_t", "container_engine_t"}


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


def baseline_violations(meta: dict, spec: dict) -> list[str]:
    """What Pod Security baseline would refuse in this pod, in words."""
    out = []
    for field in ("hostNetwork", "hostPID", "hostIPC"):
        if spec.get(field):
            out.append(field)
    psc = spec.get("securityContext", {})
    if psc.get("windowsOptions", {}).get("hostProcess"):
        out.append("hostProcess")
    if psc.get("seccompProfile", {}).get("type") == "Unconfined":
        out.append("seccomp Unconfined")
    if psc.get("appArmorProfile", {}).get("type") == "Unconfined":
        out.append("appArmor Unconfined")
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
        if k.startswith("container.apparmor.security.beta.kubernetes.io/") and v == "unconfined":
            out.append("appArmor annotation unconfined")
    for c in containers(spec):
        sc = c.get("securityContext", {})
        if sc.get("privileged"):
            out.append(f"{c['name']} privileged")
        added = set(sc.get("capabilities", {}).get("add", [])) - BASELINE_CAPS
        if added:
            out.append(f"{c['name']} adds {sorted(added)}")
        if sc.get("procMount", "Default") != "Default":
            out.append(f"{c['name']} procMount")
        if sc.get("seccompProfile", {}).get("type") == "Unconfined":
            out.append(f"{c['name']} seccomp Unconfined")
        if sc.get("appArmorProfile", {}).get("type") == "Unconfined":
            out.append(f"{c['name']} appArmor Unconfined")
        if sc.get("windowsOptions", {}).get("hostProcess"):
            out.append(f"{c['name']} hostProcess")
        cse = sc.get("seLinuxOptions", {})
        if cse.get("user") or cse.get("role") or cse.get("type", "") not in SELINUX_TYPES:
            out.append(f"{c['name']} seLinuxOptions")
        for p in c.get("ports", []):
            if p.get("hostPort"):
                out.append(f"{c['name']} hostPort {p['hostPort']}")
    return out


def server_deployment(objs) -> dict:
    return one(objs, "Deployment", "music-assistant")


# --- Setup stage: what Flux applies from clusters/lab/music-assistant/ -------------------


def test_flux_root_pods_pass_pod_security_baseline():
    """Baseline refuses hostNetwork; nothing in the Flux root may need it yet."""
    for name, obj in objects(MA):
        tpl = pod_template(obj)
        if tpl is None:
            continue
        assert baseline_violations(*tpl) == [], f"{name}: {obj['kind']}/{obj['metadata']['name']}"


def test_namespace_enforces_baseline_for_the_setup_stage():
    ns = one(objects(MA), "Namespace", NAMESPACE)
    labels = ns["metadata"]["labels"]
    assert labels["pod-security.kubernetes.io/enforce"] == "baseline"
    assert labels["pod-security.kubernetes.io/enforce-version"] == "latest"


def test_server_pod_keeps_its_hardening_on_the_pod_network():
    dep = server_deployment(objects(MA))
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
        assert c["securityContext"]["allowPrivilegeEscalation"] is False
        assert c["securityContext"]["capabilities"] == {"drop": ["ALL"]}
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
