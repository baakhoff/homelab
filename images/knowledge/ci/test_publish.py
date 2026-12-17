"""The publication gate, exercised without network or real credentials."""
from __future__ import annotations

import base64
import importlib.util
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

SCRIPT = Path(__file__).resolve().parent / "check_ghcr_tag.py"


def load_gate():
    assert SCRIPT.is_file(), "no registry gate"
    spec = importlib.util.spec_from_file_location("check_ghcr_tag", SCRIPT)
    assert spec is not None and spec.loader is not None
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    return gate


@pytest.mark.parametrize(("auth_status", "status", "body", "expected"), [
    (200, 200, b"", "false"),
    (200, 404, {"errors": [{"code": "MANIFEST_UNKNOWN"}]}, "true"),
    (200, 404, {"errors": [{"code": "NAME_UNKNOWN"}]}, "true"),
    (200, 404, {"errors": [{"code": "MANIFEST_UNKNOWN"}, {"code": "DENIED"}]}, None),
    (200, 404, {"errors": [{"code": "DENIED"}]}, None),
    (200, 404, b"not JSON", None),
    (200, 404, b"x" * (64 * 1024 + 1), None),
    (200, 401, b"", None),
    (200, 429, b"", None),
    (200, 503, b"", None),
    (200, 307, b"", None),
    (200, None, b"", None),
    (401, None, b"", None),
])
def test_manifest_presence_gate(auth_status, status, body, expected, monkeypatch, tmp_path, capsys):
    gate = load_gate()
    actor, gh_token, bearer = "fixture-actor", "fixture-token", "fixture-bearer"
    for key, value in {"GITHUB_ACTOR": actor, "GHCR_TOKEN": gh_token,
                       "GITHUB_REPOSITORY_OWNER": "Fixture-Owner", "KNOWLEDGE_VERSION": "0.1.0",
                       "GITHUB_OUTPUT": str(tmp_path / "output")}.items():
        monkeypatch.setenv(key, value)
    requests = []

    class Response:
        def __init__(self, status, body):
            self.status = status
            self.body = body if isinstance(body, bytes) else json.dumps(body).encode()

        def read(self, size):
            return self.body[:size]

    class Registry:
        def __init__(self, host, *, timeout):
            assert host == "ghcr.io" and 0 < timeout <= 30

        def close(self):
            pass

        def request(self, method, path, *, headers):
            assert method == "GET"
            requests.append(path)
            url = urlsplit(path)
            if url.path == "/token":
                assert headers["Authorization"] == "Basic " + base64.b64encode(f"{actor}:{gh_token}".encode()).decode()
                assert parse_qs(url.query) == {"service": ["ghcr.io"], "scope": ["repository:fixture-owner/knowledge:pull,push"]}
                self.response = Response(auth_status, {"token": bearer})
            else:
                assert url.path == "/v2/fixture-owner/knowledge/manifests/0.1.0"
                assert not url.query and headers["Authorization"] == f"Bearer {bearer}"
                assert all(kind in headers["Accept"] for kind in ("oci.image.index", "oci.image.manifest", "manifest.list", "manifest.v2"))
                if status is None:
                    raise TimeoutError(gh_token)
                self.response = Response(status, body)

        def getresponse(self):
            return self.response

    monkeypatch.setattr(gate, "HTTPSConnection", Registry)
    rc = gate.main()
    captured = capsys.readouterr()
    assert gh_token not in captured.out + captured.err and bearer not in captured.out + captured.err
    output = tmp_path / "output"
    assert len(requests) == (2 if auth_status == 200 else 1)
    if expected is None:
        assert rc == 1 and not output.exists() and "refusing to publish" in captured.err
    else:
        assert rc == 0 and output.read_text() == f"absent={expected}\n"
        assert ("already published" in captured.out) == (expected == "false")


@pytest.mark.parametrize(("owner", "version"), [
    ("fixture owner", "0.1.0"),
    ("fixture-owner", "../0.1.0"),
    ("fixture-owner", ""),
    ("fixture-owner", "latest"),
])
def test_a_malformed_owner_or_version_never_reaches_the_registry(owner, version, monkeypatch, tmp_path, capsys):
    gate = load_gate()
    for key, value in {"GITHUB_ACTOR": "fixture-actor", "GHCR_TOKEN": "fixture-token",
                       "GITHUB_REPOSITORY_OWNER": owner, "KNOWLEDGE_VERSION": version,
                       "GITHUB_OUTPUT": str(tmp_path / "output")}.items():
        monkeypatch.setenv(key, value)

    def no_registry(*args, **kwargs):
        raise AssertionError("the registry was called")

    monkeypatch.setattr(gate, "HTTPSConnection", no_registry)
    assert gate.main() == 1
    assert "refusing to publish" in capsys.readouterr().err
    assert not (tmp_path / "output").exists()
