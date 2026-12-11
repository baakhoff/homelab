"""Pull every record from the lab's services and send it, raw, to Kafka.

One DAG per source system, one task per API endpoint. Each run takes a full
snapshot: every record the endpoint lists, each as its own Kafka message on
the source's topic (raw.<source>), and ClickHouse stores them in
raw.<source>. The record is sent exactly as the API returned it, inside a
small envelope that says where and when it came from:

    {"source": "firefly", "endpoint": "accounts", "extracted_at": "...",
     "run_id": "...", "id": "12", "record": {...the API's JSON...},
     "sensitive": false, "sensitive_kinds": [], "sensitive_fingerprints": []}

The record is as the API returned it except for secrets and identity
numbers - a card, a key, a password - which are masked first, and listed in
the three `sensitive` fields (sensitive.py, ../sensitive.md).

Full snapshots rather than "what changed since": the household's data is
small, every API here can list everything, and a snapshot also records
deletions - a record that stops appearing was deleted. The ods layer keeps
the latest version of each record (pipelines/dbt/). The one exception is
Dawarich's location points, read by time window - see _dawarich_pages.

Credentials come from the airflow-sources Secret as environment variables;
nothing here holds one. Firefly needs none: the broker adds its token
(clusters/lab/firefly-broker/).
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pendulum
import requests
from airflow.sdk import dag, task

# Secrets and identity numbers masked before anything leaves for Kafka -
# sensitive.py beside this file. Airflow puts the DAG folder, pipelines/, on
# the import path, not dags/, so the directory this file is in goes on first.
import sys  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from sensitive import mask_record  # noqa: E402

KAFKA_BOOTSTRAP = "kafka.data.svc.cluster.local:9092"
PAGE_SIZE = 100
TIMEOUT = 60


def _json(r: requests.Response, key: str | None, url: str):
    """The response's JSON, after checking it is the list this pager expects.

    A wrong path or a lost login does not always fail loudly: Paperless
    answered a path without its trailing slash with a redirect to the login
    page, requests followed it, and the pager read "no records" out of the
    login page - a green task with nothing in it, every run, on the first
    day. Anything that is not the expected shape is an error here instead.
    """
    r.raise_for_status()
    if r.history:
        raise RuntimeError(f"{url} redirected to {r.url} - wrong path, or the login was lost")
    try:
        body = r.json()
    except ValueError:
        raise RuntimeError(f"{url} did not answer JSON (content-type {r.headers.get('content-type')})")
    if key is None:
        if not isinstance(body, list):
            raise RuntimeError(f"{url} answered {type(body).__name__}, expected a list")
    elif not isinstance(body, dict) or not isinstance(body.get(key), list):
        raise RuntimeError(f"{url} answered without a '{key}' list")
    return body


def _firefly_pages(session: requests.Session, url: str):
    """JSON:API, page numbers, meta.pagination.total_pages."""
    page = 1
    while True:
        r = session.get(url, params={"page": page, "limit": PAGE_SIZE}, timeout=TIMEOUT)
        body = _json(r, "data", url)
        yield from body["data"]
        total = body.get("meta", {}).get("pagination", {}).get("total_pages", 1)
        if page >= total:
            return
        page += 1


def _vikunja_pages(session: requests.Session, url: str):
    """A bare JSON list per page; the page count is in a response header."""
    page = 1
    while True:
        r = session.get(url, params={"page": page, "per_page": PAGE_SIZE}, timeout=TIMEOUT)
        yield from _json(r, None, url)
        total = int(r.headers.get("x-pagination-total-pages", "1") or 1)
        if page >= total:
            return
        page += 1


def _mealie_pages(session: requests.Session, url: str):
    """{"items": [...], "total_pages": n}."""
    page = 1
    while True:
        r = session.get(url, params={"page": page, "perPage": PAGE_SIZE}, timeout=TIMEOUT)
        body = _json(r, "items", url)
        yield from body["items"]
        if page >= body.get("total_pages", 1):
            return
        page += 1


def _paperless_pages(session: requests.Session, url: str):
    """Django REST framework: {"results": [...], "next": url-or-null}.

    Django wants the trailing slash: without it the answer is a redirect to
    the login page, not to the slashed path.
    """
    next_url, params = url.rstrip("/") + "/", {"page_size": PAGE_SIZE}
    while next_url:
        r = session.get(next_url, params=params, timeout=TIMEOUT)
        body = _json(r, "results", next_url)
        yield from body["results"]
        next_url, params = body.get("next"), None


# SparkyFitness has no "list everything" endpoints: the diary is read by
# date. A range from before the first possible entry to tomorrow is the
# whole diary, in one request per endpoint. Exercise history is the one
# paged endpoint. Everything is the API key's own account - README in
# clusters/lab/sparkyfitness/.
SPARKY_FIRST_DAY = "2000-01-01"


def _sparkyfitness_pages(session: requests.Session, url: str):
    """Date ranges in the path or the query, and one paged history."""
    tomorrow = (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat()
    if url.endswith("/v2/exercise-entries/history"):
        page = 1
        while True:
            r = session.get(url, params={"page": page, "pageSize": PAGE_SIZE}, timeout=TIMEOUT)
            body = _json(r, "sessions", url)
            yield from body["sessions"]
            if not body.get("pagination", {}).get("hasMore"):
                return
            page += 1
    elif url.endswith("/sleep"):
        r = session.get(url, params={"startDate": SPARKY_FIRST_DAY, "endDate": tomorrow}, timeout=TIMEOUT)
        yield from _json(r, None, url)
    else:
        full = f"{url}/{SPARKY_FIRST_DAY}/{tomorrow}"
        yield from _json(session.get(full, timeout=TIMEOUT), None, full)


# Dawarich's points are the one endpoint here not taken whole: years of
# location history is millions of points. Each run reads the points recorded
# in the last DAWARICH_POINTS_DAYS days instead - long enough for a phone
# that was offline for most of a week to have uploaded - and the ods model
# keeps each point once. A Google Timeline import fills in years at once, all older than
# that: trigger the DAG with {"points_since": "2000-01-01"} afterwards to
# send everything (README in clusters/lab/dawarich/).
DAWARICH_POINTS_DAYS = 7
DAWARICH_POINTS_PAGE = 5000


def _dawarich_pages(session: requests.Session, url: str, params: dict):
    """Page numbers, X-Total-Pages; points by time window, the rest whole."""
    now = datetime.now(timezone.utc)
    if url.endswith("/points"):
        since = params.get("points_since") or (now - timedelta(days=DAWARICH_POINTS_DAYS)).date().isoformat()
        # Oldest first, so points arriving during the run land on the last
        # page instead of shifting every page under the reader.
        query = {"start_at": since, "end_at": (now + timedelta(days=1)).date().isoformat(),
                 "order": "asc", "per_page": DAWARICH_POINTS_PAGE}
    elif url.endswith("/visits"):
        query = {"start_at": "2000-01-01", "end_at": (now + timedelta(days=1)).date().isoformat(),
                 "per_page": 500}
    elif url.endswith("/places"):
        query = {"filter": "all", "per_page": 500}
    else:
        yield from _json(session.get(url, timeout=TIMEOUT), None, url)
        return
    page = 1
    while True:
        r = session.get(url, params={**query, "page": page}, timeout=TIMEOUT)
        yield from _json(r, None, url)
        total = int(r.headers.get("x-total-pages", "1") or 1)
        if page >= total:
            return
        page += 1


def _outline_pages(session: requests.Session, url: str):
    """Outline's RPC-style API: every list is a POST with offset and limit
    in the body, answering {"data": [...], "pagination": {...}}. A page
    shorter than the limit is the last one. Documents come with their
    Markdown text.
    """
    offset = 0
    while True:
        r = session.post(url, json={"offset": offset, "limit": PAGE_SIZE}, timeout=TIMEOUT)
        items = _json(r, "data", url)["data"]
        yield from items
        if len(items) < PAGE_SIZE:
            return
        offset += PAGE_SIZE


def _immich_pages(session: requests.Session, url: str):
    """No paging: each endpoint answers in one go. server/statistics is one
    object, and what is kept is its per-user breakdown - photos, videos and
    bytes for each account; admin/users is a list.
    """
    r = session.get(url, timeout=TIMEOUT)
    if url.endswith("/server/statistics"):
        yield from _json(r, "usageByUser", url)["usageByUser"]
    else:
        yield from _json(r, None, url)


def _plex_pages(session: requests.Session, url: str):
    """Plex answers {"MediaContainer": {...}} with the records in its
    "Metadata" list (watch history) or its "Directory" list (libraries); an
    empty container has neither. Paged with X-Plex-Container-Start and
    -Size; a page shorter than asked for is the last.
    """
    start = 0
    while True:
        r = session.get(url, params={"X-Plex-Container-Start": start,
                                     "X-Plex-Container-Size": PAGE_SIZE}, timeout=TIMEOUT)
        r.raise_for_status()
        try:
            container = r.json()["MediaContainer"]
        except (ValueError, KeyError, TypeError):
            raise RuntimeError(f"{url} did not answer a Plex MediaContainer")
        items = container.get("Metadata") or container.get("Directory") or []
        yield from items
        if len(items) < PAGE_SIZE:
            return
        start += PAGE_SIZE


def _records_pages(session: requests.Session, url: str):
    """A plain list, or {"page", "pageSize", "totalRecords", "records": [...]}
    by page number - an API whose list endpoints answer whole and ignore the
    paging parameters, and whose long ones page.
    """
    page = 1
    while True:
        r = session.get(url, params={"page": page, "pageSize": PAGE_SIZE}, timeout=TIMEOUT)
        r.raise_for_status()
        try:
            body = r.json()
        except ValueError:
            raise RuntimeError(f"{url} did not answer JSON")
        if isinstance(body, list):
            yield from body
            return
        if not isinstance(body, dict) or not isinstance(body.get("records"), list):
            raise RuntimeError(f"{url} answered neither a list nor a page of records")
        yield from body["records"]
        if page * PAGE_SIZE >= body.get("totalRecords", 0):
            return
        page += 1


def _offset_pages(session: requests.Session, url: str):
    """{"data": [...], "total": n}, paged by row offset ("start") and page
    size ("length"); without a length such an API answers everything at
    once.
    """
    start = 0
    while True:
        r = session.get(url, params={"start": start, "length": PAGE_SIZE}, timeout=TIMEOUT)
        body = _json(r, "data", url)
        yield from body["data"]
        start += PAGE_SIZE
        if start >= body.get("total", 0) or not body["data"]:
            return


def _skip_pages(session: requests.Session, url: str):
    """{"pageInfo": {"results": n, ...}, "results": [...]}, paged by "take"
    and "skip".
    """
    skip = 0
    while True:
        r = session.get(url, params={"take": PAGE_SIZE, "skip": skip}, timeout=TIMEOUT)
        body = _json(r, "results", url)
        yield from body["results"]
        skip += PAGE_SIZE
        if skip >= body.get("pageInfo", {}).get("results", 0) or not body["results"]:
            return


def _karakeep_pages(session: requests.Session, url: str):
    """Karakeep's REST API: each list answers {"<what>": [...]} under the
    endpoint's own name, and the long ones add "nextCursor", null on the
    last page. Bookmarks come with their content - the page's text as HTML,
    or the note's text.
    """
    key = url.rsplit("/", 1)[-1]
    params: dict = {"limit": PAGE_SIZE}
    if key == "bookmarks":
        params["includeContent"] = "true"
    paged = key in ("bookmarks", "highlights", "tags")
    while True:
        r = session.get(url, params=params if paged else None, timeout=TIMEOUT)
        body = _json(r, key, url)
        yield from body[key]
        cursor = body.get("nextCursor")
        if not paged or not cursor:
            return
        params["cursor"] = cursor


def _bmm_pages(session: requests.Session, url: str):
    """BMM's API: a list answers {"items": [...]}. The audit log and the
    posts come newest first, a page at a time, with "nextBefore" naming
    where the next page starts and null on the last one; the other lists
    come whole. A post carries its images' details and, per account, how
    publishing went.
    """
    limits = {"audit": 200, "posts": 100}
    key = url.rsplit("/", 1)[-1]
    params = {"limit": limits[key]} if key in limits else None
    while True:
        r = session.get(url, params=params, timeout=TIMEOUT)
        body = _json(r, "items", url)
        yield from body["items"]
        before = body.get("nextBefore")
        if params is None or not before:
            return
        params["before"] = before


def _manyfold_pages(session: requests.Session, url: str):
    """Manyfold's API (v0, JSON-LD): a list answers {"member": [...]} with
    only each item's "@id" and name, paged by ?page= and a "view.next"
    link, so each item is then read whole from its "@id". "model_files" is
    not a list of its own: it is every file each model names in "hasPart",
    read whole the same way, for its size. The "@id"s are the public
    address's; only their paths are used, here, on the Service.

    No fixed key: the API takes a token from OAuth's client credentials,
    asked for here with the application's id and secret, valid two hours -
    clusters/lab/manyfold/README.md, step 5.
    """
    from urllib.parse import urlsplit

    base, key = url.rsplit("/", 1)

    def at(ref: str) -> str:
        parts = urlsplit(ref)
        return base + parts.path + (f"?{parts.query}" if parts.query else "")

    def whole(ref: str) -> dict:
        r = session.get(at(ref), timeout=TIMEOUT)
        r.raise_for_status()
        if r.history:
            raise RuntimeError(f"{ref} redirected to {r.url} - the token was not taken")
        return r.json()

    def listed(what: str):
        page = f"{base}/{what}"
        while page:
            r = session.get(page, timeout=TIMEOUT)
            body = _json(r, "member", page)
            for item in body["member"]:
                yield whole(item["@id"])
            nxt = body.get("view", {}).get("next")
            page = at(nxt) if nxt else None

    if "Authorization" not in session.headers:
        cid, secret = os.environ.get("MANYFOLD_CLIENT_ID"), os.environ.get("MANYFOLD_CLIENT_SECRET")
        if not (cid and secret):
            raise RuntimeError("MANYFOLD_CLIENT_ID or MANYFOLD_CLIENT_SECRET is not set - see clusters/lab/airflow/README.md")
        r = session.post(f"{base}/oauth/token", timeout=TIMEOUT, data={
            "grant_type": "client_credentials", "client_id": cid,
            "client_secret": secret, "scope": "read"})
        r.raise_for_status()
        session.headers["Authorization"] = f"Bearer {r.json()['access_token']}"
        # The API answers in its own format only when asked for it by name.
        session.headers["Accept"] = "application/vnd.manyfold.v0+json"

    if key == "model_files":
        for model in listed("models"):
            for part in model.get("hasPart") or []:
                yield whole(part["@id"])
    else:
        yield from listed(key)


def _forgejo_pages(session: requests.Session, url: str):
    """Forgejo (Gitea's API): a bare list per page, `page` and `limit`, at
    most 50 to a page. "repos" is every repository the token's account
    has, the mirrors of GitHub among them. "commits" is not a list of its
    own: it is every commit on each repository's default branch, read repo
    by repo. A commit's "html_url" names its repository, and a fork shares
    its commits with the original, so that is the commit's id here
    (SOURCES' "ids"), not its sha. An empty repository - a mirror whose
    first pull has not finished - answers 409, and has no commits yet.
    """
    base, key = url.rsplit("/", 1)
    limit = 50

    def listed(what: str, params: dict):
        page = 1
        while True:
            r = session.get(f"{base}/{what}", params={**params, "page": page, "limit": limit}, timeout=TIMEOUT)
            if r.status_code == 409:
                return
            batch = _json(r, None, f"{base}/{what}")
            yield from batch
            if len(batch) < limit:
                return
            page += 1

    repos = listed("user/repos", {})
    if key == "repos":
        yield from repos
        return
    for repo in list(repos):
        yield from listed(
            f"repos/{repo['full_name']}/commits",
            {"stat": "false", "verification": "false", "files": "false"},
        )


# Per source: where its API is, how it authenticates, how it pages, and the
# endpoints to snapshot. A new endpoint is one entry; a new source is one
# block here plus its word in SOURCES (clusters/lab/data/clickhouse-schema.yaml)
# and its NetworkPolicy doors (clusters/lab/airflow/README.md).
SOURCES = {
    "firefly": {
        "base": "http://firefly-broker.firefly-broker.svc.cluster.local/v1",
        "auth": None,
        "pages": _firefly_pages,
        "endpoints": [
            "accounts", "transactions", "budgets", "categories", "bills",
            "tags", "piggy-banks", "currencies", "recurrences", "rules",
        ],
        "schedule": "15 */6 * * *",
    },
    "vikunja": {
        "base": "http://vikunja.vikunja.svc.cluster.local/api/v1",
        "auth": ("Bearer", "VIKUNJA_TOKEN"),
        "pages": _vikunja_pages,
        "endpoints": ["projects", "tasks", "labels"],
        "schedule": "20 * * * *",
    },
    "mealie": {
        "base": "http://mealie.mealie.svc.cluster.local/api",
        "auth": ("Bearer", "MEALIE_TOKEN"),
        "pages": _mealie_pages,
        "endpoints": [
            "recipes", "households/mealplans", "households/shopping/lists",
            "households/shopping/items", "organizers/categories", "organizers/tags",
        ],
        "schedule": "25 */6 * * *",
    },
    "paperless": {
        "base": "http://paperless.paperless.svc.cluster.local/api",
        "auth": ("Token", "PAPERLESS_TOKEN"),
        "pages": _paperless_pages,
        "endpoints": [
            "documents", "tags", "correspondents", "document_types",
            "storage_paths", "custom_fields",
        ],
        "schedule": "30 */6 * * *",
    },
    # Straight to the server, not through the frontend's nginx: its rate
    # limit is for sign-ins, and this is an API key.
    "sparkyfitness": {
        "base": "http://sparkyfitness-server.sparkyfitness.svc.cluster.local:3010/api",
        "auth": ("Bearer", "SPARKYFITNESS_API_KEY"),
        "pages": _sparkyfitness_pages,
        "endpoints": [
            "food-entries/range",
            "measurements/check-in-measurements-range",
            "measurements/water-intake-range",
            "sleep",
            "v2/exercise-entries/history",
        ],
        # Water comes back as one total per day, with no id of its own.
        "ids": {"measurements/water-intake-range": "entry_date"},
        "schedule": "35 */6 * * *",
    },
    # Once a day: points come in by time window, and a day's lag is nothing
    # for history.
    "dawarich": {
        "base": "http://dawarich.dawarich.svc.cluster.local/api/v1",
        "auth": ("Bearer", "DAWARICH_API_KEY"),
        # Dawarich forces HTTPS and redirects anything that does not say it
        # arrived that way; inside the cluster nothing is in between.
        "headers": {"X-Forwarded-Proto": "https"},
        "pages": _dawarich_pages,
        "params": {"points_since": ""},
        "endpoints": ["points", "visits", "places"],
        "schedule": "40 3 * * *",
    },
    # Every document with its text, and the collections they sit in. The
    # API key of an account of its own - clusters/lab/notes/README.md, step 4.
    "outline": {
        "base": "http://outline.notes.svc.cluster.local/api",
        "auth": ("Bearer", "OUTLINE_API_KEY"),
        "pages": _outline_pages,
        "endpoints": ["documents.list", "collections.list"],
        "schedule": "45 */6 * * *",
    },
    # Counts and sizes only: how many photos and videos each account holds,
    # and the accounts. Each photo's own row - its name, place, type and
    # description - comes from immich_sort.py instead. An admin's key limited
    # to server.statistics and adminUser.read.
    "immich": {
        "base": "http://immich-server.immich.svc.cluster.local/api",
        "auth": ("x-api-key:", "IMMICH_API_KEY"),
        "pages": _immich_pages,
        "endpoints": ["server/statistics", "admin/users"],
        # Statistics has one entry per account, named by its user.
        "ids": {"server/statistics": "userId"},
        "schedule": "50 */6 * * *",
    },
    # The libraries, and every play: what was watched, by which account,
    # when. Plex has no scoped keys, so this is the server owner's own
    # plex.tv token (clusters/lab/plex/README.md, step 6).
    "plex": {
        "base": "http://plex.plex.svc.cluster.local:32400",
        "auth": ("X-Plex-Token:", "PLEX_TOKEN"),
        "pages": _plex_pages,
        "endpoints": ["library/sections", "status/sessions/history/all"],
        "ids": {"library/sections": "uuid", "status/sessions/history/all": "historyKey"},
        "schedule": "55 */6 * * *",
    },
    # Saved links with their text, the highlights made in them, and the
    # tags, lists and feeds that sort them. Karakeep's bookmarks are each
    # account's own, so this is the key of the account whose bookmarks the
    # warehouse should see - clusters/lab/karakeep/README.md, step 4.
    "karakeep": {
        "base": "http://karakeep.karakeep.svc.cluster.local/api/v1",
        "auth": ("Bearer", "KARAKEEP_API_KEY"),
        "pages": _karakeep_pages,
        "endpoints": ["bookmarks", "highlights", "tags", "lists", "feeds"],
        "schedule": "50 */6 * * *",
    },
    # The 3D models: each model with its tags, creator and collections, each
    # of its files with its size, and the creators and collections. What an
    # API application of the owner's account can see, read-only -
    # clusters/lab/manyfold/README.md, step 5. Once a day: every model and
    # file is a request of its own.
    "manyfold": {
        "base": "http://manyfold.manyfold.svc.cluster.local",
        "auth": None,
        "pages": _manyfold_pages,
        "endpoints": ["models", "model_files", "creators", "collections"],
        "ids": {e: "@id" for e in ("models", "model_files", "creators", "collections")},
        "schedule": "10 4 * * *",
    },
    # BMM: the profiles, the accounts connected to them (never their
    # access tokens), every post with what each network answered, the
    # audit log - every sign-in and change, saying whether a person or a
    # token did it - and the API tokens that exist, without their secrets.
    # A token with only the read scopes for these -
    # clusters/lab/bmm/README.md, step 5.
    "bmm": {
        "base": "http://bmm.bmm.svc.cluster.local/api/v1",
        "auth": ("Bearer", "BMM_API_TOKEN"),
        "pages": _bmm_pages,
        "endpoints": ["profiles", "accounts", "posts", "audit", "tokens"],
        "schedule": "45 */6 * * *",
    },
    # Forgejo: every repository - the GitHub mirrors and the ones that live
    # only there - and every commit on each one's default branch. A token
    # of the owner's with repository read only -
    # clusters/lab/forgejo/README.md, step 5. Once a day, after the night's
    # mirror job.
    "forgejo": {
        "base": "http://forgejo.forgejo.svc.cluster.local/api/v1",
        "auth": ("token", "FORGEJO_TOKEN"),
        "pages": _forgejo_pages,
        "endpoints": ["repos", "commits"],
        "ids": {"commits": "html_url"},
        "schedule": "15 5 * * *",
    },
}


# Sources kept outside this repository: a JSON object shaped like SOURCES,
# sources.json in the ConfigMap airflow-extra that another Flux source adds
# and the scheduler mounts at /opt/airflow/extra (clusters/lab/private/).
# "pages" names a pager in PAGERS, "auth" is a [scheme, variable] pair, and
# a source of the same name here is replaced. Absent, there are none. A file,
# or an entry, that does not read is reported and left out, rather than
# taking every other ingest DAG down with it.
EXTRA = os.path.join(os.environ.get("AIRFLOW_EXTRA", "/opt/airflow/extra"), "sources.json")
PAGERS = {"records": _records_pages, "offset": _offset_pages, "skip": _skip_pages}


def _extra_source(cfg) -> dict:
    """One entry of sources.json, checked and made the shape of SOURCES'."""
    if not (isinstance(cfg, dict) and isinstance(cfg.get("base"), str) and isinstance(cfg.get("schedule"), str)
            and isinstance(cfg.get("endpoints"), list) and cfg["endpoints"]
            and all(isinstance(e, str) for e in cfg["endpoints"]) and cfg.get("pages") in PAGERS):
        raise ValueError("needs base, schedule, endpoints and a known pages")
    auth = cfg.get("auth")
    if auth is not None and not (isinstance(auth, list) and len(auth) == 2 and all(isinstance(x, str) for x in auth)):
        raise ValueError("auth is a [scheme, variable] pair or null")
    return {**cfg, "pages": PAGERS[cfg["pages"]], "auth": tuple(auth) if auth else None}


def _extra_sources() -> dict:
    try:
        with open(EXTRA, encoding="utf-8") as f:
            extra = json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError as e:
        print(f"{EXTRA} left out: {e}")
        return {}
    if not isinstance(extra, dict):
        print(f"{EXTRA} left out: not an object")
        return {}
    found = {}
    for name, cfg in extra.items():
        try:
            found[name] = _extra_source(cfg)
        except ValueError as e:  # this one is left out, the others stay
            print(f"{EXTRA}: {name} left out: {e}")
    return found


SOURCES.update(_extra_sources())


def _session(auth, headers: dict | None = None) -> requests.Session:
    s = requests.Session()
    s.headers["Accept"] = "application/json"
    s.headers.update(headers or {})
    if auth:
        scheme, env = auth
        token = os.environ.get(env)
        if not token:
            raise RuntimeError(f"{env} is not set - see clusters/lab/airflow/README.md")
        # A scheme ending in a colon is a header of its own instead of
        # "Authorization: <scheme> <token>": Immich reads API keys from
        # x-api-key and takes a Bearer token for a login session.
        if scheme.endswith(":"):
            s.headers[scheme[:-1]] = token
        else:
            s.headers["Authorization"] = f"{scheme} {token}"
    return s


def _make_dag(source: str, cfg: dict):
    @dag(
        dag_id=f"ingest_{source}",
        description=f"Snapshot {source}'s API into Kafka topic raw.{source}",
        schedule=cfg["schedule"],
        start_date=pendulum.datetime(2026, 10, 1, tz="UTC"),
        catchup=False,
        max_active_runs=1,
        tags=["ingest", source],
        # Settings a run can be triggered with, for the sources that take any.
        params=cfg.get("params", {}),
        default_args={"retries": 2, "retry_delay": pendulum.duration(minutes=2)},
    )
    def ingest():
        # Each mapped task is labelled with its endpoint in the UI. The
        # label must be set on get_current_context(), not on a **context
        # argument: that is a copy, the template rendered after the task
        # never sees it, and the task fails *after* sending its records -
        # "'endpoint_label' is undefined" on the first day, every task.
        @task(map_index_template="{{ endpoint_label }}")
        def snapshot(endpoint: str) -> int:
            from airflow.sdk import get_current_context
            from confluent_kafka import Producer

            context = get_current_context()
            context["endpoint_label"] = endpoint

            topic = f"raw.{source}"
            producer = Producer({
                "bootstrap.servers": KAFKA_BOOTSTRAP,
                "compression.type": "zstd",
                "linger.ms": 50,
                # Paperless documents carry their full OCR text.
                "message.max.bytes": 8_000_000,
            })
            errors: list[str] = []

            def delivered(err, _msg):
                if err is not None:
                    errors.append(str(err))

            extracted_at = datetime.now(timezone.utc).isoformat()
            run_id = context["run_id"]
            session = _session(cfg["auth"], cfg.get("headers"))
            # A source with params gets the run's values; the rest page
            # the same way every run.
            extra = {"params": context["params"]} if "params" in cfg else {}
            # The ods layer keeps one row per id, so a record without an
            # "id" names the field that identifies it instead.
            id_field = cfg.get("ids", {}).get(endpoint, "id")
            count = 0
            for record in cfg["pages"](session, f"{cfg['base']}/{endpoint}", **extra):
                rid = str(record.get(id_field, "")) if isinstance(record, dict) else ""
                record, flags = mask_record(record)
                envelope = {
                    "source": source,
                    "endpoint": endpoint,
                    "extracted_at": extracted_at,
                    "run_id": run_id,
                    "id": rid,
                    "record": record,
                    **flags,
                }
                producer.produce(
                    topic,
                    key=f"{endpoint}:{rid}".encode(),
                    value=json.dumps(envelope, ensure_ascii=False).encode(),
                    on_delivery=delivered,
                )
                producer.poll(0)
                count += 1
            left = producer.flush(60)
            if left or errors:
                raise RuntimeError(f"{left} undelivered, errors: {errors[:3]}")
            print(f"{source}/{endpoint}: {count} records to {topic}")
            return count

        snapshot.expand(endpoint=cfg["endpoints"])

    return ingest()


for _source, _cfg in SOURCES.items():
    globals()[f"ingest_{_source}"] = _make_dag(_source, _cfg)
