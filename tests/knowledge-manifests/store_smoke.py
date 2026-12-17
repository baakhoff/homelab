"""Opt-in Linux CI smoke of the two pinned store images; no cluster or real keys.

The mounts are fresh tmpfs volumes, not Ceph. Docker uses its default seccomp
profile and no network. HTTP is probed inside Qdrant's network namespace.
"""
import os
import secrets
import subprocess
import time
from pathlib import Path

import yaml


KB = Path(__file__).resolve().parents[2] / "clusters/lab/knowledge"
SYNTHETIC = "synthetic-store-smoke-only"


def docker_size(quantity):
    for src, dst in (("Mi", "m"), ("Gi", "g")):
        if quantity.endswith(src) and quantity[:-2].isdigit():
            return quantity[:-2] + dst
    raise ValueError("unsupported smoke-test volume size")


def run_command(store, name):
    sts = store["spec"]
    spec = sts["template"]["spec"]
    (container,) = spec["containers"]
    ids, hardening = spec["securityContext"], container["securityContext"]
    if not (ids["runAsNonRoot"] and ids["runAsUser"] > 0 and ids["seccompProfile"] == {"type": "RuntimeDefault"}
            and hardening == {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                              "capabilities": {"drop": ["ALL"]}} and "@sha256:" in container["image"]):
        raise ValueError("store pin or security context no longer matches the smoke harness")
    if any(k in container for k in ("envFrom", "command")):
        raise ValueError("unexpected store command or envFrom")
    cmd = ["docker", "run", "--detach", "--name", name, "--network", "none",
           "--user", f"{ids['runAsUser']}:{ids['runAsGroup']}", "--group-add", str(ids["fsGroup"]),
           "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
           "--memory", docker_size(container["resources"]["limits"]["memory"])]
    size_by_volume = {v["name"]: v["emptyDir"]["sizeLimit"] for v in spec["volumes"]}
    size_by_volume.update({v["metadata"]["name"]: v["spec"]["resources"]["requests"]["storage"]
                           for v in sts["volumeClaimTemplates"]})
    for mount in container["volumeMounts"]:
        size = docker_size(size_by_volume[mount["name"]])
        cmd += ["--tmpfs", f"{mount['mountPath']}:rw,nosuid,nodev,size={size},mode=0770,"
                f"uid={ids['runAsUser']},gid={ids['fsGroup']}"]
    for entry in container["env"]:
        cmd += ["--env", f"{entry['name']}={entry['value']}" if "value" in entry else entry["name"]]
    return cmd + [container["image"], *container.get("args", [])]


def command(*args, check=True, env=None, input=None):
    return subprocess.run(args, text=True, capture_output=True, timeout=180, check=check, env=env, input=input)


def wait_until(probe, label):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if probe():
            return
        time.sleep(1)
    raise RuntimeError(f"{label} was not ready after 90 seconds")


def check_postgres(name, container):
    ready = container["readinessProbe"]["exec"]["command"]
    wait_until(lambda: command("docker", "exec", name, *ready, check=False).returncode == 0, "postgres TCP")

    def query(suffix):
        # The fixed script reaches the shell as argv; the expanded credential reaches libpq only in its env.
        script = (f'set +x; LC_ALL=C PGPASSWORD="${{POSTGRES_PASSWORD:?}}{suffix}" '
                  'psql -X -w -h 127.0.0.1 -p 5432 -U "$POSTGRES_USER" '
                  '-d "dbname=$POSTGRES_DB require_auth=scram-sha-256 connect_timeout=5" -Atc "SELECT 1"')
        return command("docker", "exec", name, "sh", "-ec", script, check=False)

    correct = query("")
    if correct.returncode != 0 or correct.stdout.strip() != "1":
        raise RuntimeError("postgres TCP SCRAM query failed")
    incorrect = query("-invalid")
    # Distinguish password rejection from a transport error; never print the captured output.
    if (incorrect.returncode != 2 or incorrect.stdout.strip()
            or "password authentication failed for user" not in incorrect.stderr):
        raise RuntimeError("postgres TCP SCRAM wrong-password control failed")


def check_qdrant(name, container):
    pid = int(command("docker", "inspect", "--format", "{{.State.Pid}}", name).stdout)
    if pid <= 0:
        raise RuntimeError("qdrant is not running")
    health = container["readinessProbe"]["httpGet"]

    def status(path, key=False):
        args = ["sudo", "-n", "nsenter", "--target", str(pid), "--net", "--", "curl", "-q",
                "--noproxy", "*", "--max-time", "2", "--silent", "--output", "/dev/null",
                "--write-out", "%{http_code}"]
        if key:
            args += ["--header", "@-"]
        res = command(*args, f"http://127.0.0.1:{health['port']}{path}", check=False,
                      input=f"api-key: {SYNTHETIC}\n" if key else None)
        return res.stdout.strip() if res.returncode == 0 else "unreachable"

    wait_until(lambda: status(health["path"]) == "200", "qdrant readiness")
    checks = [("/collections", False, "401"), ("/collections", True, "200")]
    for path in ("/dashboard", "/dashboard/"):
        checks += [(path, False, "401"), (path, True, "404")]
    for path, auth, expected in checks:
        got = status(path, auth)
        if got != expected:
            raise RuntimeError(f"qdrant {path} (authenticated={auth}): expected {expected}, got {got}")


def main():
    for store_name, check in (("postgres", check_postgres), ("qdrant", check_qdrant)):
        with (KB / f"{store_name}.yaml").open() as stream:
            (store,) = (d for d in yaml.safe_load_all(stream) if d["kind"] == "StatefulSet")
        name = f"knowledge-smoke-{store_name}-{secrets.token_hex(4)}"
        cmd = run_command(store, name)
        (container,) = store["spec"]["template"]["spec"]["containers"]
        synthetic_env = {entry["name"]: SYNTHETIC for entry in container["env"] if "valueFrom" in entry}
        try:
            command(*cmd, env=os.environ | synthetic_env)
            check(name, container)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
            raise RuntimeError(f"{store_name} container command failed ({type(e).__name__})") from None
        finally:
            command("docker", "rm", "--force", "--volumes", name, check=False)
        print(f"{store_name}: {store['spec']['template']['spec']['containers'][0]['image']} passed", flush=True)


if __name__ == "__main__":
    main()
