"""OpenRouter embeddings and reranking under a strict zero-data-retention policy.

Every request goes to the fixed origin below, pinned to one ZDR provider endpoint with
fallbacks off, after the public ZDR endpoint list confirms that endpoint. Any doubt raises
ProviderError, whose message never carries texts, answers, keys or upstream errors.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from typing import NamedTuple

import httpx

ORIGIN = "https://openrouter.ai"
ZDR_PATH = "/api/v1/endpoints/zdr"
EMBED_MODEL = "openai/text-embedding-3-large"
EMBED_DIM = 3072
RERANK_MODEL = "cohere/rerank-5-pro"

_KEY_RE = re.compile(r"sk-or-[A-Za-z0-9_-]{16,200}")
_TIMEOUT = httpx.Timeout(15.0, connect=5.0, pool=5.0)  # per blocking step, not per call
_DEADLINE = 20.0  # seconds for one call (ZDR check plus request), checked between steps
_MAX_ANSWER = 8 << 20  # the public ZDR list is about 1.2 MB, 16 vectors about 1 MB
_ZDR_TTL = 60.0
_MAX_CHARS, _MAX_BYTES = 2048, 8000
_monotonic = time.monotonic


class ProviderError(RuntimeError):
    """A content-free provider failure: configuration, policy, transport or answer."""


class _Route(NamedTuple):
    path: str
    model: str
    slug: str  # the exact ZDR endpoint tag, sent as provider.only
    provider_name: str


_EMBED = _Route("/api/v1/embeddings", EMBED_MODEL, "azure", "Azure")
_RERANK = _Route("/api/v1/rerank", RERANK_MODEL, "cohere", "Cohere")
# The one other model id an answer may carry on each pinned route: the id its provider was
# seen to answer with, valid only with that provider named in the answer. Keyed by the
# whole route, spelled out, so a changed pin accepts no alias.
_ANSWER_ALIASES = {
    _Route("/api/v1/embeddings", "openai/text-embedding-3-large", "azure", "Azure"): "text-embedding-3-large",
    _Route("/api/v1/rerank", "cohere/rerank-5-pro", "cohere", "Cohere"): "rerank-v5.0-pro",
}


def _enabled() -> bool:
    return os.environ.get("KNOWLEDGE_ZDR_VERIFIED") == "true"


class Provider:
    """Reads KNOWLEDGE_ZDR_VERIFIED and OPENROUTER_API_KEY; refuses to exist without both."""

    def __init__(self, *, transport: httpx.BaseTransport | None = None) -> None:
        if not _enabled():
            raise ProviderError("provider disabled: KNOWLEDGE_ZDR_VERIFIED is not exactly 'true'")
        key = os.environ.get("OPENROUTER_API_KEY", "")
        if not _KEY_RE.fullmatch(key):
            raise ProviderError("OPENROUTER_API_KEY is missing or malformed")
        self._key = key
        self._transport = transport
        self._verified: dict[_Route, float] = {}  # per model and endpoint, never per path

    def __repr__(self) -> str:
        return "Provider()"

    def embed(self, texts: list[str]) -> list[list[float]]:
        _check_texts(texts, 16)
        payload = {"input": texts, "encoding_format": "float"}
        return _guarded(lambda: _read_embeddings(self._call(_EMBED, payload), _EMBED, len(texts)))

    def rerank(self, query: str, texts: list[str], limit: int) -> list[tuple[int, float]]:
        _check_text(query)
        _check_texts(texts, 60)
        if type(limit) is not int or not 1 <= limit <= min(10, len(texts)):
            raise ProviderError("limit must be an integer from 1 to min(10, passages)")
        payload = {"query": query, "documents": texts, "top_n": limit}
        return _guarded(lambda: _read_ranking(self._call(_RERANK, payload), _RERANK, texts, limit))

    def _call(self, route: _Route, payload: dict) -> object:
        status, answer = self._post(route, payload)
        if status != 200:
            raise ProviderError(f"OpenRouter answered HTTP {status} on {route.path}")
        return answer

    def _probe(self, route: _Route, payload: dict) -> tuple:
        """One denial probe: (status, _GUARDRAIL_REFUSAL or None). Only here is a 404 body read."""
        if route not in _PROBE_ROUTES:
            raise ProviderError("not a denial probe route")
        status, seen = self._post(route, payload, probe=True)
        return status, seen if status == 404 else None

    def _post(self, route: _Route, payload: dict, probe: bool = False) -> tuple[int, object]:
        """The only outbound path: kill switch, fresh ZDR check, then the pinned ZDR policy."""
        if not _enabled():
            raise ProviderError("provider disabled: KNOWLEDGE_ZDR_VERIFIED is not exactly 'true'")
        policy = {"only": [route.slug], "allow_fallbacks": False, "zdr": True, "data_collection": "deny"}
        body = json.dumps({"model": route.model, **payload, "provider": policy}, ensure_ascii=False, allow_nan=False)
        deadline = _monotonic() + _DEADLINE
        with httpx.Client(transport=self._transport, timeout=_TIMEOUT, follow_redirects=False, trust_env=False) as client:
            self._check_zdr(client, route, deadline)
            status, answer = _exchange(client, "POST", route.path, deadline, body.encode(), self._key, probe)
        if answer is _GUARDRAIL_REFUSAL:  # credited only if the client also closed in time
            _left(deadline, route.path)
        return status, answer

    def _check_zdr(self, client: httpx.Client, route: _Route, deadline: float) -> None:
        now = _monotonic()
        verified = self._verified.pop(route, None)
        if verified is None or not 0 <= now - verified < _ZDR_TTL:
            status, listing = _exchange(client, "GET", ZDR_PATH, deadline)
            if status != 200:
                raise ProviderError(f"ZDR list answered HTTP {status}")
            _require_zdr(listing, route)
            verified = now
        self._verified[route] = verified


def _guarded(work):
    """Runs one exchange; any failure becomes a bare ProviderError with no chained cause."""
    try:
        return work()
    except ProviderError as exc:
        error = ProviderError(str(exc))
    except httpx.TimeoutException:
        error = ProviderError("OpenRouter answer too slow")
    except Exception:
        error = ProviderError("provider exchange failed")
    raise error  # outside the handlers: no __context__ keeps requests, keys or bodies


def _check_text(text) -> None:
    if not isinstance(text, str) or not 0 < len(text) <= _MAX_CHARS:
        raise ProviderError("text is not a nonempty string within 2048 codepoints")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        size = _MAX_BYTES + 1
    if size > _MAX_BYTES:
        raise ProviderError("text is not valid UTF-8 within 8000 bytes")


def _check_texts(texts, most: int) -> None:
    if type(texts) is not list or not 1 <= len(texts) <= most:
        raise ProviderError(f"expected a list of 1 to {most} texts")
    for text in texts:
        _check_text(text)


def _left(deadline: float, path: str) -> float:
    left = deadline - _monotonic()
    if left <= 0:
        raise ProviderError(f"OpenRouter answer too slow on {path}")
    return left


def _exchange(
    client: httpx.Client,
    method: str,
    path: str,
    deadline: float,
    body: bytes | None = None,
    key: str | None = None,
    probe: bool = False,
):
    """Sends one request; returns (status, parsed JSON or None) from a bounded identity body.

    The call's deadline is checked before sending, when the headers arrive, after every chunk
    and at the end. A blocking step in between cannot be cancelled; its timeout is cut to the
    time left when the request starts, so it can still overrun the deadline by that much.
    Other statuses come back unread, except a denial probe's 404: (404, _GUARDRAIL_REFUSAL or None).
    """
    headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
    if key is not None:
        headers |= {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    left = _left(deadline, path)
    steps = {name: min(getattr(_TIMEOUT, name), left) for name in ("connect", "read", "write", "pool")}
    raw = bytearray()
    with client.stream(method, ORIGIN + path, content=body, headers=headers, timeout=httpx.Timeout(**steps)) as response:
        _left(deadline, path)
        if probe and response.status_code == 404:
            return 404, _GUARDRAIL_REFUSAL if _read_refusal(response, deadline, path) else None
        if response.status_code != 200:
            return response.status_code, None
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise ProviderError(f"OpenRouter sent an encoded answer on {path}")
        if int(response.headers.get("content-length") or 0) > _MAX_ANSWER:
            raise ProviderError(f"OpenRouter answer too large on {path}")
        for chunk in response.iter_bytes():  # identity only, checked above: nothing to inflate
            raw += chunk
            if len(raw) > _MAX_ANSWER:
                raise ProviderError(f"OpenRouter answer too large on {path}")
            _left(deadline, path)
    _left(deadline, path)
    parsed = _parse(bytes(raw))
    if parsed is _INVALID:
        raise ProviderError(f"OpenRouter sent invalid JSON on {path}")
    return 200, parsed


_INVALID = object()


def _unique(pairs: list) -> dict:
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError("duplicate key")
    return out


def _no_constant(_name: str):
    raise ValueError("non-finite number")


def _parse(raw: bytes):
    """Strict JSON: no duplicate keys, NaN, Infinity or overflowing numbers."""
    try:
        return _finite(json.loads(raw, object_pairs_hook=_unique, parse_constant=_no_constant))
    except (ValueError, RecursionError):
        return _INVALID


def _finite(value):
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("non-finite number")
    for item in value.values() if isinstance(value, dict) else value if isinstance(value, list) else ():
        _finite(item)
    return value


# --- a denial probe's 404: one guardrail model refusal, or nothing --------------------
# Only categories and fields of the live 404 were kept, not its words or full key sets:
# an integer error.code 404, a message read as model restriction and data policy with the
# guardrail named, a string metadata.failed_routing_step and no metadata.reason. The rule
# below is intentionally narrow, chosen on synthetic cases: each clause of the message is
# either the model refused directly or the one neutral data-policy note, the guardrail is
# linked to a refusal or names the step, and nothing else. A match is wording, not proof
# that the model allowlist caused the refusal. The body is read here and then dropped.

_MAX_REFUSAL = 16 << 10
_GUARDRAIL_REFUSAL = object()  # never equal to anything parsed
_REFUSED = r"(?:denied|blocked|banned|disallowed|forbidden|prohibited|rejected|restricted|not permitted|not allowed)"
# Some model id: holds / . - or a digit, and never starts with a negation or a verb.
_MODEL_ID = r"[\"'`]?(?!(?:not|no|never|is|are|was|were)\b)(?=[\w.:@+/-]*[/.0-9-])[a-z0-9][\w.:@+/-]*[\"'`]?"
_MODEL = rf"(?:(?:the|this|that|requested|selected) ){{0,2}}models?(?: {_MODEL_ID})?"
_BE = r"(?:(?:is|are|was|were) )?"
_BY_GUARDRAIL = r"(?:by|under|in|per) (?:(?:the|your|this|that) )?guard ?rails?"
# One whole clause each. Only the named groups link a refusal to the guardrail; a guardrail
# word inside a model id does not. Without that link, the routing step must name it.
_REFUSAL = re.compile(
    rf"{_MODEL} {_BE}{_REFUSED}(?P<by> {_BY_GUARDRAIL})?"  # model [id] [is] denied [by the guardrail]
    rf"|not (?:permitted|allowed) to (?:use|access|call) {_MODEL}(?P<under> {_BY_GUARDRAIL})?"
    rf"|(?:(?:request|{_MODEL}) )?{_BE}(?:{_REFUSED} by|not (?:in|on)) (?:(?:the|your|this|that) )?"
    r"(?P<allowlist>guard ?rail'?s model (?:allow|white) ?lists?)"
)
# The one neutral clause: endpoints matching the data policy, with nothing else in it.
_CONTEXT = re.compile(r"(?:no )?endpoints? (?:found )?(?:must )?(?:match|matching|follow|following) (?:the|your) data polic(?:y|ies)")
# A step names the guardrail only as its last word, after at most one qualifier and before
# at most a number, and only when that qualifier does not negate or switch it off.
_STEP_GUARDRAIL = re.compile(r"(?:[a-z]+ )?guard ?rails?(?: [0-9]+)?")
_SWITCHED_OFF = re.compile(r"\b(?:no|not|non|never|without|off|disabled?|inactive|bypass\w*|skip\w*)\b")
# None of these was among the categories recorded for the live 404; any of them, in the
# message or the step, names another possible cause.
_OTHER_CAUSE = re.compile(
    r"\b(?:providers?|regions?|regional|countr(?:y|ies)|jurisdictions?|budgets?|credits?|limits?|quotas?"
    r"|moderat\w*|flagged|content (?:polic(?:y|ies)|filters?|checks?)|prices?|pricing|costs?"
    r"|accounts?|organi[sz]ations?|routes?|routing|not found)\b"
)


def _read_refusal(response: httpx.Response, deadline: float, path: str) -> bool:
    """Reads a probe's 404 within 16 KiB and the deadline; keeps only whether it is a refusal."""
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        return False
    if int(response.headers.get("content-length") or 0) > _MAX_REFUSAL:
        return False
    raw = bytearray()
    for chunk in response.iter_bytes():  # identity only, checked above: nothing to inflate
        if len(chunk) > _MAX_REFUSAL - len(raw):
            return False
        raw += chunk
        _left(deadline, path)
    _left(deadline, path)
    return _is_guardrail_refusal(_parse(bytes(raw)))


def _is_guardrail_refusal(answer) -> bool:
    if type(answer) is not dict or not set(answer) <= {"error", "user_id"}:
        return False
    error = answer.get("error")
    if type(answer.get("user_id", "")) is not str or type(error) is not dict:
        return False
    if set(error) != {"code", "message", "metadata"} or type(error["code"]) is not int or error["code"] != 404:
        return False
    message, metadata = error["message"], error["metadata"]
    if type(message) is not str or type(metadata) is not dict or set(metadata) != {"failed_routing_step"}:
        return False
    step = metadata["failed_routing_step"]  # never compared with a known value
    if type(step) is not str or any(_OTHER_CAUSE.search(_words(text)) for text in (message, step)):
        return False
    clauses = [c for c in (" ".join(c.split()) for c in re.split(r"[.!?]+(?=\s|$)|[,;\r\n]", message.lower())) if c]
    refusals = [m for m in map(_REFUSAL.fullmatch, clauses) if m]
    if not refusals or not all(_REFUSAL.fullmatch(c) or _CONTEXT.fullmatch(c) for c in clauses):
        return False
    step_words = _words(step)
    if _SWITCHED_OFF.search(step_words):
        return False
    return any(m["by"] or m["under"] or m["allowlist"] for m in refusals) or bool(_STEP_GUARDRAIL.fullmatch(step_words))


def _words(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def _require_zdr(listing, route: _Route) -> None:
    """Exactly one same-provider endpoint for the model: the exact tag, Safety Retention false."""
    data = listing.get("data") if isinstance(listing, dict) and "error" not in listing else None
    if not isinstance(data, list) or not all(isinstance(e, dict) for e in data):
        raise ProviderError("ZDR list is malformed")
    family = [e for e in data if e.get("model_id") == route.model]
    if not all(isinstance(e.get("tag"), str) for e in family):
        raise ProviderError("ZDR list is malformed")
    family = [e for e in family if e["tag"] == route.slug or e["tag"].startswith(route.slug + "/")]
    if len(family) != 1:
        raise ProviderError("ZDR list has no single endpoint for the model")
    (entry,) = family
    if entry["tag"] != route.slug or entry.get("provider_name") != route.provider_name:
        raise ProviderError("ZDR list names another endpoint")
    if entry.get("safety_retention") is not False:
        raise ProviderError("ZDR endpoint is not marked free of Safety Retention")


def _named_by_alias(answer: dict, route: _Route) -> bool:
    """The route's one alias, exactly, with the route's provider named explicitly."""
    alias = _ANSWER_ALIASES.get(route)
    model, provider = answer.get("model"), answer.get("provider")
    if alias is None or type(model) is not str or type(provider) is not str:
        return False
    return model == alias and provider == route.provider_name


def _envelope(answer, route: _Route, items: str, kind: str) -> list:
    """The shared answer checks: no error, the model or its route's alias, no other provider, item objects."""
    if not isinstance(answer, dict) or "error" in answer:
        raise ProviderError(f"{kind} answer is malformed or carries an error")
    if answer.get("model") != route.model and not _named_by_alias(answer, route):
        raise ProviderError(f"{kind} answer names another model")
    if answer.get("provider", route.provider_name) != route.provider_name:
        raise ProviderError(f"{kind} answer names another provider")
    data = answer.get(items)
    if type(data) is not list or not all(type(i) is dict and "error" not in i for i in data):
        raise ProviderError(f"{kind} answer is malformed or carries an error")
    return data


def _index(item: dict, size: int, seen: set) -> int:
    index = item.get("index")
    if type(index) is not int or not 0 <= index < size or index in seen:
        raise ProviderError("answer index is missing, out of range or repeated")
    seen.add(index)
    return index


def _read_embeddings(answer, route: _Route, count: int) -> list[list[float]]:
    data = _envelope(answer, route, "data", "embedding")
    if answer.get("object") != "list" or len(data) != count:
        raise ProviderError("embedding answer has the wrong shape or count")
    vectors: list[list[float]] = [[] for _ in range(count)]
    seen: set[int] = set()
    for item in data:
        # The schema makes index optional: only a lone item for a lone input may leave it out.
        index = 0 if count == 1 and "index" not in item else _index(item, count, seen)
        vector = item.get("embedding")
        if item.get("object") != "embedding" or type(vector) is not list or len(vector) != EMBED_DIM:
            raise ProviderError("embedding has the wrong shape")
        if not all(type(x) in (int, float) for x in vector) or not any(vector):
            raise ProviderError("embedding is not a finite nonzero vector")
        vectors[index] = [float(x) for x in vector]
    return vectors


def _read_ranking(answer, route: _Route, texts: list[str], limit: int) -> list[tuple[int, float]]:
    results = _envelope(answer, route, "results", "rerank")
    if len(results) != limit:
        raise ProviderError("rerank answer has the wrong count")
    ranking: list[tuple[int, float]] = []
    seen: set[int] = set()
    for item in results:
        index = _index(item, len(texts), seen)
        score, document = item.get("relevance_score"), item.get("document")
        if type(score) not in (int, float) or not 0 <= score <= 1:
            raise ProviderError("rerank score is not a number from 0 to 1")
        if type(document) is not dict or document.get("text") != texts[index]:
            raise ProviderError("rerank result does not echo its passage")
        if ranking and score > ranking[-1][1]:
            raise ProviderError("rerank answer is not ordered by descending score")
        ranking.append((index, float(score)))
    return ranking


# --- synthetic operator smoke: python -m knowledge.provider --smoke ---------------------

SMOKE_TEXTS = (
    "Synthetic smoke text: a red bicycle leans against a garden fence.",
    "Synthetic smoke text: a lighthouse guides ships along a rocky coast at night.",
)
SMOKE_QUERY = "Synthetic smoke query: which passage is about guiding ships?"
# Denial probes: real ZDR endpoints of models the dedicated guardrail must not allow. They
# keep the full ZDR policy, so a misconfigured guardrail still sends only synthetic text to ZDR.
_PROBES = (
    (
        _Route("/api/v1/embeddings", "openai/text-embedding-3-small", "azure", "Azure"),
        {"input": [SMOKE_TEXTS[0]], "encoding_format": "float"},
    ),
    (
        _Route("/api/v1/rerank", "cohere/rerank-5-fast", "cohere", "Cohere"),
        {"query": SMOKE_QUERY, "documents": [SMOKE_TEXTS[0]], "top_n": 1},
    ),
)
_PROBE_ROUTES = frozenset(route for route, _ in _PROBES)
# OpenRouter answers 403 for allowlists, budgets, data regions and content checks alike, with
# no documented field telling them apart, so a probe's 403 is only an observation. A probe's
# 404 counts only with guardrail model-refusal wording, and is no more than an observation:
# routing, privacy and data-policy settings can also leave a model no endpoint. These checks
# stay with the operator, each on its own.
OPERATOR_CHECKS = (
    f"check 1 of 3: the guardrail's model allowlist is exactly {EMBED_MODEL} and {RERANK_MODEL}",
    "check 2 of 3: that guardrail is assigned directly to this dedicated key",
    "check 3 of 3: nothing but that allowlist explains each probe's 403 or 404"
    " (budget left, region, content checks, routing, privacy and data policy)",
)
STOP = "If any check fails or a 403 or 404 is unexplained, stop: leave KNOWLEDGE_ZDR_VERIFIED unset."


def _smoke(provider: Provider) -> None:
    vectors = provider.embed(list(SMOKE_TEXTS))
    print(f"ok   embeddings: {len(vectors)} finite nonzero vectors of {EMBED_DIM} from {EMBED_MODEL} via azure")
    ranking = provider.rerank(SMOKE_QUERY, list(SMOKE_TEXTS), 1)
    if ranking[0][0] != 1:
        raise ProviderError("rerank put the wrong synthetic passage first")
    print(f"ok   rerank: {RERANK_MODEL} via cohere ranked the synthetic passages as expected")
    for route, payload in _PROBES:
        status, seen = _guarded(lambda r=route, p=payload: provider._probe(r, p))
        if status == 403:
            observed = "HTTP 403 observed"
        elif status == 404 and seen is _GUARDRAIL_REFUSAL:
            observed = "HTTP 404 observed with guardrail model-refusal wording"
        else:
            raise ProviderError(
                f"denial probe {route.model} answered HTTP {status}, expected 403 or a recognized guardrail 404"
            )
        print(f"seen probe {route.model} via {route.slug}: {observed}, cause not checked")


def main(argv: list[str] | None = None, *, transport: httpx.BaseTransport | None = None) -> int:
    """Opt-in preflight on fixed synthetic text; it takes no input and prints no content.

    Exit 0 means only that the four answers looked as expected; it attests no account setting.
    """
    if (sys.argv[1:] if argv is None else argv) != ["--smoke"]:
        print("usage: python -m knowledge.provider --smoke", file=sys.stderr)
        return 2
    try:
        _smoke(Provider(transport=transport))
    except ProviderError as exc:
        print(f"smoke FAILED: {exc}")
        print(STOP)
        return 1
    print("smoke saw the expected four answers; exit 0 covers only those answers.")
    print("Not checked by this smoke; confirm each by hand before enabling:")
    print(*OPERATOR_CHECKS, STOP, sep="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
