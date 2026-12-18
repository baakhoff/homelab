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

**Time limits.** Each blocking network step has its own timeout: 5 s to get a pooled
connection or to connect (TLS included) and 15 s for each wait while sending the request or
reading the answer. A call, meaning the ZDR list check when one is due plus the request,
also has a 20-second budget. The budget is checked before each request starts, when the
answer's headers arrive, after each chunk of the answer and when the answer ends. A call
found past it fails, even with a complete answer, a 403 or a probe's 404, and a request
that would start with no time left is never sent. Each step's timeout is also cut to the
time left when its request starts.

There is no hard wall-clock limit. httpx cannot cancel a step that is already waiting, and
several steps (connecting, sending the body, waiting for headers) can run between two
checks. A slow or stalled connection can therefore end a call some seconds after 20 s; one
slow read after the last check adds at most the time left when that request began, and never
more than 15 s.

**Size limits.** Answers must be `identity`-encoded (compressed answers are refused) and at
most 8 MiB, checked against `Content-Length` and while reading. No other status's body is
read, except the 404 of a smoke denial probe, under the same rules but at most 16 KiB.

**Answer checks.** Only HTTP 200 is accepted. JSON is parsed strictly: duplicate keys,
`NaN`, `Infinity` and numbers that overflow are rejected. Then:

- Embeddings: a top-level object with no `error`, `object` equal to `"list"`, `model`
  present and equal to `openai/text-embedding-3-large`, and `provider`, if present, equal
  to `Azure`. One other pair is accepted: `model` exactly `text-embedding-3-large` with
  `provider` present and exactly `Azure`, an id Azure was seen to answer with. That id
  without `provider`, or with `null` or any other provider, fails, and so does any other
  spelling of the model. The alias belongs to the pinned route
  (`openai/text-embedding-3-large` on `azure`): a module pinned to another model or
  endpoint accepts none. `data` holds exactly one item per input,
  none with `error`, each with
  `object` `"embedding"` and an integer `index` that is in range and not repeated.
  OpenRouter's schema makes `index` optional, so there is one exception: when one text was
  sent and exactly one item comes back, that item may leave `index` out. An `index` that is
  present must still be a valid integer (`null` fails), and a batch of two or more needs
  every index. Each `embedding` has exactly 3072 JSON numbers (not booleans or strings), not
  all zero.
- Rerank: a top-level object with no `error`, `model` present and equal to
  `cohere/rerank-5-pro`, and `provider`, if present, equal to `Cohere` (a `null` or any
  other value is a contradiction and fails). One other pair is accepted: `model` exactly
  `rerank-v5.0-pro` with `provider` present and exactly `Cohere`, an id Cohere was seen to
  answer with. That id without `provider`, or with `null` or any other provider, fails, and
  so does any other spelling or variant of the model, such as `rerank-v5.0-fast`. The alias
  belongs to the pinned route (`cohere/rerank-5-pro` on `cohere`): a module pinned to
  another model or endpoint accepts none. `results` holds exactly `limit` items, none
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
- The smoke below shows that the key works and that both pinned endpoints answer
  correctly, and it reports whether two other models were refused with HTTP 403, or with
  an HTTP 404 worded as a guardrail refusing the model. It
  cannot tell why they were refused, so it proves nothing about the model allowlist. It
  also cannot prove the guardrail's assignment to the key or the Safety Retention, logging,
  broadcast, plugin or BYOK settings. Those are checked by reading them.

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
- `enforce_verified_zdr`: optional. Turn it on only if the smoke still sees the expected
  answers with it.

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
same pinned policy as real requests, so a wrong guardrail still sends one synthetic
sentence only to a ZDR endpoint with fallbacks off. Each probe must be refused, with
either HTTP 403 or a guardrail-specific HTTP 404 (below); the two probes may differ. Any
other answer, including success or any other 404, fails the smoke before the next probe,
and so does a refusal that arrives after the time budget. The two real calls go first, so a
dead key fails there.

A 403 is only an observation. OpenRouter uses 403 for model and provider allowlists,
budget limits, data-region limits and content checks alike, and documents no field that
tells them apart for these APIs. A budget can also run out between the real calls and the
probes. The smoke never reads or prints the body of a 403.

A 404 counts only on a probe's own request, never on the ZDR list check or the two real
calls. Of the 404s seen on the probes, only some fields and categories were kept: an
integer `code` of `404`, a message that read as a model restriction beside data-policy
wording with the guardrail named, a string `failed_routing_step` and no `reason`. Their
words and complete key sets were not kept. The rule is intentionally narrow, chosen on
synthetic cases: a JSON object with only `error` (a string `user_id` beside it is
tolerated, not observed); `error` with only an integer `code` of `404`, a string `message`
and a `metadata` object holding only a string `failed_routing_step`, whose value is never
compared with a known step. Every clause of the message must either refuse the model
directly ("model … denied", "blocked", "not allowed" and the like, "not allowed to use the
model", or a refusal by the guardrail's model allowlist) or be the one neutral data-policy
note, endpoints matching the data policy ("endpoints must match your data policy", "no
endpoints found matching your data policy") with nothing else in that clause. The guardrail
must be linked to the refusal ("by" or "under" the guardrail, or its model allowlist; the
word inside a model ID does not count), or else be the step's last word, after at most one
qualifier and before an optional number. A negated or disabled step such as
`no_guardrail` or `guardrail_disabled` rules out even a direct refusal in the message.
Any other clause (such as insufficient funds or payment required, alone or
after "data policy:"), a refusal by the data policy, a refused model document or endpoint,
a word for another cause anywhere (provider, region, budget, credits, limits, content
checks, price, account, routing, "not found"), and a generic, malformed, compressed or over
16 KiB body do not count. The smoke reads only that body, within 16 KiB and the time budget
(including closing the connection), follows no redirect and retries nothing; it keeps only
whether the body matched and never prints or logs any of it. A matching 404 shows that a
refusal with that wording was observed, not that the model allowlist caused it: routing,
privacy and data-policy settings can also leave a model without an endpoint, so it proves
the allowlist no more than a 403 does.

A run that saw the expected answers exits 0 and prints (here with a 403 and a 404):

```text
ok   embeddings: 2 finite nonzero vectors of 3072 from openai/text-embedding-3-large via azure
ok   rerank: cohere/rerank-5-pro via cohere ranked the synthetic passages as expected
seen probe openai/text-embedding-3-small via azure: HTTP 403 observed, cause not checked
seen probe cohere/rerank-5-fast via cohere: HTTP 404 observed with guardrail model-refusal wording, cause not checked
smoke saw the expected four answers; exit 0 covers only those answers.
Not checked by this smoke; confirm each by hand before enabling:
check 1 of 3: the guardrail's model allowlist is exactly openai/text-embedding-3-large and cohere/rerank-5-pro
check 2 of 3: that guardrail is assigned directly to this dedicated key
check 3 of 3: nothing but that allowlist explains each probe's 403 or 404 (budget left, region, content checks, routing, privacy and data policy)
If any check fails or a 403 or 404 is unexplained, stop: leave KNOWLEDGE_ZDR_VERIFIED unset.
```

Exit 0 means only that these four answers looked as expected. A failure prints
`smoke FAILED: <reason>` and the same stop line, and exits 1; a probe's unexpected answer
reads `denial probe <model> answered HTTP <status>, expected 403 or a recognized guardrail
404`. Wrong arguments exit 2. The two positive calls are billed.

### 5. Three checks the smoke cannot make

Each check is mandatory and separate. A smoke that exits 0 does not replace any of them.

1. **Model allowlist.** In the guardrail, the model allowlist (`allowed_models`) holds
   exactly `openai/text-embedding-3-large` and `cohere/rerank-5-pro`, and its eligibility
   preview shows no other model.
2. **Assignment.** The guardrail's **API Keys** section lists the dedicated key, and that
   key is the one the smoke used.
3. **Denial reason.** Nothing but the model allowlist explains either refusal, 403 or 404.
   Check that, after the smoke, the key's credit limit and the guardrail budget both have
   money left; that `allowed_data_regions` is unset or includes `global`; that no content
   check (content filter, prompt-injection detection, regex patterns) applies to the key
   from the guardrail or the workspace; and, for a 404, that neither routing (the provider
   allowlist, provider settings) nor the privacy and data-policy settings of the account or
   the guardrail would leave that probe model without an endpoint on their own.

If any check fails, or a 403 or 404 has another possible cause or none you can name, stop.
Leave `KNOWLEDGE_ZDR_VERIFIED` unset, fix the setting and run the smoke again. Do not edit
the module, aim the probes elsewhere, loosen the guardrail to see a different result, or
enable the service.

### 6. Turning it on and off

Set `KNOWLEDGE_ZDR_VERIFIED=true` for the service only after steps 1 to 5 all pass. To stop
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
