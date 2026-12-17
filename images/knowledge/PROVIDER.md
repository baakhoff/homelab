# OpenRouter provider

`knowledge/provider.py` is the knowledge service's only path to a model. It makes
embeddings with `openai/text-embedding-3-large` (3072 dimensions) and reranks with
`cohere/rerank-5-pro`, both through OpenRouter, each pinned to one zero-data-retention
(ZDR) endpoint with no fallback. It depends on `httpx` only.

The code cannot see the OpenRouter account, the guardrail or the key's settings. Those
are the operator's job (see "Operator setup" below), and the service stays off until the
operator says they are done.

## Interface

- `Provider()` reads two environment variables and raises `ProviderError` unless both hold:
  - `KNOWLEDGE_ZDR_VERIFIED` is exactly `true`. Any other value, including `True`, `1`
    or `true ` with a space, disables the provider. Setting `KNOWLEDGE_ZDR_VERIFIED=true`
    is the operator's statement that every check below passed. A key alone enables
    nothing.
  - `OPENROUTER_API_KEY` is a dedicated OpenRouter key (`sk-or-…`).
- `.embed(texts)` takes a list of 1 to 16 nonempty strings, each at most 2048 Unicode
  codepoints and 8000 UTF-8 bytes. It returns one list of 3072 floats per text, in input
  order.
- `.rerank(query, texts, limit)` takes a query under the same per-text limits, a list of
  1 to 60 such passages and an integer `limit` from 1 to `min(10, len(texts))`. It returns
  `limit` pairs of (original index, score), highest score first.
- Every failure raises `ProviderError`. Nothing is retried and nothing falls back.

## Safeguards

**Destination.** The origin is the constant `https://openrouter.ai`. No setting, argument
or environment variable changes it. The HTTP client ignores proxy and certificate
variables (`trust_env=False`) and never follows redirects: a 3xx answer is a failure.

**Kill switch.** `KNOWLEDGE_ZDR_VERIFIED` is read again before every request, not only at
start. If it is not exactly `true`, the call fails before any network traffic.

**ZDR check before sending.** Before inference, the module fetches OpenRouter's public
ZDR endpoint list (`GET /api/v1/endpoints/zdr`, sent without the key) and requires, for
the model it is about to call:

- exactly one listed endpoint from that provider: tag `azure` (provider `Azure`) for
  embeddings, tag `cohere` (provider `Cohere`) for reranking. A regional variant such as
  `azure/eu` beside it counts as ambiguous, and so does a duplicate;
- `safety_retention` present and exactly `false`;
- a well-formed list: an object with a `data` array of objects, no `error`, and a string
  `tag` on every entry for the model.

Anything else (a missing endpoint, another provider name, an HTTP error, bad JSON) blocks
the request. A passing check is reused for at most 60 seconds for that model and endpoint.
A failed check is never cached, and a clock that moves backwards forces a new check.

**Request policy.** Every inference request carries
`"provider": {"only": [<tag>], "allow_fallbacks": false, "zdr": true, "data_collection": "deny"}`
with the fixed model id, and nothing else beyond the inputs (`input` and
`"encoding_format": "float"`, or `query`, `documents` and `top_n`). The module sends no
`plugins`, `tools`, `user`, `session_id` or `trace` fields.

**Bounds.** Connect and pool waits are 5 s, each read or write waits at most 15 s, and an
answer still arriving 20 s after the request started is abandoned. Answers must be
`identity`-encoded (compressed answers are refused) and at most 8 MiB, checked against
`Content-Length` and while reading.

**Answer checks.** Only HTTP 200 is accepted. JSON is parsed strictly: duplicate keys,
`NaN`, `Infinity` and numbers that overflow are rejected. Then:

- Embeddings: a top-level object with no `error`, `object` equal to `"list"`, `model`
  present and equal to `openai/text-embedding-3-large`, and `provider`, if present, equal
  to `Azure`. `data` holds exactly one item per input, none with `error`, each with
  `object` `"embedding"` and an integer `index` that is in range and not repeated. Each
  `embedding` has exactly 3072 JSON numbers (not booleans or strings), not all zero.
- Rerank: a top-level object with no `error`, `model` present and equal to
  `cohere/rerank-5-pro`, and `provider`, if present, equal to `Cohere` (a `null` or any
  other value is a contradiction and fails). `results` holds exactly `limit` items, none
  with `error`, each with an in-range, unrepeated integer `index`, a numeric
  `relevance_score` from 0 to 1, and a `document.text` equal to the passage sent at that
  index. Scores must not increase down the list.

**No content in errors or logs.** `ProviderError` messages are fixed phrases plus at most
an API path, an HTTP status or one of the module's own model ids. They never include
inputs, answers, upstream error bodies or the key, and they carry no chained exception.
The module writes no logs. `repr(Provider())` is `Provider()`.

## Limitations

- The public ZDR list is what OpenRouter publishes about an endpoint. The module checks it;
  it cannot check what a provider does.
- `provider.zdr: true` on a request also admits Safety Retention endpoints unless the
  account or a guardrail is set to ZDR only. The module's own list check rejects Safety
  Retention endpoints for its two models, but the routing restriction itself is only as
  strict as the guardrail below.
- OpenRouter screens all inference traffic, including ZDR traffic, for child sexual abuse
  material in flight and may keep flagged content for review and reporting.
- The list can change up to 60 seconds before the module notices.
- If OpenRouter starts requiring a key for the list, changes its shape, or stops echoing
  `document.text` in rerank results, every call fails until the module is updated.
- The module cannot read account settings, the guardrail or the key's limits: that needs
  a management key, which the service must never hold.
- The smoke below proves that the key works, that both pinned endpoints answer correctly
  and that the model allowlist refuses other models. It cannot prove the Safety Retention,
  logging, broadcast, plugin or BYOK settings; those are checked by reading them.

## Operator setup

Do all of this before setting `KNOWLEDGE_ZDR_VERIFIED=true` for the service, and again
after any change to the account, the guardrail, the key or this module.

### 1. A dedicated key

Create an OpenRouter API key used by the knowledge service and nothing else, with its own
credit limit. The lower of the key limit and the guardrail budget applies. A new or
rotated key has no guardrail until one is assigned to it.

### 2. A dedicated guardrail, ZDR only

Create a guardrail and assign it to that key under the guardrail's **API Keys** section.
A guardrail enforces nothing until it is assigned, and a key takes one directly assigned
guardrail. Set:

- **Zero Data Retention** on for every model group:
  - `enforce_zdr_anthropic`: `true`
  - `enforce_zdr_google`: `true`
  - `enforce_zdr_openai`: `true`
  - `enforce_zdr_xai`: `true`
  - `enforce_zdr_other`: `true`
- **Safety Retention** set to **ZDR only** for both groups OpenRouter offers it on.
  Required ZDR only means both of these are `false`:
  - `allow_safety_retention_google`: `false` (Google models)
  - `allow_safety_retention_other`: `false` (all other models, which includes
    `cohere/rerank-5-pro`)

  Also set `allow_safety_retention_openai`: `false`. The embedding model is an OpenAI
  model; this field follows `allow_safety_retention_other` when it is `null`, but an
  earlier saved value would persist, so set it explicitly. A guardrail can only be
  stricter than the account, so these hold even if the account allows Safety Retention.
- `allow_provisional_providers`: `false`
- `enable_paid_model_training`: `false`, `enable_free_model_training`: `false`,
  `enable_free_model_publication`: `false`
- `allowed_models`: exactly `openai/text-embedding-3-large` and `cohere/rerank-5-pro`
- `allowed_providers`: exactly `azure` and `cohere`
- A budget: `limit_usd` together with `reset_interval` (OpenRouter rejects one without the
  other). Keep it small.
- `allowed_data_regions`: leave unset, or include `global`. The module only uses
  `https://openrouter.ai`.
- `enforce_verified_zdr`: optional. Turn it on only if the smoke still passes with it.

The guardrail's eligibility preview should then show `Azure` as the only endpoint for
`openai/text-embedding-3-large`, `Cohere` as the only one for `cohere/rerank-5-pro`, and
no other models.

### 3. Account settings a guardrail does not cover

- **Input & Output Logging** (Observability): off, or the dedicated key listed under
  **Excluded API Keys**.
- **Broadcast** (Settings > Observability): off, or the dedicated key excluded from every
  destination. Exclusions take precedence over inclusions.
- **OpenRouter use of inputs/outputs** (Privacy): off.
- **Default plugins** (Settings > Plugins): none enabled. ZDR does not cover plugin
  backends, and account defaults apply to requests that do not name plugins.
- **BYOK**: no provider keys on the account. A BYOK key declared as ZDR changes how
  OpenRouter classifies its traffic.
- **Training**: paid and free model training off.

### 4. The synthetic smoke

Run `python -m knowledge.provider --smoke` once, where the `knowledge` package and
`httpx` are installed, with the dedicated key in `OPENROUTER_API_KEY` and
`KNOWLEDGE_ZDR_VERIFIED=true` set for that one process only. Take the key from the secret
store; never type it on a command line or print it.

The command takes no arguments, reads no files and sends only fixed synthetic sentences
from the module. It makes four requests, each after its own ZDR list check:

1. Embed two synthetic sentences with `openai/text-embedding-3-large` on `azure`.
2. Rerank them with `cohere/rerank-5-pro` on `cohere`; the expected passage must come
   first.
3. A denial probe: `openai/text-embedding-3-small` on `azure`.
4. A denial probe: `cohere/rerank-5-fast` on `cohere`.

Both probe models have a ZDR endpoint without Safety Retention, and the probes carry the
same pinned policy as real requests. They test the model allowlist without weakening
anything: if the guardrail is wrong, one synthetic sentence still only reaches a ZDR
endpoint with fallbacks off. Each probe must be refused with HTTP 403. Any other answer,
including success, fails the smoke. The two real calls go first, so a dead key or a spent
budget fails there and cannot pass as a denial.

A passing run prints four `ok` lines, then
`smoke passed: the account and guardrail checks in PROVIDER.md are still the operator's`,
and exits 0. A failure prints `smoke FAILED: <reason>` and exits 1; wrong arguments exit
2. The two positive calls are billed.

If the smoke fails, fix the account or the guardrail. Do not edit the module, aim the
probes elsewhere, loosen the guardrail to see a different result, or enable the service.

### 5. Turning it on and off

Set `KNOWLEDGE_ZDR_VERIFIED=true` for the service only after steps 1 to 4 pass. To stop
all provider traffic, set it to anything else; the next call fails before any network
traffic (a running deployment sees the new value when it restarts). Revoking the key in
OpenRouter stops traffic at once.

## Tests

`tests/test_provider.py` drives the module through an injected `httpx.MockTransport`.
`tests/test_provider_http.py` runs it over real HTTP against a loopback server, using a
test-only transport that rewrites the fixed origin to `127.0.0.1`. The module itself has
no setting that could. Neither reaches the internet. Run from this directory:

```sh
uv run --no-project --python 3.13 --with httpx==0.28.1 --with pytest==9.2.0 \
  python -B -m pytest -p no:cacheprovider tests/test_provider.py tests/test_provider_http.py
```
