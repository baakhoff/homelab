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


# --- Setup stage: the first admin is the owner's ------------------------------------------

import http.server  # noqa: E402
import json  # noqa: E402
import os  # noqa: E402
import subprocess  # noqa: E402
import sys  # noqa: E402
import threading  # noqa: E402
from types import SimpleNamespace  # noqa: E402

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
STUB_PLAYER_SPLIT = '''
from music_assistant.constants import CONF_PLAYER_SPLIT_SESSION_ONLY, CONF_PLAYER_SPLIT_TREE


def mark_player_split_done(data):
    data[CONF_PLAYER_SPLIT_SESSION_ONLY] = True
    data[CONF_PLAYER_SPLIT_TREE] = True
'''


def guard_source(directory: Path = MA) -> str:
    return one(objects(directory), "ConfigMap", GUARD_CM)["data"]["guard.py"]


def make_stub(root: Path) -> None:
    """A stand-in for the server's own modules, with its 2.11.1 names and values."""
    pkg = root / "music_assistant"
    (pkg / "controllers/config").mkdir(parents=True)
    for d in (pkg, pkg / "controllers", pkg / "controllers/config"):
        (d / "__init__.py").write_text("")
    (pkg / "constants.py").write_text(
        "".join(f"{k} = {v!r}\n" for k, v in NEW_INSTALL_CONSTANTS.items()))
    (pkg / "controllers/config/player_split.py").write_text(STUB_PLAYER_SPLIT)


@pytest.fixture
def guard(tmp_path):
    script = tmp_path / "guard.py"
    script.write_text(guard_source())
    data = tmp_path / "data"
    data.mkdir()
    stub = tmp_path / "stub"
    make_stub(stub)

    def run(*args, env=None, with_stub=True, source=None):
        path = script
        if source is not None:
            path = tmp_path / "guard-other.py"
            path.write_text(source)
        full = {"PATH": os.environ.get("PATH", ""), "MA_GUARD_DATA_DIR": str(data)}
        if with_stub:
            full["PYTHONPATH"] = str(stub)
        full.update(env or {})
        return subprocess.run([sys.executable, "-B", str(path), *args], env=full,
                              capture_output=True, text=True, timeout=60)

    return SimpleNamespace(run=run, data=data, tmp=tmp_path,
                           settings=data / "settings.json")


def bind_ip(settings: Path):
    return json.loads(settings.read_text())["core"]["webserver"]["values"]["bind_ip"]


def test_seed_pins_a_new_install_to_loopback(guard):
    r = guard.run("seed")
    assert r.returncode == 0, r.stderr
    data = json.loads(guard.settings.read_text())
    assert data["core"]["webserver"]["domain"] == "webserver"
    assert data["core"]["webserver"]["values"] == {"bind_ip": LOOPBACK}
    # a new install, as the server itself would have written it
    for key in NEW_INSTALL_CONSTANTS.values():
        assert data[key] is True, key


def test_seed_repins_an_existing_install_and_keeps_the_rest(guard):
    before = {
        "server_id": "abc", "providers": {"x": {"domain": "x"}},
        "core": {"webserver": {"domain": "webserver",
                               "values": {"bind_ip": "0.0.0.0", "bind_port": 8095}},
                 "streams": {"domain": "streams", "values": {"bind_ip": "0.0.0.0"}}},
    }
    guard.settings.write_text(json.dumps(before))
    r = guard.run("seed")
    assert r.returncode == 0, r.stderr
    after = json.loads(guard.settings.read_text())
    assert after["core"]["webserver"]["values"] == {"bind_ip": LOOPBACK, "bind_port": 8095}
    after["core"]["webserver"]["values"]["bind_ip"] = "0.0.0.0"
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


def proc_net(tmp: Path, tcp: list[str], tcp6: list[str]) -> Path:
    d = tmp / "net"
    d.mkdir(exist_ok=True)
    head = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid\n"
    (d / "tcp").write_text(head + "".join(f"   {i}: {line}\n" for i, line in enumerate(tcp)))
    (d / "tcp6").write_text(head + "".join(f"   {i}: {line}\n" for i, line in enumerate(tcp6)))
    return d


def entry(addr_hex: str, port: int, state: str = "0A") -> str:
    return f"{addr_hex}:{port:04X} 00000000:0000 {state} 00000000:00000000 00:00000000 00000000  1000"


V4_LOOPBACK = "0100007F"
V4_ANY = "00000000"
V4_POD = "0A2A0A0A"  # 10.10.42.10
V6_ANY = "0" * 32
V6_LOOPBACK = "00000000000000000000000001000000"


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
    net = proc_net(guard.tmp, [entry(addrs[a], info_server, s) for a, s in tcp],
                   [entry(addrs[a], info_server, s) for a, s in tcp6])
    r = guard.run("probe", env={"MA_GUARD_PROC_NET": str(net), "MA_GUARD_PORT": str(info_server)})
    assert (r.returncode == 0) is ok, r.stderr


def test_probe_fails_when_the_server_does_not_answer(guard):
    # a listener the probe sees in /proc, but nothing serves /info on that port
    with socket_free_port() as port:
        net = proc_net(guard.tmp, [entry(V4_LOOPBACK, port)], [])
        r = guard.run("probe", env={"MA_GUARD_PROC_NET": str(net), "MA_GUARD_PORT": str(port)})
    assert r.returncode != 0


class socket_free_port:  # noqa: N801
    def __enter__(self):
        import socket
        s = socket.socket()
        s.bind((LOOPBACK, 0))
        self.port = s.getsockname()[1]
        s.close()
        return self.port

    def __exit__(self, *exc):
        return False


def test_guard_is_verified_for_the_pinned_image():
    src = guard_source()
    assert f'VERIFIED_IMAGE = "{IMAGE}"' in src
    assert "PORT = int(os.environ.get(\"MA_GUARD_PORT\", \"8095\"))" in src


def test_setup_stage_exposes_the_server_through_nothing():
    objs = objects(MA)
    for name, obj in objs:
        assert obj["kind"] != "Ingress", name
        if obj["kind"] == "Service":
            assert obj["spec"].get("selector") != SERVER_LABEL, name
            assert obj["metadata"]["name"] == "pot-provider", name


def test_setup_stage_refuses_all_ingress_to_the_server_pod():
    np = one(objects(MA), "NetworkPolicy", "setup-no-ingress")
    assert np["metadata"]["namespace"] == NAMESPACE
    assert np["spec"]["podSelector"] == {"matchLabels": SERVER_LABEL}
    assert np["spec"]["policyTypes"] == ["Ingress"]
    assert not np["spec"].get("ingress")


def test_server_starts_only_after_the_guard_pins_loopback():
    dep = server_deployment(objects(MA))
    spec = dep["spec"]["template"]["spec"]
    (init,) = spec["initContainers"]
    assert init["name"] == "bind-loopback"
    assert init["image"] == IMAGE
    assert init["command"] == ["python", "/guard/guard.py", "seed"]
    mounts = {m["mountPath"]: m for m in init["volumeMounts"]}
    assert mounts["/data"]["name"] == "data"
    assert mounts["/guard"]["name"] == "guard" and mounts["/guard"]["readOnly"] is True
    vols = {v["name"]: v for v in spec["volumes"]}
    assert vols["guard"]["configMap"]["name"] == GUARD_CM
    assert "MA_GUARD_DATA_DIR" not in {e["name"] for e in init.get("env", [])}


def test_setup_stage_probes_run_the_guard_inside_the_pod():
    """kubelet's HTTP probes dial the pod IP, which a loopback server never answers."""
    dep = server_deployment(objects(MA))
    (server,) = dep["spec"]["template"]["spec"]["containers"]
    for probe in ("startupProbe", "readinessProbe", "livenessProbe"):
        p = server[probe]
        assert set(p) & {"httpGet", "tcpSocket", "grpc"} == set(), probe
        assert p["exec"]["command"] == ["python", "/guard/guard.py", "probe"], probe
    assert {m["mountPath"] for m in server["volumeMounts"]} >= {"/data", "/guard"}
    http_port = {p["name"]: p["containerPort"] for p in server["ports"]}["http"]
    assert http_port == 8095


# --- Backup: prerequisites staged, the target enrolled only after the owner's checks -------

BACKUP = LAB / "backup"
TARGET = "music-assistant/music-assistant-data"
# Existence only: the encrypted file is the owner's and is never opened here.
RESTIC_SECRET_FILE = BACKUP / "restic-repo-music-assistant.sops.yaml"
NAS = "192.168.68.105/32"


def backup_env() -> dict[str, str]:
    (cron,) = [d for d in load(BACKUP / "cronjob-backup.yaml") if d["kind"] == "CronJob"]
    (driver,) = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]
    return {e["name"]: e.get("value", "") for e in driver["env"]}


def test_backup_target_is_not_enrolled_in_the_setup_stage():
    # A target whose Secret, RoleBinding or volume is not live fails, and after
    # the retry pass fails the whole night's run (driver-script.yaml:127-172,396-422).
    assert TARGET not in backup_env()["BACKUP_TARGETS"].split()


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
    setup = one(objs, "NetworkPolicy", "setup-no-ingress")
    labels = restic_pod(False)[0]["labels"]
    selected = setup["spec"]["podSelector"]["matchLabels"]
    assert not all(labels.get(k) == v for k, v in selected.items())


def test_backup_readme_lists_the_volume_as_staged():
    text = (BACKUP / "README.md").read_text()
    assert f"| 32 | `{TARGET}` |" not in text
    staged = [p for p in text.split("\n\n") if TARGET in p]
    assert staged and all("staged" in p.lower() for p in staged), staged


# --- Activation: the guard opens the server only once an admin exists ---------------------

import sqlite3  # noqa: E402

# The users table as Music Assistant 2.11.1 creates it
# (controllers/webserver/auth.py:2124-2136).
USERS_DDL = """
CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, role TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT '',
    display_name TEXT, avatar_url TEXT, preferences json, player_filter json,
    provider_filter json)
"""


def auth_db(data: Path, users: list[tuple[str, str, int]]) -> None:
    con = sqlite3.connect(data / "auth.db")
    con.execute(USERS_DDL)
    con.executemany("INSERT INTO users (user_id, username, role, enabled) VALUES (?, ?, ?, ?)",
                    [(f"id-{i}", u, r, e) for i, (u, r, e) in enumerate(users)])
    con.commit()
    con.close()


def settings_pinned(guard) -> dict:
    data = {"server_id": "abc", "core": {"webserver": {
        "domain": "webserver", "values": {"bind_ip": LOOPBACK, "bind_port": 8095}}}}
    guard.settings.write_text(json.dumps(data))
    return data


def test_release_opens_the_server_once_an_admin_exists(guard):
    before = settings_pinned(guard)
    auth_db(guard.data, [("homeassistant_system", "service", 1), ("owner", "admin", 1)])
    r = guard.run("release")
    assert r.returncode == 0, r.stderr
    after = json.loads(guard.settings.read_text())
    assert bind_ip(guard.settings) == "0.0.0.0"
    after["core"]["webserver"]["values"]["bind_ip"] = LOOPBACK
    assert after == before


@pytest.mark.parametrize("users", [
    [],
    [("homeassistant_system", "service", 1)],
    [("homeassistant_system", "admin", 1)],
    [("owner", "admin", 0)],
    [("guest", "user", 1), ("svc", "service", 1)],
])
def test_release_refuses_without_an_enabled_admin(guard, users):
    settings_pinned(guard)
    auth_db(guard.data, users)
    r = guard.run("release")
    assert r.returncode != 0
    assert bind_ip(guard.settings) == LOOPBACK


def test_release_refuses_without_a_database(guard):
    settings_pinned(guard)
    r = guard.run("release")
    assert r.returncode != 0
    assert bind_ip(guard.settings) == LOOPBACK
    assert not (guard.data / "auth.db").exists()


def test_release_refuses_a_database_without_users_table(guard):
    settings_pinned(guard)
    sqlite3.connect(guard.data / "auth.db").close()
    assert guard.run("release").returncode != 0
    assert bind_ip(guard.settings) == LOOPBACK


@pytest.mark.parametrize("content", [None, "{not json", "[]"])
def test_release_refuses_settings_it_cannot_read(guard, content):
    auth_db(guard.data, [("owner", "admin", 1)])
    if content is not None:
        guard.settings.write_text(content)
    r = guard.run("release")
    assert r.returncode != 0
    if content is None:
        assert not guard.settings.exists()
    else:
        assert guard.settings.read_text() == content


# --- Activation files: staged outside the Flux root ----------------------------------------

ACT = ROOT / "activation/music-assistant"
STEP1 = ACT / "step-1-admission/clusters/lab/music-assistant"
STEP2 = ACT / "step-2-pod-security/clusters/lab/music-assistant"
STEP3 = ACT / "step-3-host-network/clusters/lab/music-assistant"
VERIFY = ACT / "verify/pods"
POLICY = "music-assistant-pod-security"


def test_activation_is_outside_flux():
    sync = load(LAB / "flux-system/gotk-sync.yaml")
    paths = [d["spec"]["path"] for d in sync if d["kind"] == "Kustomization"]
    assert paths == ["./clusters/lab"]
    assert not str(ACT.relative_to(ROOT)).startswith("clusters/")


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


def test_admission_policy_covers_every_baseline_control():
    vap = one(objects(STEP1), "ValidatingAdmissionPolicy", POLICY)
    text = " ".join(v["expression"] for v in vap["spec"]["validations"])
    for field in ("hostNetwork", "hostPID", "hostIPC", "privileged", "capabilities.add",
                  "hostPath", "hostPort", "procMount", "seccompProfile", "appArmorProfile",
                  "container.apparmor.security.beta.kubernetes.io/", "seLinuxOptions",
                  "sysctls", "hostProcess"):
        assert field in text, field
    for cap in BASELINE_CAPS:
        assert f"'{cap}'" in text, cap
    for sysctl in BASELINE_SYSCTLS:
        assert f"'{sysctl}'" in text, sysctl
    variables = {v["name"]: v["expression"] for v in vap["spec"]["variables"]}
    server = variables["isServer"]
    assert "system:serviceaccount:kube-system:replicaset-controller" in server
    assert "r.kind == 'ReplicaSet'" in server and "startsWith('music-assistant-')" in server
    assert "Job" not in server
    # Containers and ephemeral containers are different CEL types: never one list.
    assert "ephemeralContainers" not in variables["containers"]


def test_pod_security_moves_to_the_policy_only_in_this_namespace():
    (ns,) = load(STEP2 / "namespace.yaml")
    labels = ns["metadata"]["labels"]
    assert ns["metadata"]["name"] == NAMESPACE
    assert labels["pod-security.kubernetes.io/enforce"] == "privileged"
    assert labels["pod-security.kubernetes.io/warn"] == "baseline"
    assert labels["pod-security.kubernetes.io/audit"] == "baseline"
    assert [p.name for p in STEP2.iterdir()] == ["namespace.yaml"]


def test_host_network_server_keeps_its_hardening():
    dep = one(objects(STEP3), "Deployment", "music-assistant")
    current = server_deployment(objects(MA))
    meta, spec = dep["spec"]["template"]["metadata"], dep["spec"]["template"]["spec"]
    assert dep["spec"]["selector"] == current["spec"]["selector"]
    assert meta["labels"] == SERVER_LABEL
    assert spec["hostNetwork"] is True
    assert spec["dnsPolicy"] == "ClusterFirstWithHostNet"
    # baseline, except for the host network itself
    assert baseline_violations(meta, spec) == ["hostNetwork"]
    assert spec["automountServiceAccountToken"] is False
    assert spec["securityContext"] == current["spec"]["template"]["spec"]["securityContext"]
    for c in containers(spec):
        assert c["image"] == IMAGE
        assert c["securityContext"] == {"allowPrivilegeEscalation": False,
                                        "capabilities": {"drop": ["ALL"]}}
    assert all({"persistentVolumeClaim", "emptyDir", "configMap"} & set(v) for v in spec["volumes"])
    claims = [v["persistentVolumeClaim"]["claimName"] for v in spec["volumes"]
              if "persistentVolumeClaim" in v]
    assert claims == ["music-assistant-data"]


def test_host_network_server_opens_only_after_the_admin_check():
    spec = one(objects(STEP3), "Deployment", "music-assistant")["spec"]["template"]["spec"]
    (init,) = spec["initContainers"]
    assert init["command"] == ["python", "/guard/guard.py", "release"]
    assert init["image"] == IMAGE
    assert {m["mountPath"] for m in init["volumeMounts"]} == {"/data", "/guard"}
    assert "release" in guard_source()


def test_host_network_server_declares_its_lan_ports():
    spec = one(objects(STEP3), "Deployment", "music-assistant")["spec"]["template"]["spec"]
    (server,) = spec["containers"]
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
    assert remove == ["clusters/lab/music-assistant/networkpolicy-setup-no-ingress.yaml"]
    assert (ROOT / remove[0]).is_file()
    for _, obj in objs:
        assert obj["metadata"].get("namespace") == NAMESPACE


def test_step_files_mirror_paths_in_the_flux_root():
    for step in ("step-1-admission", "step-2-pod-security", "step-3-host-network"):
        for f in (ACT / step / "clusters").rglob("*.yaml"):
            target = ROOT / f.relative_to(ACT / step)
            assert target.parent == MA, f


def test_backup_enrolment_patch_applies_and_only_enrols():
    patch = ACT / "backup/backup-target.patch"
    r = subprocess.run(["git", "apply", "--check", str(patch)], cwd=ROOT,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    added = sorted(l[1:] for l in patch.read_text().splitlines()
                   if l.startswith("+") and not l.startswith("+++"))
    assert added == sorted([
        "                    music-assistant/music-assistant-data",
        "| 32 | `music-assistant/music-assistant-data` | Music Assistant's library, accounts "
        "and tokens, and play history; caches can be fetched again |"])


@pytest.mark.parametrize("path", sorted(VERIFY.glob("*.yaml")), ids=lambda p: p.name)
def test_verify_pods_match_what_baseline_says(path):
    (pod,) = load(path)
    assert pod["kind"] == "Pod" and "namespace" not in pod["metadata"]
    assert pod["metadata"]["name"] == path.stem
    found = baseline_violations(pod["metadata"], pod["spec"])
    if path.stem.startswith("allow-restic"):
        assert found == []
    elif path.stem == "allow-server-as-replicaset-controller":
        assert found == ["hostNetwork"]
    else:
        assert path.stem.startswith("deny-")


def test_verify_pods_cover_the_exception_and_its_limits():
    names = {p.stem for p in VERIFY.glob("*.yaml")}
    assert names == {
        "allow-restic-root", "allow-restic-uid-1000", "allow-server-as-replicaset-controller",
        "deny-server-not-hardened", "deny-host-network-job-pod", "deny-privileged",
        "deny-host-path", "deny-added-capability"}


# --- Docs say what the files do ------------------------------------------------------------

README = MA / "README.md"
ADR = ROOT / "docs/decisions/0013-music-assistant-on-the-host-network.md"
NETWORK = ROOT / "docs/network.md"
PORT_FORWARD = "kubectl -n music-assistant port-forward deploy/music-assistant 8095:8095"


def section(text: str, heading: str) -> str:
    start = text.index(f"\n## {heading}")
    end = text.find("\n## ", start + 1)
    return text[start:end if end != -1 else None]


def test_readme_has_no_secret_recipe():
    for path in (README, ADR, NETWORK, ACT / "README.md"):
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
    assert "Stages" in text and "activation/music-assistant/README.md" in text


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


def test_backup_section_says_staged():
    backup = section(README.read_text(), "Backup")
    assert "staged" in backup.lower()
    assert "activation/music-assistant/README.md" in backup


def test_backup_enrolment_waits_for_flux_admission_and_mounted_data():
    text = (ACT / "README.md").read_text()
    assert "flux get kustomizations" in section(text, "After each merge")
    enrol = section(text, "Backup enrolment")
    assert "flux get kustomizations" in enrol
    assert "verify/pods/allow-restic-" in enrol and "--dry-run=server" in enrol
    assert "exec deploy/music-assistant -c music-assistant -- ls /data" in enrol
    assert enrol.index("ls /data") < enrol.index("git apply")
