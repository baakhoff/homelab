"""Unit tests for knowledge.provider, with an injected in-memory transport only."""

import ast
import json
import types
from pathlib import Path

import httpx
import pytest

from knowledge import provider as prov

KEY = "sk-or-v1-" + "0123456789abcdef" * 4


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_ZDR_VERIFIED", "true")
    monkeypatch.setenv("OPENROUTER_API_KEY", KEY)
    return monkeypatch


class Recorder:
    """An httpx transport that records every request and never touches a network."""

    def __init__(self, handler=None):
        self.requests = []
        self.handler = handler

    def __call__(self, request):
        self.requests.append(request)
        return self.handler(request)

    def transport(self):
        return httpx.MockTransport(self)


@pytest.mark.parametrize("flag", [None, "", "True", "TRUE", "1", "yes", " true", "true "])
def test_kill_switch_must_be_exactly_true(env, flag):
    if flag is None:
        env.delenv("KNOWLEDGE_ZDR_VERIFIED")
    else:
        env.setenv("KNOWLEDGE_ZDR_VERIFIED", flag)
    rec = Recorder()
    with pytest.raises(prov.ProviderError):
        prov.Provider(transport=rec.transport())
    assert rec.requests == []


@pytest.mark.parametrize(
    "key",
    [None, "", "   ", "sk-or-short", "Bearer " + KEY, KEY + "\n", KEY + " x", "a" * 64, "sk-or-" + "é" * 40],
)
def test_requires_an_explicit_well_formed_openrouter_key(env, key):
    if key is None:
        env.delenv("OPENROUTER_API_KEY")
    else:
        env.setenv("OPENROUTER_API_KEY", key)
    with pytest.raises(prov.ProviderError) as info:
        prov.Provider()
    assert KEY not in str(info.value)


def test_repr_hides_the_key(env):
    p = prov.Provider()
    assert KEY not in repr(p) and KEY not in str(p)


# --- a synthetic OpenRouter -------------------------------------------------

EMBED_MODEL_ID = "openai/text-embedding-3-large"
EMBED_ENTRY = {
    "name": "Azure | openai/text-embedding-3-large",
    "model_id": EMBED_MODEL_ID,
    "provider_name": "Azure",
    "tag": "azure",
    "safety_retention": False,
    "status": 0,
}
RERANK_ENTRY = {
    "name": "Cohere | cohere/rerank-5-pro-20261028",
    "model_id": "cohere/rerank-5-pro",
    "provider_name": "Cohere",
    "tag": "cohere",
    "safety_retention": False,
    "status": 0,
}
OTHER_ENTRY = {
    "model_id": "openai/text-embedding-3-small",
    "provider_name": "Azure",
    "tag": "azure",
    "safety_retention": True,
}


def listing(*entries):
    return {"data": list(entries) if entries else [OTHER_ENTRY, EMBED_ENTRY, RERANK_ENTRY]}


def vector(seed, dim=3072):
    return [((seed + i) % 7 - 3) / 8 for i in range(dim)]


def embed_body(n, **over):
    body = {
        "object": "list",
        "model": "openai/text-embedding-3-large",
        "data": [{"object": "embedding", "index": i, "embedding": vector(i)} for i in range(n)],
        "usage": {"prompt_tokens": 3, "total_tokens": 3},
    }
    body.update(over)
    return body


def rerank_body(pairs, **over):
    body = {
        "model": "cohere/rerank-5-pro",
        "provider": "Cohere",
        "results": [{"index": i, "relevance_score": s, "document": {"text": "x"}} for i, s in pairs],
    }
    body.update(over)
    return body


class Fake(Recorder):
    """Serves the ZDR listing and one scripted answer per inference path."""

    def __init__(self, zdr=None, embed=None, rerank=None):
        super().__init__(self.route)
        self.zdr = listing() if zdr is None else zdr
        self.answers = {"/api/v1/embeddings": embed, "/api/v1/rerank": rerank}

    def route(self, request):
        if request.method == "GET" and request.url.path == "/api/v1/endpoints/zdr":
            answer = self.zdr
        else:
            answer = self.answers.get(request.url.path)
        if isinstance(answer, httpx.Response):
            return answer
        if callable(answer):
            return answer(request)
        if answer is None:
            return httpx.Response(404, json={"error": {"code": 404, "message": "nope"}})
        return httpx.Response(200, json=answer)

    def posts(self):
        return [r for r in self.requests if r.method == "POST"]


def make(env, fake):
    return prov.Provider(transport=fake.transport())


def test_embed_checks_zdr_then_posts_the_strict_policy(env):
    fake = Fake(embed=embed_body(2))
    vectors = make(env, fake).embed(["alpha", "beta"])
    assert vectors == [vector(0), vector(1)]
    assert all(type(x) is float for v in vectors for x in v)
    first, second = fake.requests
    assert (first.method, str(first.url)) == ("GET", "https://openrouter.ai/api/v1/endpoints/zdr")
    assert "authorization" not in first.headers
    assert (second.method, str(second.url)) == ("POST", "https://openrouter.ai/api/v1/embeddings")
    assert second.headers["authorization"] == "Bearer " + KEY
    assert second.headers["accept-encoding"] == "identity"
    assert json.loads(second.content) == {
        "model": "openai/text-embedding-3-large",
        "input": ["alpha", "beta"],
        "encoding_format": "float",
        "provider": {"only": ["azure"], "allow_fallbacks": False, "zdr": True, "data_collection": "deny"},
    }


def test_embed_orders_vectors_by_index(env):
    body = embed_body(3)
    body["data"].reverse()
    assert make(env, Fake(embed=body)).embed(["a", "b", "c"]) == [vector(0), vector(1), vector(2)]


def entry(**over):
    return {**EMBED_ENTRY, **over}


BAD_LISTINGS = {
    "missing": listing(OTHER_ENTRY, RERANK_ENTRY),
    "safety retention": listing(entry(safety_retention=True)),
    "safety retention absent": listing({k: v for k, v in EMBED_ENTRY.items() if k != "safety_retention"}),
    "safety retention not a bool": listing(entry(safety_retention="false")),
    "safety retention null": listing(entry(safety_retention=None)),
    "only a regional variant": listing(entry(tag="azure/eu")),
    "ambiguous sibling": listing(EMBED_ENTRY, entry(tag="azure/eu")),
    "duplicate": listing(EMBED_ENTRY, dict(EMBED_ENTRY)),
    "other provider name": listing(entry(provider_name="OpenAI")),
    "tag not a string": listing(EMBED_ENTRY, entry(tag=None)),
    "non-object entry": listing(EMBED_ENTRY, "azure"),
    "data not a list": {"data": {"0": EMBED_ENTRY}},
    "no data": {"items": [EMBED_ENTRY]},
    "not an object": [EMBED_ENTRY],
    "error envelope": {"data": [EMBED_ENTRY], "error": {"code": 500, "message": "x"}},
    "http error": httpx.Response(503, json=listing()),
    "not json": httpx.Response(200, content=b"<html>", headers={"content-type": "application/json"}),
}


@pytest.mark.parametrize("case", sorted(BAD_LISTINGS))
def test_unverifiable_zdr_listing_blocks_the_request(env, case):
    fake = Fake(zdr=BAD_LISTINGS[case], embed=embed_body(1))
    with pytest.raises(prov.ProviderError):
        make(env, fake).embed(["alpha"])
    assert fake.posts() == []


def test_lookalike_provider_slug_is_not_a_sibling(env):
    fake = Fake(zdr=listing(EMBED_ENTRY, entry(tag="azureml", provider_name="Other")), embed=embed_body(1))
    assert make(env, fake).embed(["alpha"]) == [vector(0)]


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def zdr_gets(fake):
    return [r for r in fake.requests if r.method == "GET"]


def test_zdr_check_is_cached_for_at_most_sixty_seconds(env):
    clock = Clock()
    env.setattr(prov, "_monotonic", clock)
    fake = Fake(embed=embed_body(1))
    p = make(env, fake)
    p.embed(["a"])
    clock.now += 59.9
    p.embed(["b"])
    assert (len(zdr_gets(fake)), len(fake.posts())) == (1, 2)
    clock.now += 0.2
    p.embed(["c"])
    assert (len(zdr_gets(fake)), len(fake.posts())) == (2, 3)


def test_expired_check_that_fails_blocks_the_next_request(env):
    clock = Clock()
    env.setattr(prov, "_monotonic", clock)
    fake = Fake(embed=embed_body(1))
    p = make(env, fake)
    p.embed(["a"])
    fake.zdr = listing(entry(safety_retention=True))
    clock.now += 61
    with pytest.raises(prov.ProviderError):
        p.embed(["b"])
    assert len(fake.posts()) == 1


def test_failed_check_is_not_cached(env):
    fake = Fake(zdr=listing(OTHER_ENTRY), embed=embed_body(1))
    p = make(env, fake)
    with pytest.raises(prov.ProviderError):
        p.embed(["a"])
    fake.zdr = listing()
    assert p.embed(["a"]) == [vector(0)]
    assert len(zdr_gets(fake)) == 2


def test_clock_going_backwards_forces_a_recheck(env):
    clock = Clock()
    env.setattr(prov, "_monotonic", clock)
    fake = Fake(embed=embed_body(1))
    p = make(env, fake)
    p.embed(["a"])
    clock.now -= 1
    p.embed(["b"])
    assert len(zdr_gets(fake)) == 2


def test_kill_switch_is_rechecked_before_every_call(env):
    fake = Fake(embed=embed_body(1))
    p = make(env, fake)
    env.setenv("KNOWLEDGE_ZDR_VERIFIED", "false")
    with pytest.raises(prov.ProviderError):
        p.embed(["a"])
    assert fake.requests == []


def test_destination_cannot_be_overridden_by_environment(env):
    for name in ("OPENROUTER_BASE_URL", "OPENROUTER_API_BASE", "OPENAI_BASE_URL", "HTTPS_PROXY", "ALL_PROXY"):
        env.setenv(name, "http://127.0.0.1:9")
    fake = Fake(embed=embed_body(1))
    make(env, fake).embed(["a"])
    assert {r.url.host for r in fake.requests} == {"openrouter.ai"}
    assert {r.url.scheme for r in fake.requests} == {"https"}


def test_client_refuses_redirects_and_environment_proxies(env):
    seen = []
    real = httpx.Client

    def spy(**kwargs):
        seen.append(kwargs)
        return real(**kwargs)

    env.setattr(prov.httpx, "Client", spy)
    make(env, Fake(embed=embed_body(1))).embed(["a"])
    (kwargs,) = seen
    assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
    timeout = kwargs["timeout"]
    assert max(timeout.connect, timeout.read, timeout.write, timeout.pool) <= 30


# --- one time budget per call, checked between blocking steps ------------------


def slow(clock, seconds, answer):
    def handler(request):
        clock.now += seconds
        return answer(request) if callable(answer) else httpx.Response(200, json=answer)

    return handler


class Body(httpx.SyncByteStream):
    """An answer body that records whether it was read and can spend time after its bytes."""

    def __init__(self, raw, clock=None, after=0.0):
        self.raw, self.clock, self.after, self.read = raw, clock, after, False

    def __iter__(self):
        self.read = True
        yield self.raw
        if self.clock:
            self.clock.now += self.after


@pytest.fixture
def clock(env):
    c = Clock()
    env.setattr(prov, "_monotonic", c)
    return c


def test_one_time_budget_covers_the_zdr_check_and_the_call(env, clock):
    fake = Fake(zdr=slow(clock, 15, listing()), embed=slow(clock, 6, embed_body(1)))
    with pytest.raises(prov.ProviderError, match="too slow"):
        make(env, fake).embed(["a"])


def test_each_request_gets_only_the_time_left(env, clock):
    fake = Fake(zdr=slow(clock, 12, listing()), embed=embed_body(1))
    make(env, fake).embed(["a"])
    first, second = (r.extensions["timeout"] for r in fake.requests)
    assert first == {"connect": 5.0, "read": 15.0, "write": 15.0, "pool": 5.0}
    assert second == {"connect": 5.0, "read": 8.0, "write": 8.0, "pool": 5.0}


def test_late_headers_fail_before_the_body_is_read(env, clock):
    body = Body(json.dumps(embed_body(1)).encode())
    fake = Fake(embed=slow(clock, 21, lambda request: httpx.Response(200, stream=body)))
    with pytest.raises(prov.ProviderError, match="too slow"):
        make(env, fake).embed(["a"])
    assert body.read is False


def test_answer_that_ends_late_fails(env, clock):
    body = Body(json.dumps(embed_body(1)).encode(), clock, 21)
    with pytest.raises(prov.ProviderError, match="too slow"):
        make(env, Fake(embed=lambda request: httpx.Response(200, stream=body))).embed(["a"])
    assert body.read is True


def test_no_request_starts_once_the_time_is_spent(env, clock):
    check = prov._require_zdr

    def slow_check(listing, route):
        clock.now += 21
        check(listing, route)

    env.setattr(prov, "_require_zdr", slow_check)
    fake = Fake(embed=embed_body(1))
    with pytest.raises(prov.ProviderError, match="too slow"):
        make(env, fake).embed(["a"])
    assert fake.posts() == []


def test_a_timeout_reads_as_too_slow_and_stays_bare(env):
    def stall(request):
        raise httpx.ReadTimeout(f"read timed out {KEY}", request=request)

    with pytest.raises(prov.ProviderError, match="too slow") as info:
        make(env, Fake(embed=stall)).embed(["a"])
    assert KEY not in str(info.value) and info.value.__context__ is None


BAD_EMBED_INPUTS = {
    "empty list": [],
    "seventeen": ["a"] * 17,
    "a string": "abc",
    "a tuple": ("a",),
    "non-string": ["a", 1],
    "bytes": [b"a"],
    "empty text": ["a", ""],
    "too many codepoints": ["a" * 2049],
    "too many bytes": ["\U0001f600" * 2001],
    "lone surrogate": ["\ud800"],
}


@pytest.mark.parametrize("case", sorted(BAD_EMBED_INPUTS))
def test_embed_rejects_out_of_contract_input_before_any_request(env, case):
    fake = Fake(embed=embed_body(1))
    with pytest.raises(prov.ProviderError):
        make(env, fake).embed(BAD_EMBED_INPUTS[case])
    assert fake.requests == []


def test_embed_accepts_the_contract_edges(env):
    texts = ["a" * 2048, "\u00e9" * 2048, "\U0001f600" * 2000] + ["x"] * 13
    fake = Fake(embed=embed_body(16))
    assert len(make(env, fake).embed(texts)) == 16


def bad_item(**over):
    body = embed_body(2)
    body["data"][1].update(over)
    return body


BAD_EMBED_ANSWERS = {
    "model missing": {k: v for k, v in embed_body(2).items() if k != "model"},
    "model mismatch": embed_body(2, model="openai/text-embedding-3-small"),
    "provider mismatch": embed_body(2, provider="OpenAI"),
    "object mismatch": embed_body(2, object="chat.completion"),
    "error alongside data": embed_body(2, error={"code": 502, "message": "x"}),
    "too few": embed_body(1),
    "too many": embed_body(3),
    "duplicate index": bad_item(index=0),
    "index out of range": bad_item(index=2),
    "index missing": {**embed_body(2), "data": [embed_body(2)["data"][0], {"object": "embedding", "embedding": vector(1)}]},
    "bool index": bad_item(index=True),
    "float index": bad_item(index=1.0),
    "base64 vector": bad_item(embedding="AAAA"),
    "short vector": bad_item(embedding=vector(1, 1536)),
    "long vector": bad_item(embedding=vector(1, 3073)),
    "zero vector": bad_item(embedding=[0.0] * 3072),
    "string number": bad_item(embedding=["0.5"] + vector(1)[1:]),
    "bool number": bad_item(embedding=[True] + vector(1)[1:]),
    "null number": bad_item(embedding=[None] + vector(1)[1:]),
    "item error": bad_item(error={"message": "x"}),
    "item object mismatch": bad_item(object="text"),
    "data not a list": embed_body(2, data={"0": vector(0)}),
    "not an object": [vector(0), vector(1)],
}


@pytest.mark.parametrize("case", sorted(BAD_EMBED_ANSWERS))
def test_embed_rejects_malformed_answers(env, case):
    with pytest.raises(prov.ProviderError):
        make(env, Fake(embed=BAD_EMBED_ANSWERS[case])).embed(["a", "b"])


# --- one alias per pinned route: Azure's and Cohere's own ids -----------------

AZURE_ID = "text-embedding-3-large"
COHERE_ID = "rerank-v5.0-pro"


def test_each_alias_belongs_to_one_spelled_out_pinned_route():
    assert prov._ANSWER_ALIASES == {prov._EMBED: AZURE_ID, prov._RERANK: COHERE_ID}


REFUSED_EMBED_IDS = {
    "Azure's id, provider missing": embed_body(2, model=AZURE_ID),
    "Azure's id, provider null": embed_body(2, model=AZURE_ID, provider=None),
    "Azure's id, provider lowercase": embed_body(2, model=AZURE_ID, provider="azure"),
    "Azure's id, provider padded": embed_body(2, model=AZURE_ID, provider="Azure "),
    "Azure's id, provider in a list": embed_body(2, model=AZURE_ID, provider=["Azure"]),
    "Azure's id, another provider": embed_body(2, model=AZURE_ID, provider="OpenAI"),
    "model missing, Azure": {k: v for k, v in embed_body(2, provider="Azure").items() if k != "model"},
    "model null, Azure": embed_body(2, model=None, provider="Azure"),
    "model in a list, Azure": embed_body(2, model=[AZURE_ID], provider="Azure"),
    "model a number, Azure": embed_body(2, model=3, provider="Azure"),
    "model in another case, Azure": embed_body(2, model="Text-Embedding-3-Large", provider="Azure"),
    "model padded, Azure": embed_body(2, model=AZURE_ID + " ", provider="Azure"),
    "model with another prefix, Azure": embed_body(2, model="azure/" + AZURE_ID, provider="Azure"),
    "model with a suffix, Azure": embed_body(2, model=AZURE_ID + "-2024", provider="Azure"),
    "another bare model, Azure": embed_body(2, model="text-embedding-3-small", provider="Azure"),
    "another canonical model, Azure": embed_body(2, model="openai/text-embedding-3-small", provider="Azure"),
}


@pytest.mark.parametrize("case", sorted(REFUSED_EMBED_IDS))
def test_embed_refuses_every_other_model_and_provider_pair(env, case):
    with pytest.raises(prov.ProviderError) as info:
        make(env, Fake(embed=REFUSED_EMBED_IDS[case])).embed(["a", "b"])
    assert str(info.value) == "embedding answer names another model"


@pytest.mark.parametrize("provider", [None, "azure", "OpenAI", ["Azure"]])
def test_embed_refuses_the_canonical_id_with_a_contradicting_provider(env, provider):
    with pytest.raises(prov.ProviderError) as info:
        make(env, Fake(embed=embed_body(2, provider=provider))).embed(["a", "b"])
    assert str(info.value) == "embedding answer names another provider"


AZURE_ANSWERS_STILL_CHECKED = {
    "too few": (embed_body(1, model=AZURE_ID, provider="Azure"), "embedding answer has the wrong shape or count"),
    "object mismatch": (
        embed_body(2, model=AZURE_ID, provider="Azure", object="chat.completion"),
        "embedding answer has the wrong shape or count",
    ),
    "short vector": ({**bad_item(embedding=vector(1, 1536)), "model": AZURE_ID, "provider": "Azure"},
                     "embedding has the wrong shape"),
    "zero vector": ({**bad_item(embedding=[0.0] * 3072), "model": AZURE_ID, "provider": "Azure"},
                    "embedding is not a finite nonzero vector"),
}


@pytest.mark.parametrize("case", sorted(AZURE_ANSWERS_STILL_CHECKED))
def test_azures_id_skips_none_of_the_other_answer_checks(env, case):
    answer, message = AZURE_ANSWERS_STILL_CHECKED[case]
    with pytest.raises(prov.ProviderError) as info:
        make(env, Fake(embed=answer)).embed(["a", "b"])
    assert str(info.value) == message


@pytest.mark.parametrize(
    "pin, answered, accepted",
    [
        pytest.param({"model": "openai/text-embedding-3-small"}, "openai/text-embedding-3-small", True, id="model, own id"),
        pytest.param({"model": "openai/text-embedding-3-small"}, AZURE_ID, False, id="model, old alias"),
        pytest.param({"model": "openai/text-embedding-3-small"}, "text-embedding-3-small", False, id="model, bare id"),
        pytest.param({"slug": "azure/eu"}, "openai/text-embedding-3-large", True, id="endpoint, own id"),
        pytest.param({"slug": "azure/eu"}, AZURE_ID, False, id="endpoint, old alias"),
    ],
)
def test_a_changed_embedding_pin_accepts_no_alias(env, pin, answered, accepted):
    route = prov._EMBED._replace(**pin)
    env.setattr(prov, "_EMBED", route)
    fake = Fake(
        zdr=listing(entry(model_id=route.model, tag=route.slug)),
        embed=embed_body(2, model=answered, provider="Azure"),
    )
    if accepted:
        assert make(env, fake).embed(["a", "b"]) == [vector(0), vector(1)]
    else:
        with pytest.raises(prov.ProviderError) as info:
            make(env, fake).embed(["a", "b"])
        assert str(info.value) == "embedding answer names another model"
    (post,) = fake.posts()
    assert json.loads(post.content)["model"] == route.model
    assert json.loads(post.content)["provider"]["only"] == [route.slug]


def repinned(name, pinned, new):
    """The module's own source with one pin constant edited, as a later change might."""
    module = ast.parse(Path(prov.__file__).read_text(encoding="utf-8"))
    (pin,) = [
        node
        for node in module.body
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets)
    ]
    assert ast.literal_eval(pin.value) == pinned
    pin.value = ast.copy_location(ast.Constant(new), pin.value)
    edited = types.ModuleType("repinned_provider")
    exec(compile(module, "<repinned>", "exec"), vars(edited))
    return edited


def test_a_module_edited_to_another_pin_accepts_no_alias(env):
    edited = repinned("EMBED_MODEL", "openai/text-embedding-3-large", "openai/text-embedding-3-small")
    fake = Fake(
        zdr=listing(entry(model_id="openai/text-embedding-3-small")),
        embed=embed_body(2, model=AZURE_ID, provider="Azure"),
    )
    with pytest.raises(edited.ProviderError) as info:
        edited.Provider(transport=fake.transport()).embed(["a", "b"])
    assert str(info.value) == "embedding answer names another model"
    assert json.loads(fake.posts()[0].content)["model"] == "openai/text-embedding-3-small"


def without_index(body):
    for item in body["data"]:
        del item["index"]
    return body


def test_singleton_embedding_may_omit_its_index(env):
    # OpenRouter's schema lists index but does not require it; one input, one item is unambiguous.
    assert make(env, Fake(embed=without_index(embed_body(1)))).embed(["a"]) == [vector(0)]


SINGLETON_INDEX_FAILURES = {
    "null index": embed_body(1, data=[{"object": "embedding", "index": None, "embedding": vector(0)}]),
    "string index": embed_body(1, data=[{"object": "embedding", "index": "0", "embedding": vector(0)}]),
    "bool index": embed_body(1, data=[{"object": "embedding", "index": False, "embedding": vector(0)}]),
    "out of range": embed_body(1, data=[{"object": "embedding", "index": 1, "embedding": vector(0)}]),
    "two items, no index": without_index(embed_body(2)),
    "two items, one index": {**embed_body(2), "data": [embed_body(1)["data"][0], without_index(embed_body(1))["data"][0]]},
}


@pytest.mark.parametrize("case", sorted(SINGLETON_INDEX_FAILURES))
def test_singleton_input_still_rejects_bad_or_extra_indices(env, case):
    with pytest.raises(prov.ProviderError):
        make(env, Fake(embed=SINGLETON_INDEX_FAILURES[case])).embed(["a"])


def test_batches_still_need_every_index(env):
    with pytest.raises(prov.ProviderError):
        make(env, Fake(embed=without_index(embed_body(2)))).embed(["a", "b"])


@pytest.mark.parametrize("literal", [b"NaN", b"Infinity", b"-Infinity", b"1e999"])
def test_embed_rejects_non_finite_numbers(env, literal):
    raw = json.dumps(embed_body(1)).replace(", 0.375,", f", {literal.decode()},", 1).encode()
    assert b", " + literal + b"," in raw
    with pytest.raises(prov.ProviderError):
        make(env, Fake(embed=httpx.Response(200, content=raw))).embed(["a"])


def test_duplicate_json_keys_are_ambiguous(env):
    raw = json.dumps(embed_body(1))[:-1] + ', "model": "openai/text-embedding-3-small"}'
    with pytest.raises(prov.ProviderError):
        make(env, Fake(embed=httpx.Response(200, content=raw.encode()))).embed(["a"])
    raw = json.dumps(listing())[:-1] + ', "data": []}'
    with pytest.raises(prov.ProviderError):
        make(env, Fake(zdr=httpx.Response(200, content=raw.encode()), embed=embed_body(1))).embed(["a"])


@pytest.mark.parametrize("status", [201, 204, 301, 302, 307, 400, 401, 402, 403, 404, 429, 500, 502, 503])
def test_any_status_but_200_fails_closed(env, status):
    fake = Fake(embed=httpx.Response(status, json=embed_body(1), headers={"location": "https://example.invalid/"}))
    with pytest.raises(prov.ProviderError):
        make(env, fake).embed(["a"])
    assert len(fake.posts()) == 1


def test_compressed_answer_is_refused(env):
    import gzip

    raw = gzip.compress(json.dumps(embed_body(1)).encode())
    answer = httpx.Response(200, content=raw, headers={"content-encoding": "gzip"})
    with pytest.raises(prov.ProviderError):
        make(env, Fake(embed=answer)).embed(["a"])


def test_oversized_answer_is_refused(env):
    env.setattr(prov, "_MAX_ANSWER", 4096)
    with pytest.raises(prov.ProviderError):
        make(env, Fake(embed=embed_body(1))).embed(["a"])


# --- rerank -----------------------------------------------------------------

PASSAGES = ["p0", "p1", "p2", "p3"]


def rerank_answer(pairs, **over):
    body = rerank_body(pairs, **over)
    for item in body["results"]:
        item["document"] = {"text": PASSAGES[item["index"]]}
    return body


def test_rerank_checks_zdr_then_posts_the_strict_policy(env):
    fake = Fake(rerank=rerank_answer([(2, 0.9), (0, 0.5)]))
    assert make(env, fake).rerank("which?", PASSAGES, 2) == [(2, 0.9), (0, 0.5)]
    first, second = fake.requests
    assert (first.method, str(first.url)) == ("GET", "https://openrouter.ai/api/v1/endpoints/zdr")
    assert (second.method, str(second.url)) == ("POST", "https://openrouter.ai/api/v1/rerank")
    assert second.headers["authorization"] == "Bearer " + KEY
    assert json.loads(second.content) == {
        "model": "cohere/rerank-5-pro",
        "query": "which?",
        "documents": PASSAGES,
        "top_n": 2,
        "provider": {"only": ["cohere"], "allow_fallbacks": False, "zdr": True, "data_collection": "deny"},
    }


def test_rerank_accepts_ties_integer_scores_and_no_provider_field(env):
    body = rerank_answer([(1, 1), (3, 0.25), (0, 0.25)])
    del body["provider"]
    assert make(env, Fake(rerank=body)).rerank("q", PASSAGES, 3) == [(1, 1.0), (3, 0.25), (0, 0.25)]


def test_rerank_and_embed_verify_their_own_endpoints(env):
    fake = Fake(zdr=listing(EMBED_ENTRY), rerank=rerank_answer([(0, 0.5)]), embed=embed_body(1))
    p = make(env, fake)
    with pytest.raises(prov.ProviderError):
        p.rerank("q", PASSAGES, 1)
    assert p.embed(["a"]) == [vector(0)]
    assert [r.url.path for r in fake.posts()] == ["/api/v1/embeddings"]


@pytest.mark.parametrize(
    "zdr",
    [
        listing(EMBED_ENTRY, {**RERANK_ENTRY, "safety_retention": True}),
        listing(EMBED_ENTRY, {**RERANK_ENTRY, "tag": "azure/eu", "provider_name": "Azure"}),
        listing(EMBED_ENTRY, RERANK_ENTRY, {**RERANK_ENTRY, "tag": "cohere/eu"}),
        listing(EMBED_ENTRY, {**RERANK_ENTRY, "model_id": "cohere/rerank-5-fast"}),
    ],
)
def test_rerank_refuses_without_its_exact_zdr_endpoint(env, zdr):
    fake = Fake(zdr=zdr, rerank=rerank_answer([(0, 0.5)]))
    with pytest.raises(prov.ProviderError):
        make(env, fake).rerank("q", PASSAGES, 1)
    assert fake.posts() == []


BAD_RERANK_CALLS = {
    "empty query": ("", PASSAGES, 1),
    "query not a string": (["q"], PASSAGES, 1),
    "query too long": ("q" * 2049, PASSAGES, 1),
    "query too many bytes": ("\U0001f600" * 2001, PASSAGES, 1),
    "no passages": ("q", [], 1),
    "sixty-one passages": ("q", ["p"] * 61, 1),
    "passages tuple": ("q", tuple(PASSAGES), 1),
    "empty passage": ("q", ["p", ""], 1),
    "passage too long": ("q", ["p" * 2049], 1),
    "passage lone surrogate": ("q", ["\udfff"], 1),
    "limit zero": ("q", PASSAGES, 0),
    "limit above passages": ("q", PASSAGES, 5),
    "limit above ten": ("q", ["p"] * 20, 11),
    "limit bool": ("q", PASSAGES, True),
    "limit float": ("q", PASSAGES, 2.0),
    "limit string": ("q", PASSAGES, "2"),
}


@pytest.mark.parametrize("case", sorted(BAD_RERANK_CALLS))
def test_rerank_rejects_out_of_contract_input_before_any_request(env, case):
    fake = Fake(rerank=rerank_answer([(0, 0.5)]))
    with pytest.raises(prov.ProviderError):
        make(env, fake).rerank(*BAD_RERANK_CALLS[case])
    assert fake.requests == []


def test_rerank_accepts_the_contract_edges(env):
    passages = ["p" * 2048] * 60
    pairs = [(i, 1 - i / 10) for i in range(10)]
    body = rerank_body(pairs)
    for item in body["results"]:
        item["document"] = {"text": passages[item["index"]]}
    assert make(env, Fake(rerank=body)).rerank("q" * 2048, passages, 10) == pairs


def bad_result(position, **over):
    body = rerank_answer([(2, 0.9), (0, 0.5)])
    body["results"][position].update(over)
    return body


BAD_RERANK_ANSWERS = {
    "model missing": {k: v for k, v in rerank_answer([(2, 0.9), (0, 0.5)]).items() if k != "model"},
    "model mismatch": rerank_answer([(2, 0.9), (0, 0.5)], model="cohere/rerank-v3.5"),
    "model null": rerank_answer([(2, 0.9), (0, 0.5)], model=None),
    "provider mismatch": rerank_answer([(2, 0.9), (0, 0.5)], provider="Azure"),
    "provider null": rerank_answer([(2, 0.9), (0, 0.5)], provider=None),
    "error alongside results": rerank_answer([(2, 0.9), (0, 0.5)], error={"code": 502, "message": "x"}),
    "results missing": {k: v for k, v in rerank_answer([(2, 0.9), (0, 0.5)]).items() if k != "results"},
    "too few": rerank_answer([(2, 0.9)]),
    "too many": rerank_answer([(2, 0.9), (0, 0.5), (1, 0.1)]),
    "ascending": rerank_answer([(0, 0.5), (2, 0.9)]),
    "duplicate index": bad_result(1, index=2),
    "index out of range": bad_result(1, index=4, document={"text": "p3"}),
    "negative index": bad_result(1, index=-1),
    "bool index": bad_result(1, index=False),
    "index missing": {**rerank_answer([(2, 0.9)]), "results": [{"relevance_score": 0.9, "document": {"text": "p2"}}]},
    "score missing": bad_result(1, relevance_score=None),
    "score string": bad_result(1, relevance_score="0.5"),
    "score bool": bad_result(1, relevance_score=False),
    "score above one": bad_result(0, relevance_score=1.5),
    "score below zero": bad_result(1, relevance_score=-0.1),
    "document missing": {**rerank_answer([(2, 0.9)]), "results": [{"index": 2, "relevance_score": 0.9}]},
    "document of another passage": bad_result(1, document={"text": "p1"}),
    "document not an object": bad_result(1, document="p0"),
    "item error": bad_result(1, error={"message": "x"}),
    "not an object": [[2, 0.9], [0, 0.5]],
}


@pytest.mark.parametrize("case", sorted(BAD_RERANK_ANSWERS))
def test_rerank_rejects_malformed_answers(env, case):
    with pytest.raises(prov.ProviderError):
        make(env, Fake(rerank=BAD_RERANK_ANSWERS[case])).rerank("q", PASSAGES, 2)


TOP_TWO = [(2, 0.9), (0, 0.5)]
REFUSED_RERANK_IDS = {
    "pinned id without its prefix, Cohere": rerank_answer(TOP_TWO, model="rerank-5-pro"),
    "Azure's id, Azure": rerank_answer(TOP_TWO, model=AZURE_ID, provider="Azure"),
    "Azure's id, Cohere": rerank_answer(TOP_TWO, model=AZURE_ID),
    "Cohere's id, provider missing": {k: v for k, v in rerank_answer(TOP_TWO, model=COHERE_ID).items() if k != "provider"},
    "Cohere's id, provider null": rerank_answer(TOP_TWO, model=COHERE_ID, provider=None),
    "Cohere's id, provider lowercase": rerank_answer(TOP_TWO, model=COHERE_ID, provider="cohere"),
    "Cohere's id, provider padded": rerank_answer(TOP_TWO, model=COHERE_ID, provider="Cohere "),
    "Cohere's id, provider in a list": rerank_answer(TOP_TWO, model=COHERE_ID, provider=["Cohere"]),
    "Cohere's id, another provider": rerank_answer(TOP_TWO, model=COHERE_ID, provider="Azure"),
    "model null, Cohere": rerank_answer(TOP_TWO, model=None),
    "model in a list, Cohere": rerank_answer(TOP_TWO, model=[COHERE_ID]),
    "model in another case, Cohere": rerank_answer(TOP_TWO, model="Rerank-v5.0-Pro"),
    "model padded, Cohere": rerank_answer(TOP_TWO, model=COHERE_ID + " "),
    "model with a prefix, Cohere": rerank_answer(TOP_TWO, model="cohere/" + COHERE_ID),
    "model with a suffix, Cohere": rerank_answer(TOP_TWO, model=COHERE_ID + "-2026"),
    "another version, Cohere": rerank_answer(TOP_TWO, model="rerank-v5-pro"),
    "older model, Cohere": rerank_answer(TOP_TWO, model="rerank-v3.5"),
    "fast variant, Cohere": rerank_answer(TOP_TWO, model="rerank-v5.0-fast"),
    "canonical fast model, Cohere": rerank_answer(TOP_TWO, model="cohere/rerank-5-fast"),
}


@pytest.mark.parametrize("case", sorted(REFUSED_RERANK_IDS))
def test_rerank_refuses_every_other_model_and_provider_pair(env, case):
    with pytest.raises(prov.ProviderError) as info:
        make(env, Fake(rerank=REFUSED_RERANK_IDS[case])).rerank("q", PASSAGES, 2)
    assert str(info.value) == "rerank answer names another model"


COHERE_ANSWERS_STILL_CHECKED = {
    "too few": (rerank_answer([(2, 0.9)], model=COHERE_ID), "rerank answer has the wrong count"),
    "ascending": (rerank_answer([(0, 0.5), (2, 0.9)], model=COHERE_ID), "rerank answer is not ordered by descending score"),
    "duplicate index": ({**bad_result(1, index=2), "model": COHERE_ID}, "answer index is missing, out of range or repeated"),
    "score above one": ({**bad_result(0, relevance_score=1.5), "model": COHERE_ID}, "rerank score is not a number from 0 to 1"),
    "document of another passage": (
        {**bad_result(1, document={"text": "p1"}), "model": COHERE_ID},
        "rerank result does not echo its passage",
    ),
    "item error": ({**bad_result(1, error={"message": "x"}), "model": COHERE_ID}, "rerank answer is malformed or carries an error"),
}


@pytest.mark.parametrize("case", sorted(COHERE_ANSWERS_STILL_CHECKED))
def test_cohere_id_skips_none_of_the_other_answer_checks(env, case):
    answer, message = COHERE_ANSWERS_STILL_CHECKED[case]
    assert answer["model"] == COHERE_ID and answer["provider"] == "Cohere"
    with pytest.raises(prov.ProviderError) as info:
        make(env, Fake(rerank=answer)).rerank("q", PASSAGES, 2)
    assert str(info.value) == message


@pytest.mark.parametrize(
    "pin, answered, accepted",
    [
        pytest.param({"model": "cohere/rerank-5-fast"}, "cohere/rerank-5-fast", True, id="model, own id"),
        pytest.param({"model": "cohere/rerank-5-fast"}, COHERE_ID, False, id="model, old alias"),
        pytest.param({"model": "cohere/rerank-5-fast"}, "rerank-v5.0-fast", False, id="model, bare id"),
        pytest.param({"slug": "cohere/eu"}, "cohere/rerank-5-pro", True, id="endpoint, own id"),
        pytest.param({"slug": "cohere/eu"}, COHERE_ID, False, id="endpoint, old alias"),
    ],
)
def test_a_changed_rerank_pin_accepts_no_alias(env, pin, answered, accepted):
    route = prov._RERANK._replace(**pin)
    env.setattr(prov, "_RERANK", route)
    fake = Fake(
        zdr=listing({**RERANK_ENTRY, "model_id": route.model, "tag": route.slug}),
        rerank=rerank_answer(TOP_TWO, model=answered, provider="Cohere"),
    )
    if accepted:
        assert make(env, fake).rerank("q", PASSAGES, 2) == TOP_TWO
    else:
        with pytest.raises(prov.ProviderError) as info:
            make(env, fake).rerank("q", PASSAGES, 2)
        assert str(info.value) == "rerank answer names another model"
    (post,) = fake.posts()
    assert json.loads(post.content)["model"] == route.model
    assert json.loads(post.content)["provider"]["only"] == [route.slug]


def test_a_module_edited_to_another_rerank_pin_accepts_no_alias(env):
    edited = repinned("RERANK_MODEL", "cohere/rerank-5-pro", "cohere/rerank-5-fast")
    fake = Fake(
        zdr=listing({**RERANK_ENTRY, "model_id": "cohere/rerank-5-fast"}),
        rerank=rerank_answer(TOP_TWO, model=COHERE_ID, provider="Cohere"),
    )
    with pytest.raises(edited.ProviderError) as info:
        edited.Provider(transport=fake.transport()).rerank("q", PASSAGES, 2)
    assert str(info.value) == "rerank answer names another model"
    assert json.loads(fake.posts()[0].content)["model"] == "cohere/rerank-5-fast"


def test_rerank_index_stays_required_even_for_one_passage(env):
    # Unlike embeddings, OpenRouter's rerank result schema requires index.
    answer = {**rerank_answer([(0, 0.9)]), "results": [{"relevance_score": 0.9, "document": {"text": "p0"}}]}
    with pytest.raises(prov.ProviderError):
        make(env, Fake(rerank=answer)).rerank("q", ["p0"], 1)


# --- failures stay content-free ---------------------------------------------

CANARY = "canary-7f3a-private-passage"


def assert_bare(error):
    for text in (str(error), repr(error), *map(str, error.args)):
        assert CANARY not in text and KEY not in text
    assert error.__cause__ is None and error.__context__ is None


def boom(request):
    raise httpx.ConnectError(f"cannot reach {CANARY} {KEY}", request=request)


def explode(request):
    raise KeyError(CANARY)


FAILURES = {
    "upstream error body": Fake(embed=httpx.Response(500, json={"error": {"message": CANARY}})),
    "denied with detail": Fake(embed=httpx.Response(403, json={"error": {"code": 403, "message": CANARY}})),
    "broken json": Fake(embed=httpx.Response(200, content=("{" + CANARY).encode())),
    "malformed answer": Fake(embed={"data": [{"embedding": CANARY}], "model": CANARY}),
    "zdr list garbage": Fake(zdr={"data": [{"model_id": EMBED_MODEL_ID, "tag": CANARY}]}, embed=embed_body(1)),
    "transport error": Fake(embed=boom),
    "unexpected exception": Fake(embed=explode),
    "timeout": Fake(embed=lambda r: (_ for _ in ()).throw(httpx.ReadTimeout(CANARY, request=r))),
}


@pytest.mark.parametrize("case", sorted(FAILURES))
def test_failures_carry_no_content_key_or_cause(env, case):
    with pytest.raises(prov.ProviderError) as info:
        make(env, FAILURES[case]).embed([CANARY])
    assert_bare(info.value)


def test_input_errors_carry_no_content(env):
    with pytest.raises(prov.ProviderError) as info:
        make(env, Fake()).embed([CANARY * 200])
    assert_bare(info.value)
    with pytest.raises(prov.ProviderError) as info:
        make(env, Fake()).rerank(CANARY, [CANARY], 2)
    assert_bare(info.value)


def test_configuration_errors_carry_no_key(env):
    env.setenv("OPENROUTER_API_KEY", KEY + CANARY + "!")
    with pytest.raises(prov.ProviderError) as info:
        prov.Provider()
    assert_bare(info.value)


# --- the synthetic operator smoke -------------------------------------------

SMOKE_LISTING = listing(
    EMBED_ENTRY,
    RERANK_ENTRY,
    {**EMBED_ENTRY, "model_id": "openai/text-embedding-3-small"},
    {**RERANK_ENTRY, "model_id": "cohere/rerank-5-fast"},
)


def denial(status):
    # OpenRouter shares 403 between allowlists, budgets, data regions and content checks, with
    # no documented discriminator: this one reads like a budget block and must never be shown.
    return httpx.Response(status, json={"error": {"code": status, "message": CANARY + " budget limit reached"}})


def smoke_fake(probe_status=403, top=1, embed_over=None, rerank_over=None):
    def embed(request):
        body = json.loads(request.content)
        if body["model"] != prov.EMBED_MODEL:
            return denial(probe_status)
        return httpx.Response(200, json=embed_body(len(body["input"]), **(embed_over or {})))

    def rerank(request):
        body = json.loads(request.content)
        if body["model"] != prov.RERANK_MODEL:
            return denial(probe_status)
        answer = rerank_body([(top, 0.8)], **(rerank_over or {}))
        answer["results"][0]["document"] = {"text": body["documents"][top]}
        return httpx.Response(200, json=answer)

    return Fake(zdr=SMOKE_LISTING, embed=embed, rerank=rerank)


def test_smoke_sends_only_synthetic_text_and_expects_both_denials(env, capsys):
    fake = smoke_fake()
    assert prov.main(["--smoke"], transport=fake.transport()) == 0
    synthetic = {*prov.SMOKE_TEXTS, prov.SMOKE_QUERY}
    sent = [json.loads(r.content) for r in fake.posts()]
    assert [(b["model"], r.url.path) for b, r in zip(sent, fake.posts())] == [
        ("openai/text-embedding-3-large", "/api/v1/embeddings"),
        ("cohere/rerank-5-pro", "/api/v1/rerank"),
        ("openai/text-embedding-3-small", "/api/v1/embeddings"),
        ("cohere/rerank-5-fast", "/api/v1/rerank"),
    ]
    for body in sent:
        texts = body.get("input", []) + body.get("documents", []) + ([body["query"]] if "query" in body else [])
        assert texts and set(texts) <= synthetic
        assert body["provider"] == {
            "only": [body["provider"]["only"][0]],
            "allow_fallbacks": False,
            "zdr": True,
            "data_collection": "deny",
        }
    out = capsys.readouterr()
    assert KEY not in out.out + out.err and CANARY not in out.out + out.err


def test_smoke_reports_only_what_it_observed(env, capsys):
    # A 403 that is really a budget block must not read as proof of the model allowlist.
    assert prov.main(["--smoke"], transport=smoke_fake().transport()) == 0
    lines = capsys.readouterr().out.splitlines()
    assert sum(line.endswith(": HTTP 403 observed, cause not checked") for line in lines) == 2
    for claim in ("enforced", "passed", "proof", "allowlist works"):
        assert not any(claim in line for line in lines)
    checks = [line for line in lines if line.startswith("check ")]
    assert checks == list(prov.OPERATOR_CHECKS)
    assert [topic in check for topic, check in zip(("allowlist", "assigned", "403"), checks)] == [True] * 3
    assert lines[-1] == prov.STOP


@pytest.mark.parametrize("probe_status", [200, 400, 404, 429, 500])
def test_smoke_fails_unless_the_guardrail_answers_403(env, probe_status, capsys):
    assert prov.main(["--smoke"], transport=smoke_fake(probe_status).transport()) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[-2].startswith("smoke FAILED") and lines[-1] == prov.STOP
    assert not any(line.startswith("check ") for line in lines)


def test_smoke_does_not_count_a_late_403(env, clock, capsys):
    fake = smoke_fake()
    inner = fake.answers["/api/v1/embeddings"]

    def late(request):
        if json.loads(request.content)["model"] != prov.EMBED_MODEL:
            clock.now += 21
        return inner(request)

    fake.answers["/api/v1/embeddings"] = late
    assert prov.main(["--smoke"], transport=fake.transport()) == 1
    out = capsys.readouterr().out
    assert "too slow" in out and "observed" not in out


def test_smoke_accepts_both_aliases_like_the_service(env, capsys):
    fake = smoke_fake(
        embed_over={"model": AZURE_ID, "provider": "Azure"}, rerank_over={"model": COHERE_ID, "provider": "Cohere"}
    )
    assert prov.main(["--smoke"], transport=fake.transport()) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[:4] == [
        "ok   embeddings: 2 finite nonzero vectors of 3072 from openai/text-embedding-3-large via azure",
        "ok   rerank: cohere/rerank-5-pro via cohere ranked the synthetic passages as expected",
        "seen probe openai/text-embedding-3-small via azure: HTTP 403 observed, cause not checked",
        "seen probe cohere/rerank-5-fast via cohere: HTTP 403 observed, cause not checked",
    ]
    assert lines[-1] == prov.STOP
    policy = {"allow_fallbacks": False, "zdr": True, "data_collection": "deny"}
    sent = [json.loads(r.content) for r in fake.posts()]
    assert [(body["model"], body["provider"]) for body in sent] == [
        ("openai/text-embedding-3-large", {"only": ["azure"], **policy}),
        ("cohere/rerank-5-pro", {"only": ["cohere"], **policy}),
        ("openai/text-embedding-3-small", {"only": ["azure"], **policy}),
        ("cohere/rerank-5-fast", {"only": ["cohere"], **policy}),
    ]


def test_smoke_refuses_azures_model_id_without_azure(env, capsys):
    fake = smoke_fake(embed_over={"model": "text-embedding-3-large"})
    assert prov.main(["--smoke"], transport=fake.transport()) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines == ["smoke FAILED: embedding answer names another model", prov.STOP]
    assert [r.url.path for r in fake.posts()] == ["/api/v1/embeddings"]


def test_smoke_fails_when_the_ranking_is_wrong(env, capsys):
    fake = smoke_fake(top=0)
    assert prov.main(["--smoke"], transport=fake.transport()) == 1
    assert len(fake.posts()) == 2


def test_each_model_is_checked_against_the_zdr_list_on_its_own(env, capsys):
    fake = smoke_fake()
    fake.zdr = listing(EMBED_ENTRY, RERANK_ENTRY)  # the probe models have no ZDR endpoint here
    assert prov.main(["--smoke"], transport=fake.transport()) == 1
    assert [json.loads(r.content)["model"] for r in fake.posts()] == [prov.EMBED_MODEL, prov.RERANK_MODEL]


def test_smoke_respects_the_kill_switch(env, capsys):
    env.setenv("KNOWLEDGE_ZDR_VERIFIED", "false")
    fake = smoke_fake()
    assert prov.main(["--smoke"], transport=fake.transport()) == 1
    assert fake.requests == []


@pytest.mark.parametrize("argv", [[], ["--smoke", "my private note"], ["private"], ["--smoke=x"]])
def test_smoke_takes_no_input(env, argv, capsys):
    fake = smoke_fake()
    assert prov.main(argv, transport=fake.transport()) == 2
    assert fake.requests == []


def test_operator_doc_requires_zdr_only_and_matches_the_code():
    from pathlib import Path

    doc = (Path(__file__).parents[1] / "PROVIDER.md").read_text(encoding="utf-8")
    required = [
        *(f"`enforce_zdr_{group}`: `true`" for group in ("anthropic", "google", "openai", "xai", "other")),
        *(f"`allow_safety_retention_{group}`: `false`" for group in ("google", "other", "openai")),
        "`allow_provisional_providers`: `false`",
        "`KNOWLEDGE_ZDR_VERIFIED=true`",
        "python -m knowledge.provider --smoke",
        *prov.OPERATOR_CHECKS,
        prov.STOP,
    ]
    for route in (prov._EMBED, prov._RERANK, *(route for route, _ in prov._PROBES)):
        required += [f"`{route.model}`", f"`{route.slug}`"]
    missing = [phrase for phrase in required if phrase not in doc]
    assert missing == []
