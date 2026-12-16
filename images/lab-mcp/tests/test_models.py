"""The Manyfold tools against a fake Manyfold on loopback.

The fake follows Manyfold v0.154.1 (manyfold3d/manyfold@d8bccfee): the
client-credentials sign-in (config/initializers/doorkeeper.rb), the scope
each route needs (app/lib/client_credentials_strategy.rb), the JSON-LD
answers (app/serializers/manyfold_api/v0), display names
(ModelFile#name), tus uploads (tus-server 2.3.0: Location is an absolute
URL), POST /models (201 with Location /models/<id>, files added by jobs)
and AddUploadedFileToModelJob, which runs later and replaces a file whose
name is already taken. All data is made up.

Run from images/lab-mcp:  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. uv run --no-project --python 3.13 --with-requirements requirements.txt --with pytest --with reportlab pytest -q -p no:cacheprovider
"""

import asyncio
import hashlib
import json
import math
import re
import secrets
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit

import httpx
import pytest

from lab_mcp import core, models, services, tools

EXTERNAL = "https://models.example.test"  # where Manyfold says it lives; never contacted
ELSEWHERE = "http://elsewhere.example.test"  # the host a tus Location names; never contacted
API = "application/vnd.manyfold.v0+json"
MESH = b"PK\x03\x04synthetic 3mf "
PNG = b"\x89PNG\r\n\x1a\nsynthetic png "
SOURCE = "// Wandhalter, synthetic \u2013 test only\r\nlet plate = cube([40, 20, 3]);  \n\nplate\n"
REV = re.compile(r"r\d{8}T\d{6}Z-[0-9a-f]{8}")
OLD = "r20261210T090000Z-0a0b0c0d"
NEWER = "r20261211T090000Z-1a1b1c1d"
ALPHABET = "bcdfghjklmnpqrstvwxz0123456789"
HOSTS: list[str] = []
TYPES = {"stl": "model/stl", "3mf": "model/3mf", "png": "image/png", "txt": "text/plain"}


def public_id() -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(12))


def display(filename: str) -> str:
    """ModelFile#name: the base name without its last extension, humanized, carefully titleized."""
    base = filename.rsplit("/", 1)[-1].rsplit(".", 1)[0].lower()
    words = re.sub(r"[_-]", " ", base).split(" ")
    return " ".join(word[:1].upper() + word[1:] for word in words)


def kind(filename: str) -> str:
    return TYPES.get(filename.rsplit(".", 1)[-1].lower(), "application/octet-stream")


class Fake:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.url = ""
        self.app_scopes = {"read", "write", "upload"}
        self.grant = ""  # a scope to grant instead of the one asked for
        self.tokens: dict[str, set[str]] = {}
        self.token_requests: list[str] = []
        self.log: list[dict] = []
        self.models: dict[str, dict] = {}
        self.collections: dict[str, str] = {}
        self.uploads: dict[str, dict] = {}
        self.jobs: list[tuple[float, str, list[dict]]] = []
        self.per_page = 50
        self.delay = 0.0
        self.never: set[str] = set()
        self.corrupt: set[str] = set()
        self.attach_status = 0  # answer to POST /models/<id>/model_files; 5xx still queues the jobs
        self.create_status = 0  # answer to POST /models; 5xx still creates the model
        self.patch_status = 0

    def add_collection(self, name: str) -> str:
        cid = public_id()
        self.collections[cid] = name
        return cid

    def add_model(self, name: str, files=(), tags=(), collections=()) -> str:
        mid = public_id()
        self.models[mid] = {"name": name, "tags": list(tags), "collections": list(collections), "files": {}}
        for filename, data in files:
            self.store(mid, filename, data)
        return mid

    def store(self, mid: str, filename: str, data: bytes) -> str:
        files = self.models[mid]["files"]
        for fid, stored in files.items():
            if stored["filename"] == filename:  # AddUploadedFileToModelJob replaces it
                stored["data"] = data
                return fid
        fid = public_id()
        files[fid] = {"filename": filename, "data": data}
        return fid

    def file_id(self, mid: str, filename: str) -> str:
        found, = [fid for fid, f in self.models[mid]["files"].items() if f["filename"] == filename]
        return found

    def names(self, mid: str) -> list[str]:
        return sorted(f["filename"] for f in self.models[mid]["files"].values())

    def attach(self, mid: str, upload: dict) -> str | None:
        name = upload["name"]
        if any(name.endswith(end) for end in self.never):
            return None
        uid = upload["id"].rstrip("/").split("/")[-1]  # shrine-tus keeps the last part of the URL
        data = bytes(self.uploads[uid]["data"])
        if any(name.endswith(end) for end in self.corrupt):
            data = data[:-1] + b"?"
        return self.store(mid, name, data)

    def run_jobs(self) -> None:
        now = time.monotonic()
        with self.lock:
            due = [job for job in self.jobs if job[0] <= now]
            self.jobs = [job for job in self.jobs if job[0] > now]
            for _, mid, uploads in due:
                for upload in uploads:
                    self.attach(mid, upload)

    def requests(self, method: str = "", prefix: str = "") -> list[dict]:
        return [e for e in self.log if (not method or e["method"] == method) and e["path"].startswith(prefix)]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:
        pass

    def do_GET(self) -> None:
        self.route("GET")

    def do_HEAD(self) -> None:
        self.route("HEAD")

    def do_POST(self) -> None:
        self.route("POST")

    def do_PATCH(self) -> None:
        self.route("PATCH")

    def do_PUT(self) -> None:
        self.route("PUT")

    def do_DELETE(self) -> None:
        self.route("DELETE")

    def reply(self, status: int, body: bytes = b"", kind: str = API, headers: dict | None = None) -> None:
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        if body:
            self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, status: int, data, headers: dict | None = None) -> None:
        self.reply(status, json.dumps(data).encode(), headers=headers)

    def route(self, method: str) -> None:
        fake: Fake = self.server.fake
        with fake.lock:
            self.handle_one(fake, method)

    def handle_one(self, fake: "Fake", method: str) -> None:
        fake.run_jobs()
        url = urlsplit(self.path)
        path, query = url.path, parse_qs(url.query)
        length = int(self.headers.get("Content-Length") or 0)
        assert length <= 32 << 20
        body = self.rfile.read(length) if length else b""
        if method == "POST" and path == "/oauth/token":
            return self.token(fake, parse_qs(body.decode()))
        scopes = fake.tokens.get(self.headers.get("Authorization", "").removeprefix("Bearer "))
        fake.log.append({
            "method": method, "path": path, "query": query, "scopes": scopes, "body": body,
            "headers": {k.lower(): v for k, v in self.headers.items() if k.lower() != "authorization"},
        })
        if path == "/upload" or path.startswith("/upload/"):
            need = {"upload"}
        elif method in ("GET", "HEAD"):
            need = {"public", "read"}
        elif method == "DELETE":
            need = {"delete"}
        else:
            need = {"write"}
        if scopes is None:
            return self.reply(401)
        if not scopes & need:
            return self.reply(403)
        if path.startswith("/upload"):
            return self.tus(fake, method, path, body)
        parts = path.strip("/").split("/")
        if method in ("GET", "HEAD") and path == "/models":
            return self.list_models(fake, query)
        if method == "GET" and path == "/collections":
            return self.list_collections(fake, query)
        if method == "POST" and path == "/models":
            return self.create_model(fake, body)
        if method == "GET" and len(parts) == 2 and parts[0] == "collections":
            if parts[1] not in fake.collections:
                return self.reply(404, b"Not Found", "text/html")
            return self.json(200, {"@id": f"{EXTERNAL}/collections/{parts[1]}", "@type": "Collection", "name": fake.collections[parts[1]]})
        if parts[0] != "models" or len(parts) < 2 or parts[1] not in fake.models:
            return self.reply(404, b"<html>Not Found</html>", "text/html")
        mid, model = parts[1], fake.models[parts[1]]
        if method == "GET" and len(parts) == 2:
            return self.json(200, {
                "@context": ["https://schema.org/"], "@id": f"{EXTERNAL}/models/{mid}", "@type": "3DModel",
                "name": model["name"], "description": "A synthetic model.", "keywords": model["tags"],
                "isPartOf": [{"@id": f"{EXTERNAL}/collections/{c}", "@type": "Collection"} for c in model["collections"]],
                "spdx:license": {"@type": "spdx:License", "licenseId": "CC0-1.0"},
                "hasPart": [
                    {"@id": f"{EXTERNAL}/models/{mid}/model_files/{fid}", "@type": "3DModel",
                     "name": display(f["filename"]), "encodingFormat": kind(f["filename"])}
                    for fid, f in model["files"].items()
                ],
            })
        if method == "GET" and len(parts) == 4 and parts[2] == "model_files":
            stored = model["files"].get(parts[3])
            if stored is None:
                return self.reply(404, b"Not Found", "text/html")
            return self.json(200, {
                "@id": f"{EXTERNAL}/models/{mid}/model_files/{parts[3]}", "@type": "3DModel",
                "name": display(stored["filename"]), "isPartOf": {"@id": f"{EXTERNAL}/models/{mid}", "@type": "3DModel"},
                "contentUrl": f"{EXTERNAL}/models/{mid}/raw/{quote(stored['filename'], safe='/')}",
                "encodingFormat": kind(stored["filename"]), "contentSize": len(stored["data"]),
            })
        if method in ("GET", "HEAD") and len(parts) >= 4 and parts[2] == "raw":
            wanted = unquote(path.split("/raw/", 1)[1])
            for stored in model["files"].values():
                if stored["filename"] == wanted:
                    return self.reply(200, stored["data"], kind(wanted))
            return self.reply(404, b"<html>Not Found</html>", "text/html")
        if method == "POST" and path == f"/models/{mid}/model_files":
            listed = self.files(body)
            if listed is None:
                return self.reply(400)
            if 400 <= fake.attach_status < 500:
                return self.reply(fake.attach_status)
            if len(listed) == 1 and not fake.attach_status:
                fid = fake.attach(mid, listed[0])  # ModelFilesController#add_single_file runs the job now
                return self.reply(201, headers={"Location": f"/models/{mid}/model_files/{fid}"})
            fake.jobs.append((time.monotonic() + fake.delay, mid, listed))
            return self.reply(fake.attach_status or 202)
        return self.reply(404, b"Not Found", "text/html")

    def files(self, body: bytes) -> list[dict] | None:
        if not self.headers.get("Content-Type", "").startswith(API):
            return None
        listed = json.loads(body).get("files")
        assert all(set(f) == {"id", "name"} for f in listed)
        return listed

    def create_model(self, fake: "Fake", body: bytes) -> None:
        """ModelsController#create: one model for files that are not archives, jobs add the files."""
        listed = self.files(body)
        if not listed:
            return self.reply(400)
        if 400 <= fake.create_status < 500:
            return self.reply(fake.create_status)
        data = json.loads(body)
        mid = fake.add_model(data.get("name") or display(listed[0]["name"]), tags=data.get("keywords") or [])
        fake.jobs.append((time.monotonic() + fake.delay, mid, listed))
        if fake.create_status:
            return self.reply(fake.create_status)
        return self.reply(201, headers={"Location": f"/models/{mid}"})

    def token(self, fake: Fake, form: dict) -> None:
        if form.get("client_id") != ["i"] or form.get("client_secret") != ["s"]:
            return self.json(401, {"error": "invalid_client", "error_description": "TOKEN-DETAIL client"})
        if form.get("grant_type") != ["client_credentials"]:
            return self.json(400, {"error": "unsupported_grant_type"})
        asked = form.get("scope", [""])[0]
        fake.token_requests.append(asked)
        if not set(asked.split()) <= fake.app_scopes:
            return self.json(400, {"error": "invalid_scope", "error_description": "TOKEN-DETAIL The requested scope is invalid."})
        granted = fake.grant or asked
        token = secrets.token_hex(8)
        fake.tokens[token] = set(granted.split())
        return self.json(200, {"access_token": token, "token_type": "Bearer", "expires_in": 7200, "scope": granted, "created_at": 0})

    def tus(self, fake: Fake, method: str, path: str, body: bytes) -> None:
        if self.headers.get("Tus-Resumable") != "1.0.0":
            return self.reply(412)
        if method == "POST" and path == "/upload":
            size = self.headers.get("Upload-Length", "")
            if not size.isdigit():
                return self.reply(400)
            uid = secrets.token_hex(16)
            fake.uploads[uid] = {"length": int(size), "data": bytearray()}
            return self.reply(201, headers={"Location": f"{ELSEWHERE}/upload/{uid}", "Upload-Offset": "0"})
        uid = path.removeprefix("/upload/")
        if method != "PATCH" or uid not in fake.uploads:
            return self.reply(404)
        upload = fake.uploads[uid]
        if self.headers.get("Content-Type") != "application/offset+octet-stream":
            return self.reply(415)
        if self.headers.get("Upload-Offset") != str(len(upload["data"])):
            return self.reply(409)
        if len(upload["data"]) + len(body) > upload["length"]:
            return self.reply(413)
        if fake.patch_status:
            return self.reply(fake.patch_status)
        upload["data"] += body
        return self.reply(204, headers={"Upload-Offset": str(len(upload["data"]))})

    def list_models(self, fake: Fake, query: dict) -> None:
        q = (query.get("q") or [""])[0]
        if "@" in q:  # ModelsController#redirect_search
            return self.reply(302, headers={"Location": f"/follows/new?uri={quote(q)}"})
        found = sorted(fake.models.items(), key=lambda item: item[1]["name"])
        if q:
            found = [(mid, m) for mid, m in found if q.lower() in m["name"].lower()]
        for tag in query.get("tag[]", []):
            found = [(mid, m) for mid, m in found if tag in m["tags"]]
        if "collection" in query:
            cid = query["collection"][0]
            if cid not in fake.collections:
                return self.reply(404, b"Not Found", "text/html")
            found = [(mid, m) for mid, m in found if cid in m["collections"]]
        self.page(found, query, "/models", lambda mid, m: {"@id": f"{EXTERNAL}/models/{mid}", "@type": "3DModel", "name": m["name"]})

    def list_collections(self, fake: Fake, query: dict) -> None:
        found = sorted(fake.collections.items(), key=lambda item: item[1])
        self.page(found, query, "/collections", lambda cid, name: {"@id": f"/collections/{cid}", "name": name})

    def page(self, found: list, query: dict, base: str, member) -> None:
        per_page = self.server.fake.per_page
        page = int((query.get("page") or ["1"])[0])
        pages = max(1, math.ceil(len(found) / per_page))
        shown = found[(page - 1) * per_page : page * per_page]
        view = {"@id": f"{base}?page={page}", "first": f"{base}?page=1", "last": f"{base}?page={pages}"}
        if page < pages:
            view["next"] = f"{base}?page={page + 1}"
        if page > 1:
            view["previous"] = f"{base}?page={page - 1}"
        self.json(200, {"@id": base, "@type": "hydra:Collection", "totalItems": len(found),
                        "member": [member(*item) for item in shown], "view": view})


class ManyfoldServer(ThreadingHTTPServer):
    # File details fan out eight at a time; the default queue of five can reset loopback connects.
    request_queue_size = 32
    fake: Fake


@pytest.fixture
def manyfold(tmp_path, monkeypatch):
    fake = Fake()
    server = ManyfoldServer(("127.0.0.1", 0), Handler)
    server.fake = fake
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    fake.url = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setenv("MODELS_URL", fake.url)
    monkeypatch.setenv("MANYFOLD_CLIENT_ID", "i")
    monkeypatch.setenv("MANYFOLD_CLIENT_SECRET", "s")
    monkeypatch.delenv("MANYFOLD_SAVE_ENABLED", raising=False)
    monkeypatch.delenv("MANYFOLD_SCOPE", raising=False)
    monkeypatch.setattr(services, "_manyfold", None)
    monkeypatch.setattr(core, "WORK", tmp_path)
    monkeypatch.setattr(models, "SAVE_WAIT_SECONDS", 3.0, raising=False)
    monkeypatch.setattr(models, "SAVE_POLL_SECONDS", 0.05, raising=False)
    HOSTS.clear()
    yield fake
    server.shutdown()
    server.server_close()
    assert set(HOSTS) <= {"127.0.0.1"}


@pytest.fixture
def sculta(monkeypatch):
    """Stands in for lab_mcp.sculta.revision_outputs, which the tools lane provides."""
    fake = types.ModuleType("lab_mcp.sculta")
    fake.calls = []
    fake.fail = False
    fake.result = None

    async def revision_outputs(code: str) -> tuple[bytes, bytes]:
        fake.calls.append(code)
        if fake.fail:
            raise core.ToolError("line 2: not a shape")
        if fake.result is not None:
            return fake.result
        digest = hashlib.sha256(code.encode()).digest()
        return MESH + digest, PNG + digest

    fake.revision_outputs = revision_outputs
    monkeypatch.setitem(sys.modules, "lab_mcp.sculta", fake)
    return fake


@pytest.fixture
def saving(monkeypatch):
    monkeypatch.setenv("MANYFOLD_SAVE_ENABLED", "true")


def run(make):
    async def go():
        async def note(request):
            HOSTS.append(request.url.host)

        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=10, event_hooks={"request": [note]}) as client:
            core.set_client(client)
            try:
                return await make()
            finally:
                core.set_client(None)

    return asyncio.run(go())


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def outputs(code: str = SOURCE) -> tuple[bytes, bytes]:
    digest = hashlib.sha256(code.encode()).digest()
    return MESH + digest, PNG + digest


# --- the module ----------------------------------------------------------------


def test_the_three_tools_are_exported_for_registration():
    assert [fn.__name__ for fn in models.MODEL_TOOLS] == ["models_search", "models_get", "models_save"]
    assert all(asyncio.iscoroutinefunction(fn) and fn.__doc__ for fn in models.MODEL_TOOLS)


# --- signing in -------------------------------------------------------------------


def test_generic_route_stays_read_only_and_asks_for_read_even_when_saving_is_on(manyfold, monkeypatch):
    monkeypatch.setenv("MANYFOLD_SAVE_ENABLED", "true")
    monkeypatch.setenv("MANYFOLD_SCOPE", "read write delete upload")
    assert run(lambda: tools.api_call("models", "GET", "/models")).startswith("HTTP 200\n")
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        with pytest.raises(core.ToolError, match="models is read only: GET requests only"):
            run(lambda: tools.api_call("models", method, "/models/abc"))
    assert manyfold.token_requests == ["read"]
    assert [(e["method"], e["path"], e["scopes"]) for e in manyfold.log] == [("GET", "/models", {"read"})]


def test_an_older_manyfold_scope_can_only_narrow_reads(manyfold, monkeypatch):
    monkeypatch.setenv("MANYFOLD_SCOPE", "public write upload")
    manyfold.app_scopes = {"public"}
    assert "0 models" in run(lambda: models.models_search())
    assert manyfold.token_requests == ["public"]
    assert [e["scopes"] for e in manyfold.log] == [{"public"}]


def test_read_token_is_reused_and_a_broader_grant_is_refused(manyfold):
    run(lambda: models.models_search())
    run(lambda: models.models_search(page=2))
    assert manyfold.token_requests == ["read"]
    services._manyfold = None
    manyfold.grant = "read write delete"
    with pytest.raises(core.ToolError, match="more than"):
        run(lambda: models.models_search())
    assert len(manyfold.requests("GET", "/models")) == 2


def test_sign_in_refusal_guides_the_owner_without_echoing_manyfold(manyfold):
    manyfold.app_scopes = {"write", "upload"}
    with pytest.raises(core.ToolError) as caught:
        run(lambda: models.models_search(query="bracket"))
    message = str(caught.value)
    assert "invalid_scope" in message and "'read'" in message
    assert "clusters/lab/manyfold/README.md#sculta-revisions" in message
    assert "TOKEN-DETAIL" not in message
    assert manyfold.log == []


def test_wrong_client_is_named_without_the_answer(manyfold, monkeypatch):
    monkeypatch.setenv("MANYFOLD_CLIENT_SECRET", "wrong")
    with pytest.raises(core.ToolError) as caught:
        run(lambda: models.models_get("bcdfghjklmnp"))
    assert "invalid_client" in str(caught.value) and "TOKEN-DETAIL" not in str(caught.value)
    assert "wrong" not in str(caught.value)


# --- models_search -----------------------------------------------------------------


def test_search_by_name_tags_and_collection_name_one_page_at_a_time(manyfold):
    parts = manyfold.add_collection("Printer parts")
    manyfold.add_collection("Kitchen")
    for name in ("Bracket A", "Bracket B", "Bracket C"):
        manyfold.add_model(name, tags=["sculta", "pla"], collections=[parts])
    manyfold.add_model("Bracket D", tags=["pla"], collections=[parts])
    manyfold.add_model("Bracket E", tags=["sculta", "pla"])
    manyfold.per_page = 2

    first = run(lambda: models.models_search(query="bracket", tags="sculta, pla", collection="printer parts"))
    assert "3 models" in first and "page 1 of 2" in first
    assert re.search(r"^- Bracket A  \[id [b-z0-9]{12}\]$", first, re.M)
    assert "Bracket B" in first and "Bracket C" not in first and "Bracket D" not in first
    assert "page=2" in first

    second = run(lambda: models.models_search(query="bracket", tags=["sculta", "pla"], collection=parts, page=2))
    assert "Bracket C" in second and "Bracket A" not in second and "last page" in second

    searched = manyfold.requests("GET", "/models")
    assert [e["query"] for e in searched] == [
        {"page": ["1"], "q": ["bracket"], "tag[]": ["sculta", "pla"], "collection": [parts]},
        {"page": ["2"], "q": ["bracket"], "tag[]": ["sculta", "pla"], "collection": [parts]},
    ]
    assert all(e["method"] == "GET" and e["scopes"] == {"read"} for e in manyfold.log)
    assert not any("order" in e["query"] for e in manyfold.log)


def test_search_with_an_unknown_or_ambiguous_collection_says_so(manyfold):
    manyfold.add_collection("Twins")
    manyfold.add_collection("twins")
    with pytest.raises(core.ToolError, match="no collection"):
        run(lambda: models.models_search(collection="Garden"))
    with pytest.raises(core.ToolError, match="more than one collection"):
        run(lambda: models.models_search(collection="TWINS"))
    assert manyfold.requests("GET", "/models") == []


def test_search_that_manyfold_redirects_is_reported_and_not_followed(manyfold):
    with pytest.raises(core.ToolError, match="redirect"):
        run(lambda: models.models_search(query="someone@example.test"))
    assert [e["path"] for e in manyfold.log] == ["/models"]


def test_search_rejects_a_page_below_one(manyfold):
    with pytest.raises(core.ToolError, match="page"):
        run(lambda: models.models_search(page=0))
    assert manyfold.log == []


# --- models_get --------------------------------------------------------------------


def test_get_lists_real_file_names_sizes_and_revisions_newest_first(manyfold):
    mid = manyfold.add_model("Bracket", tags=["sculta"], files=[
        ("sub dir/My Part #1.stl", b"solid synthetic\n"),
        (f"bracket.{OLD}.sculta.txt", b"cube(10)"),
        (f"bracket.{OLD}.3mf", MESH),
        (f"bracket.{OLD}.png", PNG),
        (f"bracket.{NEWER}.sculta.txt", b"cube(12)"),
        (f"bracket.{NEWER}.3mf", MESH),
    ])
    text = run(lambda: models.models_get(mid))
    assert text.startswith(f"Bracket  [id {mid}]")
    assert f"{EXTERNAL}/models/{mid}" in text
    assert "sub dir/My Part #1.stl" in text and "16 bytes" in text
    assert "sculta" in text and "CC0-1.0" in text
    newer, older = text.index(f"- {NEWER}"), text.index(f"- {OLD}")
    assert newer < older
    assert f"[file {manyfold.file_id(mid, f'bracket.{NEWER}.sculta.txt')}]" in text
    assert "preview missing" in text[newer:older]
    assert all(e["method"] == "GET" and "/raw/" not in e["path"] for e in manyfold.log)


def test_revision_view_groups_across_file_pages_before_sorting_and_stays_bounded(manyfold):
    # The newest revision spans three different ordinary file pages.
    files = [(f"bracket.{OLD}.sculta.txt", b"old"), (f"bracket.{OLD}.3mf", MESH), (f"bracket.{OLD}.png", PNG)]
    files += [(f"other-{i}.stl", b"") for i in range(46)]
    files += [(f"bracket.{NEWER}.sculta.txt", b"new"), (f"bracket.{NEWER}.3mf", MESH)]
    files += [(f"more-{i}.obj", b"") for i in range(100)]
    files += [(f"bracket.{NEWER}.png", PNG)]
    mid = manyfold.add_model("Bracket", files=files)
    text = run(lambda: models.models_get(mid))
    newer, older = text.index(f"- {NEWER}"), text.index(f"- {OLD}")
    for suffix in ("sculta.txt", "3mf", "png"):
        assert f"[file {manyfold.file_id(mid, f'bracket.{NEWER}.{suffix}')}]" in text[newer:older]
    assert "missing" not in text[newer:older]
    assert "Files 1-50" in text and "more-0.obj" not in text
    requests = manyfold.requests("GET", f"/models/{mid}/model_files/")
    assert 1 <= len(requests) <= 100 and len({r["path"] for r in requests}) == len(requests)


def test_get_gives_the_exact_source_and_a_workspace_copy(manyfold, tmp_path):
    mid = manyfold.add_model("Bracket", files=[(f"bracket.{NEWER}.sculta.txt", SOURCE.encode())])
    fid = manyfold.file_id(mid, f"bracket.{NEWER}.sculta.txt")
    text = run(lambda: models.models_get(mid, file=fid))
    assert f"----- source begins on the next line -----\n{SOURCE}----- source ended -----" in text
    assert sha(SOURCE.encode()) in text
    assert f'models_save(name=' in text and f'model_id="{mid}"' in text
    saved, = tmp_path.iterdir()
    assert saved.read_bytes() == SOURCE.encode()
    raw, = manyfold.requests("GET", f"/models/{mid}/raw/")
    assert raw["path"] == f"/models/{mid}/raw/bracket.{NEWER}.sculta.txt"


def test_get_marks_a_source_without_a_final_newline(manyfold):
    mid = manyfold.add_model("Plate", files=[(f"plate.{NEWER}.sculta.txt", b"cube(1)")])
    text = run(lambda: models.models_get(mid, file=f"plate.{NEWER}.sculta.txt"))
    assert "-----\ncube(1)\n[the source does not end with a newline]\n----- source ended -----" in text


def test_get_fetches_a_file_by_name_with_spaces_and_hash_safely(manyfold, tmp_path):
    mid = manyfold.add_model("Part", files=[("sub dir/My Part #1.stl", b"solid synthetic\n")])
    text = run(lambda: models.models_get(mid, file="sub dir/My Part #1.stl"))
    raw, = manyfold.requests("GET", f"/models/{mid}/raw/")
    assert raw["path"] == f"/models/{mid}/raw/sub%20dir/My%20Part%20%231.stl"
    saved, = tmp_path.iterdir()
    assert saved.read_bytes() == b"solid synthetic\n"
    assert "/files/" in text and saved.name in text
    assert sha(b"solid synthetic\n") in text


@pytest.mark.parametrize("overlap", [False, True])
def test_same_basename_sources_keep_independent_links_and_hashes(tmp_path, monkeypatch, overlap):
    from starlette.testclient import TestClient
    from lab_mcp import app

    names = ["first/design.sculta.txt", "second/design.sculta.txt"]
    payload = [b"body = box(1, 2, 3)\n", b"body = box(4, 5, 6)\n"]
    mid = "aaaa0000bbbb"

    async def go():
        ready = [asyncio.Event(), asyncio.Event()]
        release = [asyncio.Event(), asyncio.Event()]

        class Stream(httpx.AsyncByteStream):
            def __init__(self, i):
                self.i = i

            async def __aiter__(self):
                ready[self.i].set()
                await release[self.i].wait()
                yield payload[self.i]

        async def reply(request):
            assert request.url.host == "127.0.0.1"
            i = 0 if request.url.path.endswith(names[0]) else 1
            return httpx.Response(200, stream=Stream(i))

        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            monkeypatch.setattr(core, "client", lambda: client)
            first = asyncio.create_task(models.models_get(mid, names[0]))
            await asyncio.wait_for(ready[0].wait(), 2)
            if overlap:
                second = asyncio.create_task(models.models_get(mid, names[1]))
                await asyncio.wait_for(ready[1].wait(), 2)
            release[0].set()
            a = await asyncio.wait_for(first, 2)
            release[1].set()
            b = await asyncio.wait_for(second if overlap else models.models_get(mid, names[1]), 2)
            return a, b

    async def headers():
        return {}

    monkeypatch.setattr(core, "WORK", tmp_path)
    monkeypatch.setattr(models, "_origin", lambda: "http://127.0.0.1")
    monkeypatch.setattr(services, "_manyfold_headers", headers)
    token = "fixture-transfer-token-123456"
    monkeypatch.setenv("MCP_TOKEN", token)
    answers = asyncio.run(go())
    paths = [answer.split("/files/", 1)[1].splitlines()[0] for answer in answers]
    assert len(set(paths)) == 2
    with TestClient(app.build_app()) as client:
        for path, answer, source, original in zip(paths, answers, payload, names):
            assert path.endswith(".txt") and mid not in path and "design" not in path
            assert original in answer and source.decode() in answer and sha(source) in answer
            read = client.get(f"/files/{path}", headers={"Authorization": f"Bearer {token}"})
            assert read.status_code == 200 and read.content == source
    assert {p.name for p in tmp_path.iterdir()} == set(paths)


def test_get_refuses_a_file_over_the_limit_and_keeps_no_part(manyfold, tmp_path, monkeypatch):
    monkeypatch.setattr(core, "MAX_FILE_BYTES", 10)
    mid = manyfold.add_model("Big", files=[("big.stl", b"x" * 64)])
    with pytest.raises(core.ToolError, match="limit"):
        run(lambda: models.models_get(mid, file="big.stl"))
    assert list(tmp_path.iterdir()) == []


def test_get_says_when_a_model_or_file_is_not_there(manyfold):
    mid = manyfold.add_model("Part")
    with pytest.raises(core.ToolError, match="no model"):
        run(lambda: models.models_get("bcdfghjklmnp"))
    with pytest.raises(core.ToolError, match="no file"):
        run(lambda: models.models_get(mid, file="missing.stl"))


@pytest.mark.parametrize("bad", ["http://elsewhere.example.test/models/abc", "../admin", "abc/def", "a b", ""])
def test_model_ids_must_be_plain_ids(manyfold, bad):
    with pytest.raises(core.ToolError, match="model_id"):
        run(lambda: models.models_get(bad))
    assert manyfold.log == [] and manyfold.token_requests == []


@pytest.mark.parametrize("bad", ["../secret.stl", "a/../b.stl", "/abs.stl", "dir//x.stl"])
def test_file_names_cannot_leave_the_model(manyfold, bad):
    mid = manyfold.add_model("Part")
    with pytest.raises(core.ToolError, match="file"):
        run(lambda: models.models_get(mid, file=bad))
    assert manyfold.log == []


# --- models_save: before anything is written -------------------------------------------


def test_save_is_off_unless_switched_on_and_then_sends_nothing(manyfold, sculta, monkeypatch):
    for value in (None, "", "1", "yes", "false"):
        if value is None:
            monkeypatch.delenv("MANYFOLD_SAVE_ENABLED", raising=False)
        else:
            monkeypatch.setenv("MANYFOLD_SAVE_ENABLED", value)
        with pytest.raises(core.ToolError, match="MANYFOLD_SAVE_ENABLED") as caught:
            run(lambda: models.models_save(name="Bracket", code=SOURCE))
        assert "README.md#sculta-revisions" in str(caught.value)
    assert manyfold.log == [] and manyfold.token_requests == [] and sculta.calls == []


def test_invalid_source_or_outputs_write_nothing(manyfold, sculta, saving):
    sculta.fail = True
    with pytest.raises(core.ToolError, match="not a shape"):
        run(lambda: models.models_save(name="Bracket", code=SOURCE))
    sculta.fail = False
    for result in [(b"", PNG), (MESH, b"GIF89a"), ("text", PNG)]:
        sculta.result = result
        with pytest.raises(core.ToolError, match="nothing was saved"):
            run(lambda: models.models_save(name="Bracket", code=SOURCE))
    for name, code in [("", SOURCE), ("Bracket", "   "), ("x" * 201, SOURCE)]:
        with pytest.raises(core.ToolError):
            run(lambda: models.models_save(name=name, code=code))
    assert manyfold.log == [] and manyfold.token_requests == []


def test_save_without_sculta_in_the_build_writes_nothing(manyfold, saving, monkeypatch):
    monkeypatch.setitem(sys.modules, "lab_mcp.sculta", None)
    with pytest.raises(core.ToolError, match="Sculta is not part of this"):
        run(lambda: models.models_save(name="Bracket", code=SOURCE))
    assert manyfold.log == [] and manyfold.token_requests == []


def test_a_save_that_cannot_read_back_writes_nothing(manyfold, sculta, saving):
    manyfold.app_scopes = {"write", "upload"}
    with pytest.raises(core.ToolError, match="'read'"):
        run(lambda: models.models_save(name="Bracket", code=SOURCE))
    assert manyfold.token_requests == ["read"] and manyfold.log == []


def test_tags_only_go_on_a_new_model(manyfold, sculta, saving):
    mid = manyfold.add_model("Bracket")
    with pytest.raises(core.ToolError, match="tags"):
        run(lambda: models.models_save(name="Bracket", code=SOURCE, model_id=mid, tags=["sculta"]))
    assert manyfold.log == [] and manyfold.token_requests == []


def test_missing_write_scope_stops_before_any_upload_and_never_widens(manyfold, sculta, saving):
    manyfold.app_scopes = {"read"}
    with pytest.raises(core.ToolError) as caught:
        run(lambda: models.models_save(name="Bracket", code=SOURCE))
    message = str(caught.value)
    assert "invalid_scope" in message and "'write upload'" in message
    assert "README.md#sculta-revisions" in message and "TOKEN-DETAIL" not in message
    assert manyfold.token_requests == ["read", "write upload"]
    assert manyfold.log == [] and manyfold.models == {}


def test_a_taken_name_stops_before_any_write(manyfold, sculta, saving, monkeypatch):
    mid = manyfold.add_model("Bracket", files=[(f"bracket.{NEWER}.png", PNG)])
    monkeypatch.setattr(models, "_revision_tag", lambda: NEWER)
    with pytest.raises(core.ToolError, match="already has a file named") as caught:
        run(lambda: models.models_save(name="Bracket", code=SOURCE, model_id=mid))
    assert "nothing was written" in str(caught.value)
    assert manyfold.names(mid) == [f"bracket.{NEWER}.png"]
    assert manyfold.models[mid]["files"][manyfold.file_id(mid, f"bracket.{NEWER}.png")]["data"] == PNG
    assert manyfold.requests(prefix="/upload") == [] and manyfold.requests("POST") == []
    assert manyfold.token_requests == ["read"]


def test_save_to_a_model_that_is_not_there_writes_nothing(manyfold, sculta, saving):
    with pytest.raises(core.ToolError, match="no model"):
        run(lambda: models.models_save(name="Bracket", code=SOURCE, model_id="bcdfghjklmnp"))
    assert manyfold.requests(prefix="/upload") == [] and "write upload" not in manyfold.token_requests


# --- models_save: writing and reading back ----------------------------------------------


def test_save_makes_a_new_model_with_tus_uploads_and_verifies_every_file(manyfold, sculta, saving):
    manyfold.delay = 0.2
    out = run(lambda: models.models_save(name="Wall bracket", code=SOURCE, tags=["sculta"]))
    mid, = manyfold.models
    model = manyfold.models[mid]
    rev = REV.search(manyfold.names(mid)[0]).group()
    source, mesh, preview = (f"wall-bracket.{rev}.{end}" for end in ("sculta.txt", "3mf", "png"))
    stored = {f["filename"]: f["data"] for f in model["files"].values()}
    assert stored == {source: SOURCE.encode(), mesh: outputs()[0], preview: outputs()[1]}
    assert model["name"] == "Wall bracket" and model["tags"] == ["sculta"]
    assert sculta.calls == [SOURCE]

    uploads = manyfold.requests(prefix="/upload")
    assert [e["method"] for e in uploads] == ["POST", "PATCH"] * 3
    assert all(e["scopes"] == {"write", "upload"} and e["headers"]["tus-resumable"] == "1.0.0" for e in uploads)
    assert [int(e["headers"]["upload-length"]) for e in uploads[::2]] == [len(stored[n]) for n in (source, mesh, preview)]
    assert all(e["headers"]["content-type"] == "application/offset+octet-stream" and e["headers"]["upload-offset"] == "0" for e in uploads[1::2])
    uids = [e["path"].removeprefix("/upload/") for e in uploads[1::2]]
    create, = manyfold.requests("POST", "/models")
    assert create["path"] == "/models" and create["scopes"] == {"write", "upload"}
    assert create["headers"]["content-type"].startswith(API) and create["headers"]["accept"].startswith(API)
    body = json.loads(create["body"])
    assert body == {
        "name": "Wall bracket", "keywords": ["sculta"],
        "files": [{"id": f"{manyfold.url}/upload/{uid}", "name": name} for uid, name in zip(uids, (source, mesh, preview))],
    }
    reads = [e for e in manyfold.log if e["method"] in ("GET", "HEAD")]
    assert reads and all(e["scopes"] == {"read"} for e in reads)
    assert sorted(manyfold.token_requests) == ["read", "write upload"]

    assert f"[id {mid}]" in out and rev in out and "new model" in out
    for name, data in stored.items():
        assert name in out and sha(data) in out
        assert f"[file {manyfold.file_id(mid, name)}]" in out
    assert f"{EXTERNAL}/models/{mid}" in out
    assert SOURCE not in out


def test_save_appends_a_revision_and_leaves_the_model_s_files_alone(manyfold, sculta, saving):
    mid = manyfold.add_model("Bracket", files=[("bracket.stl", b"solid old\n"), (f"bracket.{OLD}.sculta.txt", b"old")])
    before = {fid: (f["filename"], f["data"]) for fid, f in manyfold.models[mid]["files"].items()}
    out = run(lambda: models.models_save(name="Bracket", code=SOURCE, model_id=mid))
    files = manyfold.models[mid]["files"]
    assert len(files) == 5 and len(manyfold.models) == 1
    assert {fid: (files[fid]["filename"], files[fid]["data"]) for fid in before} == before
    posts = manyfold.requests("POST")
    assert [e["path"] for e in posts if not e["path"].startswith("/upload")] == [f"/models/{mid}/model_files"]
    assert set(json.loads(posts[-1]["body"])) == {"files"}
    first_upload = manyfold.log.index(manyfold.requests(prefix="/upload")[0])
    checks = [i for i, e in enumerate(manyfold.log) if e["method"] == "HEAD"]
    assert len(checks) == 3 and max(checks) < first_upload
    assert "added to the existing model" in out and f"[id {mid}]" in out


def test_repeated_and_concurrent_saves_add_separate_revisions(manyfold, sculta, saving):
    mid = manyfold.add_model("Bracket")
    async def save():
        return await models.models_save(name="Bracket", code=SOURCE, model_id=mid)

    first, busy = run(lambda: asyncio.gather(save(), save(), return_exceptions=True))
    assert isinstance(busy, core.ToolError) and "busy" in str(busy)
    assert len(manyfold.names(mid)) == 3
    second, third = run(save), run(save)
    names = manyfold.names(mid)
    assert len(names) == 9 == len(set(names))
    assert len({REV.search(n).group() for n in names}) == 3
    assert all(out.startswith("Saved revision") for out in (first, second, third))
    assert manyfold.token_requests.count("write upload") == 3
    assert len(manyfold.models) == 1


def test_a_late_import_is_waited_for(manyfold, sculta, saving):
    manyfold.delay = 0.5
    assert run(lambda: models.models_save(name="Bracket", code=SOURCE)).startswith("Saved revision")


@pytest.mark.parametrize("phase", ["auth", "read"])
def test_verify_deadline_cancels_the_stalled_step_and_preserves_verified_files(monkeypatch, phase):
    parts = [models._Part(role, name, body) for role, name, body in (
        ("source", "bracket.sculta.txt", b"source"), ("mesh", "bracket.3mf", MESH), ("preview", "bracket.png", PNG),
    )]
    requests, cancelled = [], []
    monkeypatch.setattr(models, "SAVE_WAIT_SECONDS", 0.02)

    async def stall():
        try:
            await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            cancelled.append(phase)
            raise

    async def auth():
        if phase == "auth" and requests:
            await stall()
        return {}

    async def read(method, path, headers, **kwargs):
        requests.append(path)
        if path.endswith(".sculta.txt"):
            return 200, httpx.Headers(), parts[0].data
        await stall()
        return 404, httpx.Headers(), b""

    monkeypatch.setattr(services, "_manyfold_headers", auth)
    monkeypatch.setattr(models, "_request", read)
    asyncio.run(models._verify("aaaa0000bbbb", parts))
    assert cancelled == [phase]
    assert len(requests) == (1 if phase == "auth" else 2)
    assert [part.state for part in parts] == ["verified", "pending", "pending"]
    assert all("deadline" in part.note for part in parts[1:])


def test_verified_save_does_not_wait_for_optional_model_facts(manyfold, sculta, saving, monkeypatch):
    cancelled = []
    monkeypatch.setattr(models, "SAVE_WAIT_SECONDS", 0.3)

    async def stall(*args):
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return "unused", "wrong name"

    monkeypatch.setattr(models, "_model_facts", stall)
    text = run(lambda: models.models_save("Bracket", SOURCE))
    assert cancelled == [True]
    assert "as a new model 'Bracket'" in text and text.count(": verified,") == 3
    assert "wrong name" not in text


def test_an_import_that_does_not_finish_is_pending_not_saved(manyfold, sculta, saving, monkeypatch):
    monkeypatch.setattr(models, "SAVE_WAIT_SECONDS", 0.4)
    manyfold.never = {".png"}
    with pytest.raises(core.ToolError) as caught:
        run(lambda: models.models_save(name="Bracket", code=SOURCE))
    message = str(caught.value)
    mid, = manyfold.models
    rev = REV.search(manyfold.names(mid)[0]).group()
    assert message.startswith("NOT SAVED") and f"[id {mid}]" in message and rev in message
    assert re.search(rf"preview bracket\.{rev}\.png: pending", message)
    assert re.search(rf"source bracket\.{rev}\.sculta\.txt: verified", message)
    assert re.search(rf"mesh bracket\.{rev}\.3mf: verified", message)
    assert f'model_id="{mid}"' in message and "models_get" in message
    assert len(manyfold.requests("POST", "/models")) == 1 and len(manyfold.models) == 1
    assert SOURCE not in message


def test_changed_bytes_are_a_mismatch_not_a_save(manyfold, sculta, saving):
    manyfold.corrupt = {".3mf"}
    with pytest.raises(core.ToolError) as caught:
        run(lambda: models.models_save(name="Bracket", code=SOURCE))
    message = str(caught.value)
    assert message.startswith("NOT SAVED")
    assert re.search(r"mesh \S+\.3mf: MISMATCH", message)
    assert len(manyfold.requests("POST", "/models")) == 1


def test_a_failed_upload_adds_nothing(manyfold, sculta, saving):
    manyfold.patch_status = 500
    with pytest.raises(core.ToolError, match="Nothing was added") as caught:
        run(lambda: models.models_save(name="Bracket", code=SOURCE))
    assert str(caught.value).startswith("NOT SAVED")
    assert manyfold.models == {} and manyfold.requests("POST", "/models") == []
    assert len(manyfold.requests("PATCH")) == 1
    assert SOURCE not in str(caught.value)


def test_a_refused_attach_adds_nothing_and_is_not_retried(manyfold, sculta, saving):
    mid = manyfold.add_model("Bracket")
    manyfold.attach_status = 403
    with pytest.raises(core.ToolError, match="Nothing was added") as caught:
        run(lambda: models.models_save(name="Bracket", code=SOURCE, model_id=mid))
    assert "HTTP 403" in str(caught.value)
    assert len(manyfold.requests("POST", f"/models/{mid}/model_files")) == 1
    assert manyfold.names(mid) == []


def test_a_refused_new_model_adds_nothing(manyfold, sculta, saving):
    manyfold.create_status = 422
    with pytest.raises(core.ToolError, match="Nothing was added"):
        run(lambda: models.models_save(name="Bracket", code=SOURCE))
    assert manyfold.models == {} and len(manyfold.requests("POST", "/models")) == 1


def test_an_unclear_answer_for_a_new_model_is_unknown_and_not_retried(manyfold, sculta, saving):
    manyfold.create_status = 500
    with pytest.raises(core.ToolError) as caught:
        run(lambda: models.models_save(name="Bracket", code=SOURCE))
    message = str(caught.value)
    assert message.startswith("UNKNOWN") and "HTTP 500" in message
    assert REV.search(message) and "models_search" in message
    assert len(manyfold.requests("POST", "/models")) == 1 and len(manyfold.models) == 1
    assert [e for e in manyfold.log if e["method"] in ("GET", "HEAD")] == []


def test_an_unclear_answer_for_an_explicit_model_is_settled_by_reading_back(manyfold, sculta, saving):
    mid = manyfold.add_model("Bracket")
    manyfold.attach_status = 500
    manyfold.delay = 0.1
    out = run(lambda: models.models_save(name="Bracket", code=SOURCE, model_id=mid))
    assert out.startswith("Saved revision") and "HTTP 500" in out
    assert len(manyfold.requests("POST", f"/models/{mid}/model_files")) == 1
    assert len(manyfold.names(mid)) == 3


def test_the_write_token_is_fresh_for_each_save_and_never_reused_for_reads(manyfold, sculta, saving):
    run(lambda: models.models_save(name="Bracket", code=SOURCE))
    run(lambda: models.models_search())
    run(lambda: models.models_save(name="Bracket", code=SOURCE))
    assert manyfold.token_requests.count("write upload") == 2
    assert manyfold.token_requests.count("read") == 1
    write_used = [e for e in manyfold.log if e["scopes"] == {"write", "upload"}]
    assert {e["method"] for e in write_used} == {"POST", "PATCH"}
    assert all(e["path"] == "/models" or e["path"].startswith("/upload") for e in write_used)
    assert not any(e["method"] in ("PUT", "DELETE") for e in manyfold.log)
