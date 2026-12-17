"""Check a running knowledge server from outside, as CI starts it: every gate off.

    KNOWLEDGE_TOKEN=... python server_checks.py http://127.0.0.1:8080

The workflow starts the tested image with no network, a read-only root and
only a throwaway token, then runs this in the same network namespace. With
no sources and no attestation the server must answer health, refuse a
missing token, report no sources, refuse search as disabled, and serve no
docs. Each failure prints a fixed line, never a response body.
"""
from __future__ import annotations

import argparse
import os
import sys
import time

import httpx


def wait_healthy(client: httpx.Client, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if client.get("/healthz").status_code == 200:
                return True
        except httpx.TransportError:
            pass
        time.sleep(0.5)
    return False


def check(client: httpx.Client, token: str) -> list[str]:
    auth = {"Authorization": f"Bearer {token}"}
    expected = [
        ("health", client.get("/healthz"), 200, {"status": "ok"}),
        ("token required", client.get("/v1/status"), 401, {"error": "unauthorized"}),
        ("no sources", client.get("/v1/status", headers=auth), 200, {"sources": []}),
        ("search disabled", client.post("/v1/search", json={"query": "probe"}, headers=auth), 503, {"error": "disabled"}),
        ("retrieve disabled", client.post("/v1/retrieve", json={"query": "probe"}, headers=auth), 503,
         {"error": "disabled"}),
        ("no openapi", client.get("/openapi.json", headers=auth), 404, {"error": "not_found"}),
        ("no docs", client.get("/docs", headers=auth), 404, {"error": "not_found"}),
    ]
    failures = []
    for name, response, status, body in expected:
        try:
            ok = response.status_code == status and response.json() == body and "server" not in response.headers
        except ValueError:
            ok = False
        if not ok:
            failures.append(f"{name}: unexpected answer (HTTP {response.status_code})")
    return failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url")
    parser.add_argument("--startup-timeout", type=float, default=60)
    args = parser.parse_args(argv)
    token = os.environ.get("KNOWLEDGE_TOKEN", "")
    with httpx.Client(base_url=args.url, timeout=10) as client:
        if not wait_healthy(client, args.startup_timeout):
            print("server did not become healthy", file=sys.stderr)
            return 1
        failures = check(client, token)
    for line in failures:
        print(line, file=sys.stderr)
    print("server checks: " + ("failed" if failures else "passed"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
