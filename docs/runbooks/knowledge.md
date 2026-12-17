# Knowledge base: turning it on and off

The knowledge base (`clusters/lab/knowledge/README.md`, ADR 0012) merges
switched off. It is turned on in eight commits, each opening one gate, in
this order and no other; `tests/knowledge-manifests` fails a pull request
whose manifests are in any state these steps do not pass through. Every
commit goes through a pull request to `main` like any other; after Flux has
applied it (or `flux reconcile kustomization flux-system --with-source`),
run that step's checks before the next commit.

The commands are for bash. In zsh, a `read -rsp 'prompt: ' VAR` line is
`read -rs 'VAR?prompt: '`. No command
here prints a key: keys go from a prompt or a generator straight into sops.

## Before you start

- [ ] `images/knowledge`'s image workflow has finished green on `main` and
      the package page lists `ghcr.io/baakhoff/knowledge:0.1.0`, public.
- [ ] Everything is off:

```bash
kubectl -n knowledge get deploy,statefulset,cronjob,pvc,secret
```

The Deployment and both StatefulSets read `0/0`, the CronJob's `SUSPEND` is
`True`, and there is no claim and no Secret.

```bash
kubectl -n knowledge get networkpolicy,resourcequota,role,rolebinding
```

Six policies (`default-deny`, `knowledge`, `knowledge-egress`, `postgres`,
`qdrant`, `restic-backup-egress`), the quota `knowledge`, and the Role and
RoleBinding `backup-driver`.

- [ ] Every proof below uses made-up text. Nothing private goes to the
      provider until step 4, after the provider is approved.

## Step 1: Start the stores

The Secret, with the three values the cluster makes up itself; the provider's
key comes at step 3 and each source's key with its source:

```bash
kubectl create secret generic knowledge-runtime \
  --namespace knowledge \
  --from-literal=PGPASSWORD="$(openssl rand -hex 24)" \
  --from-literal=QDRANT_API_KEY="$(openssl rand -hex 32)" \
  --from-literal=KNOWLEDGE_TOKEN="$(openssl rand -hex 32)" \
  --dry-run=client -o yaml > clusters/lab/knowledge/secret.sops.yaml

sops --encrypt --in-place clusters/lab/knowledge/secret.sops.yaml
```

Create it once: Postgres reads `PGPASSWORD` when its claim is first made and
keeps it. In the same commit, `replicas: 1` in both `postgres.yaml` and
`qdrant.yaml`. After Flux applies it:

```bash
kubectl -n knowledge rollout status statefulset/postgres --timeout=5m
kubectl -n knowledge rollout status statefulset/qdrant --timeout=5m
kubectl -n knowledge get pods,pvc
```

`postgres-0` and `qdrant-0` are `1/1 Running`; `data-postgres-0` (5Gi) and
`storage-qdrant-0` (10Gi) are `Bound`, class `ceph-block`. Then Qdrant's
locks, in one terminal:

```bash
kubectl -n knowledge port-forward statefulset/qdrant 6333:6333
```

and in another:

```bash
curl -sS http://127.0.0.1:6333/readyz; echo
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:6333/collections
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:6333/dashboard
```

The first prints `all shards are ready`. The other two must not print `200`:
no key, no collections, and no dashboard at all.

## Step 2: Add the database to the nightly backup

The gate before anything is indexed: the database is in the nightly backup
and one backup of it has succeeded. Three things, in one commit, as
`clusters/lab/backup/README.md` describes for any volume:

1. The backup's Secret for this namespace, copied without the values touching
   the screen:

```bash
sops -d clusters/lab/backup/restic-repo-vaultwarden.sops.yaml \
  | sed -E 's/^( +)namespace: vaultwarden$/\1namespace: knowledge/' \
  > clusters/lab/backup/restic-repo-knowledge.sops.yaml
grep -E '^ +namespace:' clusters/lab/backup/restic-repo-knowledge.sops.yaml
sops --encrypt --in-place clusters/lab/backup/restic-repo-knowledge.sops.yaml
```

   The `grep` must print `namespace: knowledge` before you encrypt. The
   driver's Role here (`backup-rbac.yaml`) can read this `restic-repo` and no
   other Secret.

2. `knowledge/data-postgres-0` as the last line of `BACKUP_TARGETS` in
   `clusters/lab/backup/cronjob-backup.yaml`.
3. A row for it in the backup README's table of what is backed up.

The next nightly run (02:00) does it. The morning after:

```bash
kubectl -n backup get jobs --sort-by=.metadata.creationTimestamp
kubectl -n backup logs job/<the newest backup job> | grep -A6 -- '--- knowledge/'
```

The newest job is `Complete`, and the lines after
`--- knowledge/data-postgres-0` run `snapshotting`, `cloning`, `backing up`
and `ok`; the log ends `all targets backed up`. Until it does, stop here: a
failure prints the cause after `ERROR:` and the backup README covers each.

## Step 3: Approve the provider

`KNOWLEDGE_ZDR_VERIFIED` is your statement that the provider key cannot send
anything to an endpoint that keeps it. The code cannot check that, and a key
being present is not that statement.

At OpenRouter, outside the lab:

1. A new API key used for nothing else, with a spending cap.
2. A guardrail on that key: zero-data-retention endpoints only, and
   Safety Retention allowed neither for Google nor for other providers.
3. In the account's privacy settings, logging of inputs and outputs off.

Then prove it on made-up text, from the workstation:

```bash
read -rsp 'OpenRouter key: ' OR_KEY; echo

curl -sS https://openrouter.ai/api/v1/embeddings \
  -H "Authorization: Bearer $OR_KEY" -H 'Content-Type: application/json' \
  -d '{"model": "openai/text-embedding-3-large", "input": "A blue teapot stands on a shelf.", "provider": {"zdr": true}}' \
  | python3 -c 'import json, sys; print(len(json.load(sys.stdin)["data"][0]["embedding"]))'

curl -sS https://openrouter.ai/api/v1/rerank \
  -H "Authorization: Bearer $OR_KEY" -H 'Content-Type: application/json' \
  -d '{"model": "cohere/rerank-5-pro", "query": "teapot", "documents": ["A red bicycle leans on a fence.", "A blue teapot stands on a shelf."], "top_n": 1, "provider": {"zdr": true}}' \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["results"][0]["index"])'
```

The first prints `3072`, the second `1`. Then the refusal: pick a model whose
page at OpenRouter lists no zero-retention endpoint, and ask it for one token
without asking for ZDR:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' https://openrouter.ai/api/v1/chat/completions \
  -H "Authorization: Bearer $OR_KEY" -H 'Content-Type: application/json' \
  -d '{"model": "<a model with no ZDR endpoint>", "messages": [{"role": "user", "content": "Say ok."}], "max_tokens": 1}'
```

It must print an error status, not `200`. A `200` means the guardrail is not
on this key: fix it and prove both again. Then the key into the Secret, and
the prompt's copy gone:

```bash
sops set clusters/lab/knowledge/secret.sops.yaml '["data"]["OPENROUTER_API_KEY"]' \
  "\"$(printf %s "$OR_KEY" | base64 | tr -d '\n')\""
unset OR_KEY
```

In the same commit, `KNOWLEDGE_ZDR_VERIFIED` to `"true"` in both
`deployment.yaml` and `cronjob.yaml`. Nothing starts: `kubectl -n knowledge
get pods` still lists the two stores only. Run these proofs again whenever the
key or its guardrail changes; when one fails, Rollback, Emergency stop.

## Step 4: Index the first source

One source at a time; Outline here. Its key is a principal of its own that
can read and cannot write: in Outline, an API key made by a user used for
nothing else, with the Viewer role and access to the collections that may be
searched. A source whose service cannot give such a key stays off (More
sources).

```bash
read -rsp 'Outline key: ' SRC_KEY; echo
sops set clusters/lab/knowledge/secret.sops.yaml '["data"]["OUTLINE_API_KEY"]' \
  "\"$(printf %s "$SRC_KEY" | base64 | tr -d '\n')\""
unset SRC_KEY
```

In the same commit, `KNOWLEDGE_SOURCES` to `outline` in both `deployment.yaml`
and `cronjob.yaml`. After Flux applies it, one sync by hand (the schedule
stays suspended):

```bash
kubectl -n knowledge create job --from=cronjob/knowledge-sync knowledge-sync-first
kubectl -n knowledge get job knowledge-sync-first -w
```

It reaches `Complete` (`1/1`) within two hours, or fails at the deadline.
Either way:

```bash
kubectl -n knowledge logs job/knowledge-sync-first --tail=50
```

One JSON event per line, counts and timings, and nothing from a document: no
title, no text, no id. Anything else in the log is a fault in the image;
stop and roll back.

## Step 5: Start the API

`replicas: 1` in `deployment.yaml`. After Flux applies it:

```bash
kubectl -n knowledge rollout status deploy/knowledge --timeout=5m
kubectl -n knowledge port-forward deploy/knowledge 8080:8080
```

and in another terminal:

```bash
curl -fsS http://127.0.0.1:8080/healthz; echo
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8080/v1/status
TOKEN="$(sops -d --extract '["data"]["KNOWLEDGE_TOKEN"]' clusters/lab/knowledge/secret.sops.yaml | base64 -d)"
curl -fsS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/v1/status; echo
unset TOKEN
```

The second prints an error status: no token, no answer. The last lists
`outline` alone, with `documents` and `passages` above zero and a
`synced_at` from step 4.

## Step 6: Schedule the sync

`suspend: false` in `cronjob.yaml`. After Flux applies it:

```bash
kubectl -n knowledge get cronjob knowledge-sync
```

`SUSPEND` reads `False`. After the next slot (06:40, 10:40, 14:40, 18:40 or
22:40), `LAST SCHEDULE` shows it and `kubectl -n knowledge get jobs` lists a
`Complete` run. `KnowledgeSyncStale` stays silent while runs succeed.

## Step 7: Turn on the lab-mcp tools

Last, and only with lab-mcp 0.4.0 merged: it brings the tools and lab-mcp's
egress rule to this namespace. lab-mcp's own copy of the token, never shown:

```bash
T="$(sops -d --extract '["data"]["KNOWLEDGE_TOKEN"]' clusters/lab/knowledge/secret.sops.yaml)"
sops set clusters/lab/lab-mcp/secret.sops.yaml '["data"]["KNOWLEDGE_TOKEN"]' "\"$T\""
unset T
```

Both files keep base64 under `data`, so the value moves as it is. In the same
commit, in `clusters/lab/lab-mcp/deployment.yaml`, the address and a bump of
`lab-mcp/secret`:

```yaml
- name: KNOWLEDGE_URL
  value: http://knowledge.knowledge.svc.cluster.local
```

After Flux applies it and lab-mcp has restarted, restart the Hermes gateway
on the machine the agent runs on, so the agent loads the new tools. `knowledge_status` lists
`outline`; `knowledge_search` answers a question whose answer is in Outline,
with relative links.

## Step 8: Add the next source

Step 4 again for each source: its read-only key into the Secret under its
name (`PAPERLESS_API_TOKEN`, `KARAKEEP_API_KEY`, `VIKUNJA_API_TOKEN`), its
name appended to `KNOWLEDGE_SOURCES` in both files (`outline,paperless`), one
commit. Before the sync by hand, check that no scheduled run is going:

```bash
kubectl -n knowledge get jobs
```

No job may be `Running`; then `create job --from` as in step 4 under a new
name, and `/v1/status` (step 5) lists the new source with its counts. The
next source waits until this one is done.

## Rollback

**Emergency stop**, one commit, when anything is in doubt: `KNOWLEDGE_URL`
emptied in lab-mcp's `deployment.yaml`, `suspend: true` in `cronjob.yaml`,
`replicas: 0` in `deployment.yaml`. Nothing then runs but the two idle stores.
Restart the Hermes gateway so the agent drops the tools. If the provider is in doubt, also revoke the key
at OpenRouter, which takes effect at once and needs no commit; a new key
means step 3 again.

**Step by step**, each undone in reverse: the tools (7), the schedule (6),
the API (5), the sources (`KNOWLEDGE_SOURCES: ""`), then the stores
(`replicas: 0` for both, together). The approval and the backup target stay:
the claims are kept, and the nightly backup still reads Postgres's.

**For good**, one commit back to the merged state: everything above, plus
`KNOWLEDGE_ZDR_VERIFIED: "false"`, `knowledge/data-postgres-0` out of
`BACKUP_TARGETS` (and its README row), and
`clusters/lab/backup/restic-repo-knowledge.sops.yaml` and
`clusters/lab/knowledge/secret.sops.yaml` deleted. After Flux applies it:

```bash
kubectl -n knowledge delete pvc data-postgres-0 storage-qdrant-0
```

Revoke the provider and source keys in their services. The restic snapshots
of the claim stay until removed by hand (`clusters/lab/backup/README.md`, a
volume dropped from `BACKUP_TARGETS`).

## Restore

The two stores are restored together, by rebuilding both from the sources;
never one alone, and never Postgres from restic under a Qdrant it did not
produce. The same holds after a disaster: the sources come back first
(`docs/runbooks/disaster-recovery.md`), then this. Outside 01:00 to 03:00, so
the nightly backup never finds the claim missing:

1. The emergency stop above.
2. `replicas: 0` for both stores, one commit. After Flux applies it:

```bash
kubectl -n knowledge get pods
kubectl -n knowledge delete pvc data-postgres-0 storage-qdrant-0
```

   The first must list no pod before the second.
3. `replicas: 1` for both stores, one commit; step 1's checks. Postgres
   initialises an empty claim with the password already in the Secret.
4. A sync by hand as in step 4 (every source in `KNOWLEDGE_SOURCES` in one
   run). It embeds everything again, at the provider's price.
5. The emergency stop undone: API, then schedule, then `KNOWLEDGE_URL`, with
   steps 5 to 7's checks.

## Monitoring

- **Alerts:** `KnowledgeSyncStale` (`clusters/lab/knowledge/alerts.yaml`):
  the schedule is on and no run has succeeded in a day. Already there:
  `KubeJobFailed` for a failed run, `KubeQuotaAlmostFull` /
  `KubeQuotaFullyUsed` / `KubeQuotaExceeded` for the quota,
  `KubeContainerWaiting` for a pod that cannot start.
- **State:** `kubectl -n knowledge get pods,cronjob,jobs,pvc`.
- **Logs:** `kubectl -n knowledge logs job/<run>` or
  `kubectl -n knowledge logs deploy/knowledge`; in Grafana, Loki's
  `{namespace="knowledge"}`; in ClickHouse, the raw logs. Events carry no
  content, so a failure says which step and how often, not which document.
- **Spend:** the key's page at OpenRouter. The cap stops calls when reached;
  the sync then fails, which fires `KubeJobFailed`.

## More sources

The four sources are the only names `KNOWLEDGE_SOURCES` accepts. Another is,
in order: an adapter in `images/knowledge` and a release; a read-only
principal in the service; a door in its namespace (only where its policy
already lists callers) and a rule in `knowledge-egress`; the names in
`tests/knowledge-manifests`; then step 8. A source whose service gives no
read-only key waits. Data with a different audience than lab-mcp's, or held
only in the warehouse, is a separate decision with its own ADR.
