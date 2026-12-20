"""Music Assistant's guard against the real server image, in CI only.

Runs ghcr.io/music-assistant/server:2.11.1, pinned by digest, as the Flux
root's server pod does - the image's own tini and entrypoint, the guard's
`mass` first on PATH, the env of clusters/lab/music-assistant/deployment.yaml
at whatever stage its STAGE marker names - in both guard modes, before and
after activation, and checks what the static tests can only read:

  1. the guard's contract with the image (build, version, entrypoint, the
     server's names) holds;
  2. a first start pins settings.json to 127.0.0.1:8095, the server answers
     /info there, nothing answers on the container's network address, and
     the in-pod probe passes;
  3. a restart on the same data runs the guard again and passes again;
  4. the open stage refuses to start without an admin, on the real auth.db;
  5. when 127.0.0.1:8095 is taken, the server's own fallback to all
     interfaces is stopped by the guard (exit 70) before it listens;
  6. a settings file the guard cannot read stops the start.

Every container runs as uid 1000 with every capability dropped and
no-new-privileges, publishes no port, and is on an internal Docker network
(no route out) or none. One short root container, with no network and only
CHOWN, hands the empty data volume to uid 1000, as the pod's fsGroup does.
The only file from the checkout a container sees is the guard, extracted
from guard.yaml into a temporary directory and mounted read-only. The data is
a fresh Docker volume, removed at the end with everything else. Only the
guard's own lines and the server's lines about binding are printed.

Needs Docker and PyYAML. Run: python -B tests/music-assistant/image_smoke.py
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
GUARD_YAML = ROOT / "clusters/lab/music-assistant/guard.yaml"
DEPLOYMENT = ROOT / "clusters/lab/music-assistant/deployment.yaml"
# The guard stage the Flux root's Deployment declares at each STAGE marker.
GUARD_STAGE_AT = {"setup": "setup", "admission": "setup", "pod-security": "setup",
                  "host-network": "open"}
MODES = ("setup", "open")
IMAGE = ("ghcr.io/music-assistant/server:2.11.1"
         "@sha256:bc5fc89e943cd4821ee8af1c810a426c95121d9021cc4d8c7fd1105463bf84cc")
DIGEST = IMAGE.split("@", 1)[1]
# What Docker stores a pull by digest under; the tag is the manifests' label.
REF = "ghcr.io/music-assistant/server@" + DIGEST
PYTHON = "/app/venv/bin/python"
PORT = 8095
START_TIMEOUT = 300
RUN_TIMEOUT = 240
RUN_ID = uuid.uuid4().hex[:10]
NAME = f"ma-smoke-{RUN_ID}"
NETWORK = f"{NAME}-net"
VOLUME = f"{NAME}-data"
LABEL = f"ma-smoke={RUN_ID}"
# Lines worth showing from the server's log: the guard's, and its binding.
SHOWN = ("guard:", "Could not bind", "fallback", "Traceback", "Error", "error")

# Every container: uid 1000, no capabilities, no privilege gain, bounded.
HARDENED = ["--user", "1000:1000", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "512", "--memory", "2g", "--label", LABEL]


def docker(*args: str, timeout: int = RUN_TIMEOUT, check: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise SystemExit(f"docker {args[0]} failed ({r.returncode}): {r.stderr.strip()[-500:]}")
    return r


def shown(text: str, limit: int = 60) -> str:
    lines = [l[:300] for l in text.splitlines() if any(s in l for s in SHOWN)]
    return "\n".join(lines[-limit:])


def step(message: str) -> None:
    print(f"== {message}", flush=True)


def ok(cond: bool, message: str, log: str = "") -> None:
    if not cond:
        if log:
            print(shown(log), flush=True)
        raise SystemExit(f"FAILED: {message}")
    print(f"   ok: {message}", flush=True)


def extract_guard(tmp: Path) -> Path:
    (cm,) = [d for d in yaml.safe_load_all(GUARD_YAML.read_text()) if d and d["kind"] == "ConfigMap"]
    guard = tmp / "guard"
    (guard / "bin").mkdir(parents=True)
    (guard / "guard.py").write_text(cm["data"]["guard.py"])
    (guard / "bin/mass").write_text(cm["data"]["mass"])
    os.chmod(guard / "guard.py", 0o444)
    os.chmod(guard / "bin/mass", 0o555)
    for d in (tmp, guard, guard / "bin"):
        os.chmod(d, 0o755)
    return guard


def mounts(guard: Path) -> list[str]:
    return ["--mount", f"type=bind,src={guard},dst=/guard,readonly",
            "--mount", f"type=volume,src={VOLUME},dst=/data", "--tmpfs", "/tmp"]


def server_env(mode: str, deployment: Path = DEPLOYMENT) -> list[str]:
    """The server container's env from `deployment`, with the guard in `mode`.

    The Deployment must declare the guard stage its sibling STAGE marker
    implies (setup until activation step 3, open from it), so a root copied
    in part fails here; the check then runs both modes on the same env."""
    if mode not in MODES:
        raise SystemExit(f"guard mode {mode!r} is not one of {', '.join(MODES)}")
    marker_file = deployment.with_name("STAGE")
    try:
        marker = marker_file.read_text(encoding="utf-8").strip()
    except OSError as err:
        raise SystemExit(f"cannot read the STAGE marker {marker_file}: {err}") from None
    if marker not in GUARD_STAGE_AT:
        raise SystemExit(f"STAGE {marker!r} is not one of {', '.join(GUARD_STAGE_AT)}")
    (dep,) = [d for d in yaml.safe_load_all(deployment.read_text())
              if d and d["kind"] == "Deployment"]
    (server,) = [c for c in dep["spec"]["template"]["spec"]["containers"]
                 if c["name"] == "music-assistant"]
    env = {e["name"]: e["value"] for e in server["env"]}
    declared, expected = env.get("MA_GUARD_STAGE"), GUARD_STAGE_AT[marker]
    if declared != expected:
        raise SystemExit(f"the Deployment runs the guard's {declared!r} stage; "
                         f"STAGE {marker!r} needs {expected!r}")
    env["MA_GUARD_STAGE"] = mode
    return [arg for name, value in env.items() for arg in ("--env", f"{name}={value}")]


def helper(guard: Path, *cmd: str, network: str = "none") -> subprocess.CompletedProcess:
    """A short command in the image as uid 1000, with the guard and the data."""
    return docker("run", "--rm", "--network", network, *HARDENED, *mounts(guard),
                  "--entrypoint", cmd[0], REF, *cmd[1:], check=False)


def running(name: str) -> bool:
    r = docker("inspect", "-f", "{{.State.Running}}", name, check=False)
    return r.stdout.strip() == "true"


def wait_for_probe(name: str) -> None:
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        if not running(name):
            ok(False, "the server stopped before its probe passed", logs_of(name))
        r = docker("exec", name, "python", "/guard/guard.py", "probe", check=False, timeout=60)
        if r.returncode == 0:
            ok(True, "the in-pod probe passes: the guard serves, 8095 on loopback only, /info answers")
            return
        time.sleep(5)
    ok(False, f"the probe did not pass within {START_TIMEOUT}s (last: {r.stderr.strip()})",
       logs_of(name))


def logs_of(name: str) -> str:
    r = docker("logs", name, check=False)
    return r.stdout + r.stderr


def main() -> None:
    tmp = Path(tempfile.mkdtemp(prefix="ma-smoke-"))
    try:
        guard = extract_guard(tmp)

        step("the image, by digest")
        docker("pull", "--quiet", REF, timeout=900)
        digests = json.loads(docker("image", "inspect", "-f", "{{json .RepoDigests}}", REF).stdout)
        ok(any(d.endswith(DIGEST) for d in digests), f"pulled {DIGEST[:19]}...")

        docker("network", "create", "--internal", "--label", LABEL, NETWORK)
        docker("volume", "create", "--label", LABEL, VOLUME)
        # As the pod's fsGroup does: the empty volume to uid 1000. The one
        # root container: no network, only CHOWN, nothing else mounted.
        docker("run", "--rm", "--network", "none", "--user", "0:0", "--cap-drop", "ALL",
               "--cap-add", "CHOWN", "--security-opt", "no-new-privileges", "--label", LABEL,
               "--mount", f"type=volume,src={VOLUME},dst=/data", "--entrypoint", "chown",
               REF, "1000:1000", "/data")

        step("1. the guard's contract with the image")
        r = helper(guard, PYTHON, "/guard/guard.py", "contract")
        ok(r.returncode == 0 and "guard: contract ok" in r.stdout,
           "build, version, entrypoint and the server's names are the verified ones",
           r.stdout + r.stderr)

        step("2. first start, setup stage")
        server = f"{NAME}-server"
        docker("run", "-d", "--name", server, "--network", NETWORK, *HARDENED, *mounts(guard),
               *server_env("setup"), REF)
        wait_for_probe(server)
        log = logs_of(server)
        ok(f"guard: web server pinned to 127.0.0.1:{PORT}" in log, "settings pinned", log)
        ok(log.count(f"guard: armed: web server held to 127.0.0.1:{PORT}") == 1, "guard armed", log)
        r = docker("exec", server, "python", "-c",
                   "import json;v=json.load(open('/data/settings.json'))['core']['webserver']['values'];"
                   "print(v.get('bind_ip'), v.get('bind_port'))", check=False)
        ok(r.stdout.split() == ["127.0.0.1", str(PORT)], f"settings.json says 127.0.0.1 {PORT}")
        r = docker("exec", server, "python", "-c",
                   "import json,urllib.request as u;"
                   f"d=json.load(u.urlopen('http://127.0.0.1:{PORT}/info',timeout=10));"
                   "print(type(d).__name__, d.get('server_version'))", check=False)
        ok(r.stdout.split() == ["dict", "2.11.1"], "/info answers on loopback with 2.11.1")
        address = docker("inspect", "-f",
                         f'{{{{(index .NetworkSettings.Networks "{NETWORK}").IPAddress}}}}',
                         server).stdout.strip()
        probe = ("import socket,sys\n"
                 "try:\n"
                 f"    socket.create_connection((sys.argv[1], {PORT}), 5).close()\n"
                 "except ConnectionRefusedError:\n"
                 "    print('refused'); sys.exit(0)\n"
                 "print('answered'); sys.exit(1)\n")
        r = docker("run", "--rm", "--network", NETWORK, *HARDENED, "--entrypoint", PYTHON,
                   REF, "-c", probe, address, check=False)
        ok(r.returncode == 0 and r.stdout.strip() == "refused",
           f"another container is refused on the server's network address, port {PORT}")

        step("3. restart on the same data")
        docker("restart", "-t", "60", server, timeout=180)
        wait_for_probe(server)
        log = logs_of(server)
        ok(log.count(f"guard: armed: web server held to 127.0.0.1:{PORT}") == 2,
           "the guard ran again at the restart", log)
        docker("stop", "-t", "60", server, timeout=180)
        docker("rm", server)

        step("4. open stage without an admin")
        r = docker("run", "--rm", "--network", "none", *HARDENED, *mounts(guard),
                   *server_env("open"), REF, check=False)
        ok(r.returncode != 0 and "no enabled admin account" in r.stderr
           and "guard: open:" not in r.stdout,
           "refused on the auth.db the server made, nothing started", r.stdout + r.stderr)

        step("5. loopback taken: the server's fallback is stopped")
        blocker = f"{NAME}-blocker"
        docker("run", "-d", "--name", blocker, "--network", NETWORK, *HARDENED,
               "--entrypoint", PYTHON, REF, "-c",
               "import socket,time\ns=socket.socket()\n"
               f"s.bind(('127.0.0.1',{PORT}))\ns.listen()\ntime.sleep(900)\n")
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            r = docker("exec", blocker, PYTHON, "-c",
                       f"import socket;socket.create_connection(('127.0.0.1',{PORT}),2).close()",
                       check=False)
            if r.returncode == 0:
                break
            time.sleep(1)
        ok(r.returncode == 0, f"127.0.0.1:{PORT} is taken in the shared network namespace")
        r = docker("run", "--rm", "--network", f"container:{blocker}", *HARDENED, *mounts(guard),
                   *server_env("setup"), REF, check=False, timeout=START_TIMEOUT)
        out = r.stdout + r.stderr
        ok(r.returncode == 70, f"the server process ended with 70 (got {r.returncode})", out)
        ok("will start on all interfaces as fallback" in out,
           "the server tried its fallback to all interfaces", out)
        ok("guard: refused: listener on all interfaces" in out,
           "the guard stopped it before the bind", out)
        print(shown(out, 10), flush=True)
        docker("rm", "-f", blocker)

        step("6. a settings file the guard cannot read")
        r = helper(guard, "/bin/sh", "-c", "printf '{broken' > /data/settings.json")
        ok(r.returncode == 0, "settings.json broken on purpose")
        r = docker("run", "--rm", "--network", "none", *HARDENED, *mounts(guard),
                   *server_env("setup"), REF, check=False)
        ok(r.returncode != 0 and "guard: cannot read /data/settings.json" in r.stderr
           and "guard: armed" not in r.stdout,
           "the start is refused before the server runs", r.stdout + r.stderr)

        print("image check passed", flush=True)
    finally:
        ids = docker("ps", "-aq", "--filter", f"label={LABEL}", check=False).stdout.split()
        if ids:
            docker("rm", "-f", *ids, check=False)
        docker("network", "rm", NETWORK, check=False)
        docker("volume", "rm", "-f", VOLUME, check=False)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
