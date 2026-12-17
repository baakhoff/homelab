# 0012 — The knowledge base is a gated, derived index, reached only through lab-mcp

- Status: accepted
- Date: 2026-12-17

## Context

The agents answer questions from four services: Outline's documents,
Paperless's scanned papers, Karakeep's saved links and Vikunja's tasks.
lab-mcp's tools search each one with that service's own search, one at a
time, by exact words; a question phrased differently from the text finds
nothing, and nothing ranks results across services.

Searching by meaning needs every passage embedded by a model, and good
ranking needs a reranker. Both are paid, hosted models: the cluster's nodes
have no GPU, and the text is private. The text is the household's own and
must not be kept by whoever runs the models. The lab's rule for services
(backed up, behind Pocket ID, feeding ClickHouse, given lab-mcp tools) assumes
a service people open in a browser; this one has no page at all.

## Decision

A separate service in its own namespace, `clusters/lab/knowledge/`, from
`images/knowledge`: an API (FastAPI) and a sync job, with their own Postgres
18 and Qdrant. lab-mcp calls the API at
`http://knowledge.knowledge.svc.cluster.local` with a bearer token; no other
pod can reach it, and there is no Ingress.

- **Derived, not a source of truth.** Postgres and Qdrant hold copies of what
  the sources hold. They are rebuilt from the sources, both together; the API
  checks every hit against the live source before returning it, so an edit,
  a deletion or a revoked share there wins over the index.
- **One provider, zero retention, approved by hand.** Embeddings
  (`openai/text-embedding-3-large`) and reranking (`cohere/rerank-5-pro`) go
  through OpenRouter only, on a key used for nothing else, under a guardrail
  that allows zero-data-retention endpoints only and no Safety Retention.
  `KNOWLEDGE_ZDR_VERIFIED: "true"` records the owner's attestation after the
  account and guardrail checks and the synthetic smoke. The smoke alone is not
  proof of retention policy, and a key being present is not approval.
- **Off until opened, one gate at a time.** Merged with every replica at 0,
  the sync suspended, no sources and no approval. Changes open it in a fixed
  order (`docs/runbooks/knowledge.md`): the stores, the backup Secret,
  target enrollment with a verified nonempty backup, the approval, one source,
  the API, the schedule, the lab-mcp tools, then further sources one by one.
  CI checks compatible settings and required encrypted keys; it cannot prove
  the order of operator actions, a backup, or an attestation.
- **Each source by its own read-only key**, named in `KNOWLEDGE_SOURCES`; the
  four above are the only names it accepts.
- **The service checklist, adapted.** Postgres is in the nightly backup; Qdrant
  is not, as it is rebuilt with Postgres. Pocket ID has nothing to guard:
  there is no web listener, and the only caller is lab-mcp with its token.
  ClickHouse gets the service's content-free events through the existing log
  pipeline. lab-mcp gets four tools, `knowledge_search`,
  `knowledge_retrieve`, `knowledge_status` and `knowledge_sources`.

## Consequences

- Search finds passages by meaning and ranks them across the four services.
  Every hit is checked live, so a search costs a call to each source a hit
  comes from, plus a query embedding and, for retrieve, a rerank.
- The household's text leaves the lab, to a provider bound by a guardrail the
  lab cannot inspect. The approval is a person's judgement, made again when
  the key or its guardrail changes; when in doubt, the emergency stop and a
  revoked key end it at once.
- It answers for one household as one principal: everything a source key can
  read, lab-mcp can find. There are no per-person permissions, and data meant
  for a narrower audience than lab-mcp's does not belong in it.
- NetworkPolicy stops at addresses and ports: it lets the API and the sync
  reach any host on 443 outside the lab, and a source's write endpoints as
  well as its read ones. The fixed provider in the image and read-only keys
  hold those lines instead.
- The namespace enforces Pod Security `baseline`, because the backup's
  restic pod runs as root there to read Postgres's files; every pod defined
  in it meets `restricted`, which the test checks.
- The nightly backup holds a copy of the indexed text, encrypted in the
  restic repository like every other volume. Restoring means rebuilding from the sources, which pays
  for every embedding again.
- A new kind of source is a code change, a release, a door and a key; data
  for another audience is another decision.
