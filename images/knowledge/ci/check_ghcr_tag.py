"""Set absent=true only when GHCR says the knowledge image's tag is absent.

The publish job of .github/workflows/knowledge-image.yml runs this before
it pushes: an existing tag is kept, never replaced, and when the registry
cannot confirm either way the job stops. It reads GITHUB_REPOSITORY_OWNER,
KNOWLEDGE_VERSION (images/knowledge/VERSION), GITHUB_ACTOR and GHCR_TOKEN, and
writes absent=true or absent=false to GITHUB_OUTPUT. Nothing it prints can
carry the credential.
"""
import base64
from http.client import HTTPSConnection, HTTPException
import json
import os
import re
import sys
from contextlib import closing
from urllib.parse import quote, urlencode

HOST = "ghcr.io"
IMAGE = "knowledge"
ACCEPT = ", ".join((
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
))


class Indeterminate(Exception):
    """An error with a message safe for the build log."""


def read_json(response):
    # Registry metadata is small. Do not read an unbounded error body.
    limit = 64 * 1024
    body = response.read(limit + 1)
    if len(body) > limit:
        raise Indeterminate("oversized registry metadata")
    return json.loads(body)


def tag_absent(repository, version, actor, credential):
    credentials = base64.b64encode(f"{actor}:{credential}".encode()).decode("ascii")
    query = urlencode({"service": HOST, "scope": f"repository:{repository}:pull,push"})
    # HTTPSConnection follows no redirects: credentials only go to GHCR.
    with closing(HTTPSConnection(HOST, timeout=15)) as conn:
        conn.request("GET", f"/token?{query}", headers={"Authorization": f"Basic {credentials}"})
        response = conn.getresponse()
        if response.status != 200:
            raise Indeterminate(f"token endpoint returned HTTP {response.status}")
        token = read_json(response)["token"]
        if not isinstance(token, str) or not token.strip():
            raise Indeterminate("missing registry bearer token")
        conn.request("GET", f"/v2/{repository}/manifests/{quote(version, safe='')}", headers={
            "Authorization": f"Bearer {token}", "Accept": ACCEPT,
        })
        response = conn.getresponse()
        if response.status == 200:
            return False
        if response.status == 404:
            errors = read_json(response)["errors"]
            if isinstance(errors, list) and len(errors) == 1 and errors[0]["code"] in ("MANIFEST_UNKNOWN", "NAME_UNKNOWN"):
                return True
        raise Indeterminate(f"manifest lookup returned HTTP {response.status} without confirming absence")


def main():
    try:
        owner = os.environ["GITHUB_REPOSITORY_OWNER"].lower()
        version = os.environ["KNOWLEDGE_VERSION"]
        if not re.fullmatch(r"[a-z0-9-]+", owner) or not re.fullmatch(r"\d+\.\d+\.\d+", version):
            raise Indeterminate("invalid registry owner or version")
        actor, credential = os.environ["GITHUB_ACTOR"], os.environ["GHCR_TOKEN"]
        if not actor or not credential:
            raise Indeterminate("no registry credentials")
        absent = tag_absent(f"{owner}/{IMAGE}", version, actor, credential)
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"absent={'true' if absent else 'false'}\n")
    except Indeterminate as exc:
        print(f"Registry check: {exc}; refusing to publish.", file=sys.stderr)
        return 1
    except (HTTPException, OSError, KeyError, TypeError, ValueError):
        # Raw exceptions and response bodies could contain credentials.
        print("Registry check could not establish tag status; refusing to publish.", file=sys.stderr)
        return 1
    if not absent:
        print(f"knowledge {version} is already published; keeping the existing image.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
