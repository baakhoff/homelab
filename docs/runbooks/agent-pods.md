# Agent pods

Claude Code instances run in the cluster as **Remote Control servers**: one
Deployment per project — or per general slot — in the `agents` namespace, each
running `claude remote-control` on its own volume. The sessions
appear at [claude.ai/code](https://claude.ai/code) and in the Claude app, which
is where you talk to them. Nothing listens on a port: the server makes outbound
HTTPS calls to Anthropic and polls for work.

**Why server mode.** A pod has no terminal. `claude remote-control` is the mode
built for that: it serves sessions to the app and does nothing else. One server
serves many concurrent sessions. In a pod with a repository each gets its own
git worktree of it; a general slot has none, so its sessions share one
directory ([Known limits](#known-limits)).

**Why one pod per project.** Each one gets its own limits, its own replica
count (0 = parked), and the scheduler places it on whichever node has room. So
they are bounded together by the cluster, not by one node, and a node reboot
takes down a share of them rather than all. A spread preference
(`topologySpreadConstraints`, explained in the annotated template, see
[Add a project or a slot](#add-a-project-or-a-slot)) keeps them from
gathering on one node: their requests are small beside what they use, and on
2026-10-30 seven of the eight sat on node04 at 88% of its memory. It applies
when a pod is placed, so `kubectl -n agents get pods -o wide` after a node
comes back may show them uneven until they restart.

**Named pods and general slots.** A pod with a `REPO_URL` clones that repo on
first start and serves sessions from it. A pod without one is a **general
slot**: empty `~/work`, and you clone whatever you want from inside a session.
Slots exist because `REPO_URL` and `PROJECT` are plain environment variables in
a public repository — a named pod publishes the project's name and the existence
of its repo, permanently. An anonymous slot publishes neither. What it costs is
worktree isolation; [the image README](../../images/claude-agent/README.md) has
the full trade.

Manifests: `clusters/lab/agents/`. Image:
`images/claude-agent/`.

**Two pods run now: the general slots `slot-2` and `slot-3`.** The other six
agent homes - `homelab`, `brand`, `epicurus`, `scratch`, `slot-1` and the
parked `slot-4` - were retired, and their work moved off the cluster. What
that removed and how to check it is in [Retire a pod](#retire-a-pod).

**A pod's home directory is an RBD image, not a directory on a node.** The
volumes take `ceph-block`, replicated across all three nodes and mapped by
whichever one runs the pod, so the home directory follows the pod and losing a
node costs a restart rather than a rebuild. node01's pods took `local-path` — a
directory on the machine itself, which pinned a pod to wherever its home already
was and made a node rebuild cost the login, the checkout and every worktree.

That also changes what a *hard* node failure looks like. A ReadWriteOnce image
is mapped by one node at a time, and Kubernetes will not map it elsewhere while
it believes the old node might still be writing. On a clean drain the handover
is immediate; on a node that simply vanishes, the pod stays `Terminating` for
roughly six minutes while the node is marked unreachable and the volume is
force-detached. Waiting is the correct behaviour — the alternative is two
writers on one filesystem.

## Add a project or a slot

1. Copy `agents/slot-2.yaml` (`slot-3.yaml` for a pod with a sidecar) and
   change the name — it appears in four places (PVC, Deployment, and two label
   blocks) plus `PROJECT` and `claimName` — and the resources. Every field is
   explained in the annotated template, `homelab.yaml`, retired with its pod:
   `git show 0958c79:clusters/lab/agents/homelab.yaml`. For a named project add
   `REPO_URL` as that file does; a general slot has none. A private repo
   cloned at startup needs a `GH_TOKEN` env from
   a SOPS-encrypted Secret, a fine-grained token scoped to that repo; a slot
   does not, because `gh auth login` inside the pod covers every repo the
   account can see. If that clone fails the pod still comes up and says why in
   its log — it has to, because the fix is `kubectl exec` into a running
   container. Authenticate, restart the pod, and the clone is retried.
2. Raise the namespace quota in the same change. `agents/resourcequota.yaml`
   has room for exactly `slot-2`, `slot-3` and the nightly backup's restic pod,
   and a pod over it is rejected **at admission** — a Deployment that never
   scales up plus a quota event, which reads like a scheduling problem and is
   not one.
3. Open a PR, merge. Flux creates the volume and the pod. The pod clones the
   repo if it has one, then waits, and says so in its log, because the rest is
   interactive.

## Bootstrap, once per pod

The login, the workspace-trust dialog and Remote Control's own one-time
confirmation all need a person. All of it lands on the volume, so it survives
restarts and parking.

```bash
kubectl -n agents exec -it deploy/slot-2 -- bash
```

Inside the pod, in order:

```
claude auth login
```

It prints a URL. Open it on your workstation, sign in, and paste the code the
browser shows back into the pod. Remote Control needs this full login; the
long-lived token from `claude setup-token` can only make model requests and
cannot open Remote Control sessions.

```
cd ~/work/slot-2 && claude
```

Accept the workspace trust dialog, then `/exit`.

```
claude remote-control
```

Answer `y` to "Enable Remote Control?". When it shows a session URL the account
is eligible and the connection works. Press Ctrl-C.

If this pod will touch GitHub — and a general slot will, that is the point —
authenticate `gh` in the same sitting:

```
gh auth login
```

Choose HTTPS and answer yes to authenticating Git with your GitHub credentials,
which installs the credential helper. Both land under `~/.config/gh` and
`~/.gitconfig`, which are on the volume, so this survives restarts and parking
exactly like the Claude login. One pod, one account — which is how a slot for a
second GitHub identity stays cleanly separate from the others.

GitLab works the same way over HTTPS with a project or personal access token;
egress is open to the internet, so `gitlab.com` is reachable. `glab` is in the
image too, and has two authentication traps of its own — see [GitLab from a
pod](#gitlab-from-a-pod) below.

```
touch ~/.claude/.remote-control-enabled && exit
```

Within a minute the entrypoint starts the server. Its log shows the session
URL:

```bash
kubectl -n agents logs deploy/slot-2 -f
```

What a healthy server prints: a `Connected · slot-2` line, the capacity
(`1/32` with one session) and a claude.ai/code link. A pod with a repository
also notes that new sessions get an isolated worktree; a general slot such as
slot-2 runs without `--spawn worktree` (`images/claude-agent/entrypoint.sh`),
so it has no such line and its sessions share `~/work`.

Open claude.ai/code or the app: the session is listed under the project name
with a green dot. For permission prompts on your phone, run `/config` in a
session and enable "Push when actions required".

## GitLab from a pod

`glab` is in the image alongside `gh`. Authenticating it has two traps, both of
which present as a credential problem and are not one.

```
glab auth login --hostname gitlab.example.org --stdin < token-file
glab config set host gitlab.example.org --global
glab api user
```

**`glab auth login` can report success while `glab api` returns 401.** The login
validates against the hostname you named; `glab api` with no host goes to the
*default* host, which is `gitlab.com` until you set it. `glab api user` is the
check that means something — `glab auth status` reports "not authenticated" for
some configurations that work fine.

**`glab config set` writes repo-local config by default** and fails with "not a
Git repository" anywhere else. `--global` is required, and not only in `/tmp`: a
general slot's working directory is the parent of its checkouts, not a repo.
`--host` sets a per-host value and writes it globally too.

There is no OS keyring in the container, so glab stores the token as plaintext
in `~/.config/glab-cli/config.yml` and says so. That file is on the volume,
which nothing backs up — and a token there carries whatever the account can do,
bypassing any 2FA on it, so scope it to the project and give it an expiry.

For a host reachable only through the proxy below, put the proxy in glab's
config rather than the environment — agent sessions run through non-interactive
shells that never read `~/.bashrc`:

```
glab config set proxy socks5h://127.0.0.1:1080 --host gitlab.example.org
```

## A remote that is only reachable through a proxy

Some remotes are not on the public internet — a corporate GitLab behind a VPN,
say. A pod cannot reach those directly and should not be able to: it has no LAN
and no tailnet by policy, and that boundary is the reason an agent is safe to run
here at all. Relaxing the NetworkPolicy is the wrong fix.

A **userspace** proxy is the right one. A tunnel that needs a tun device also
needs `NET_ADMIN`, which these pods do not have and should not get; a client that
listens on `127.0.0.1` as a SOCKS proxy needs no capability whatsoever. Its own
outbound connection goes to a server on a public address, which the policy
already allows.

Run the client as a **native sidecar** — an `initContainer` with
`restartPolicy: Always` — so it starts before the agent container and is torn
down after it. `clusters/lab/agents/slot-3.yaml` is the worked example. The
agent in that slot cannot reach its remote without the proxy, and a sidecar
makes "the proxy is up first" a property of the platform rather than of
remembering to start it.

Two things the sidecar costs. Its requests are **added** to the pod's total
rather than max()'d like an ordinary initContainer's, so `resourcequota.yaml`
has to account for it or the pod is rejected at admission. And its config holds
the server address and credentials, so it is entered by a person onto the volume
and never committed — this repository is public.

A static binary under `~/.local/bin` started by hand also works, and survives
restarts because `$HOME` is the volume, but nothing restarts *it*: after any pod
restart the remote stops resolving until someone notices. Fine for trying
something out, not for a slot you rely on.

Either way, point ssh at it:

```
# ~/.ssh/config
Host gitlab.example.internal
    ProxyCommand nc -x 127.0.0.1:1080 %h %p
```

`nc` is in the agent image for exactly this. For an HTTPS remote the equivalent is
`git config --global http.proxy socks5h://127.0.0.1:1080`.

**Use `socks5h`, not `socks5`.** The `h` sends the *hostname* to the proxy
instead of resolving it locally. Without it, git resolves an internal-only name
inside the pod, gets `NXDOMAIN` or a private address the policy blocks, and fails
before the tunnel is used at all. The `nc -x` form above has the same property:
`%h` is passed through, and the far side resolves it.

The proxy's own config carries credentials, so it belongs on the volume, entered
by a person — not in this repository, which is public.

## Park and wake

```bash
kubectl -n agents scale deploy/slot-2 --replicas=0
```

and back to `1`, or use the scale control in Headlamp. An idle server costs
about 300 MB, so parking is for when memory is actually short.

**This parks a pod until Flux next reconciles, not permanently.** The manifest
says `replicas: 1`, so a manual scale is drift and gets corrected within minutes
— which is the right behaviour in general and a surprise here. For a pod that
should stay down, change `replicas` in its file and merge. Suspending the
Kustomization also works and is worse: it stops applying the whole cluster, and
it does so silently.

## Retire a pod

Deleting a pod's manifest is final. Flux prunes the Deployment and the claim,
and `ceph-block` deletes the volume behind a deleted claim
(`reclaimPolicy: Delete`): the login, the checkouts, every session's
transcript and unpushed work go with it. Reverting the change brings back the
manifest and a new, empty claim, not the data. The backup's snapshots are
then the only copy.

Before the merge:

1. Push or copy out anything that matters from the pod.
2. Merge in a quiet window: well before the nightly backup starts (02:00,
   Europe/Copenhagen) and never while it runs -
   `kubectl -n backup get cronjob backup` should show `ACTIVE` `0`. A run
   already going keeps the old list and fails on the claim it no longer
   finds.
3. Check that no run left anything behind:
   `kubectl -n agents get jobs,pvc,volumesnapshots` should list no `bk-…`
   name. The backup clears its leftovers only for names still in its list,
   so one left for a retired volume would stay for good.
4. Record the snapshot a restore would use. The
   [Verification](../../clusters/lab/backup/README.md#verification) command
   with `"args":["snapshots","--latest","1","--path","/data/agents/<name>"]`
   prints its ID and time, which should be from the last night; with
   `"args":["stats","<id>"]` it must print a file count and a size above
   zero, which proves the snapshot's tree reads. A completed backup Job
   proves neither. Keep the ID and time with the change.
5. In the same change, take the name out of `BACKUP_TARGETS` in
   `clusters/lab/backup/cronjob-backup.yaml` and lower
   `agents/resourcequota.yaml`; a name left in the list fails that night's
   backup.

After it, from the workstation:

```bash
kubectl -n agents get deploy,pvc
kubectl get pv | grep 'agents/'
kubectl -n agents describe resourcequota agents
```

expects only the pods that are left, no volume of the retired one, and the
quota's `Used` within its `Hard`. A retired volume still listed, `Released`
or `Terminating`, is something to ask about; do not delete it by hand.

The snapshots last only as long as the repository's rules keep them. Under
the current forget policy (`cronjob-prune.yaml`, suspended for now) a
dropped volume keeps its newest snapshots, because nothing newer joins their
group. That is policy, not protection: a changed policy, a `forget` aimed at
the path, or a lost repository takes them.

### Getting files back

This has never been done on an agent volume.
[Restoring](../../clusters/lab/backup/README.md#restoring) was rehearsed on
Grafana's volume, as root. `agents` admits only `restricted` pods, so both
pods below run as uid and gid 1000, the owner of everything on an agent
volume. The quota leaves room for one such pod, the backup's: run them one at
a time, outside the nightly backup, each within 100m and 256Mi requested and
a 1Gi limit, or admission refuses it. They reach the repository through the
namespace's `egress-dns-and-internet`, as the nightly restic pods there do;
no policy changes. Restore only into a claim made for it, never into one a
pod has mounted.

1. A claim `restore-<name>` in `agents`: `ceph-block`, `ReadWriteOnce`, at
   least the retired claim's size
   (`git show 0958c79:clusters/lab/agents/<name>.yaml`). Its bytes come out
   of the same Ceph pool the retirement freed.
2. This Job, with the ID recorded above, never `latest`.
   `<id>:/data/agents/<name>` puts the volume's contents at the claim's root
   rather than under `data/agents/<name>/`, and `fsGroup` makes the fresh
   volume writable for uid 1000:

   ```yaml
   apiVersion: batch/v1
   kind: Job
   metadata:
     name: restore-<name>
     namespace: agents
   spec:
     backoffLimit: 0
     template:
       spec:
         restartPolicy: Never
         securityContext:
           runAsNonRoot: true
           runAsUser: 1000
           runAsGroup: 1000
           fsGroup: 1000
           seccompProfile:
             type: RuntimeDefault
         containers:
           - name: restic
             image: restic/restic:0.19.1
             args: ["restore", "<id>:/data/agents/<name>", "--target", "/restore"]
             envFrom:
               - secretRef:
                   name: restic-repo
             env:
               - name: RESTIC_CACHE_DIR
                 value: /tmp/restic-cache
             securityContext:
               allowPrivilegeEscalation: false
               capabilities:
                 drop: [ALL]
             resources:
               requests: {cpu: 100m, memory: 256Mi}
               limits: {memory: 1Gi}
             volumeMounts:
               - name: target
                 mountPath: /restore
         volumes:
           - name: target
             persistentVolumeClaim:
               claimName: restore-<name>
   ```

3. Once the Job has completed, a bare Pod with the same `securityContext`,
   resources and claim, the mount `readOnly: true`, and
   `command: ["sleep", "3600"]`. In it, `ls -A /restore` shows the dotfiles
   too (`.claude`, which holds the session transcripts) beside `work`;
   `find /restore -mindepth 1 -path /restore/lost+found -prune -o ! -user 1000 -print`
   prints nothing; and `find /restore -type f | wc -l` and `du -sb /restore`
   come close to the `stats` figures. Copy out what you need with
   `kubectl cp`.
4. Delete the pod, the Job and, when you are done, the claim: it holds the
   retired pod's Claude login, no backup covers it, and Flux never removes
   it.

Bringing a retired pod back is a change of its own, not a revert: the
manifest, its room in `resourcequota.yaml`, and its name back in
`BACKUP_TARGETS`. Flux creates an empty claim, and the backup refuses an
empty volume whose path already has snapshots (backup README,
Verification), so restore into that claim, with the Deployment at
`replicas: 0`, before its first night.

## Restart a pod

The image tag is the Claude Code version and is mutable, so a change to the
image that is not a CLI release rebuilds the same tag. `imagePullPolicy: Always`
means a container pulls the tag each time it starts; one that is already
running keeps the image it started with, so the pod has to be replaced.

Replace it by deleting the pod, not with `rollout restart`:

```bash
kubectl -n agents delete pod -l app.kubernetes.io/name=slot-2
```

**`kubectl rollout restart` costs two restarts here, not one.** It works by
stamping `kubectl.kubernetes.io/restartedAt` into the pod template, and the
template is what Flux owns. The manifest in git carries no such annotation, so
the next reconcile strips it — a second change to the template, a second
ReplicaSet, a second full rollout, ten minutes after the first and with no
obvious cause. It is the same drift as a manual `kubectl scale` above, except
the correction is not a scale but a restart of everything you restarted.
Deleting a pod avoids this because the pod is not an object Flux manages: the
Deployment is untouched, so there is nothing to revert.

Either way the replacement can take a minute to start. The volumes are
ReadWriteOnce and the strategy is `Recreate`, so the old pod is gone before the
new one is scheduled, and the scheduler is free to place it on a different node
— where the attach blocks on `FailedAttachVolume`, *"already exclusively
attached to one node, waiting on detach"*, until the old node's
`VolumeAttachment` clears. That is correct behaviour and it resolves itself in
tens of seconds. Restarting both pods at once means two of those at once,
and the namespace is briefly unavailable.

What survives a restart is what is on the volume, which is all of `/home/node`:
the login, `~/.claude`, keys, tool configuration, repositories, uncommitted
work. What does not survive is anything running at that moment — an in-flight
session is killed, along with any background process started by hand inside the
container.

The server takes new chats when it is up again: the entrypoint starts a plain
`claude remote-control`, a multi-session server (`Capacity: n/32` in the log).

The chat that was open may come back by itself, and it may not. Eleven starts
by the plain entrypoint were logged on 2026-11-29 and 2026-11-30: eight logged
`Attached` 1.2 to 2.2 seconds after `Capacity: 0/32`, one log begins at
`Capacity: 1/32`, and the two starts on slot-2 attached nothing at the start.
On slot-3 the attached session was the same one before and after its pod was
replaced. That is all that was seen: which chats come back, and for how long
after the server stopped, was not tested.

A chat that does not come back (the app says the computer is no longer
connected) keeps its transcript on the volume. Reopening it from the app was
not verified: `/resume`, which this page used to give, is a terminal-only
command in the Claude Code documentation. The command or tool call that was
running when the pod went is not resumed; ask the session to check where it
stopped.

The entrypoint does not use `claude remote-control --continue`. The one before
it tried that first, to bring the open chat back. A server started that way
serves that one session and nothing else: its log reads
`Single session · exits when complete` and has no `Capacity` line. slot-3 came
back from a pod replacement like that on 2026-12-10: the app showed its folder
as `Full`, a new chat could not be started there, and deleting the pod the
next day brought it back the same way.

## A slot does not answer in the app

The server log says which state the pod is in, and the states need different
fixes, so read it before restarting anything:

```bash
kubectl -n agents logs deploy/slot-2 --tail=20
kubectl -n agents describe pod -l app.kubernetes.io/name=slot-2 | grep -iA3 'last state\|restart count'
```

- **`not logged in: run this ...` every minute.** The pod's Claude login has
  ended. See [When the login expires](#when-the-login-expires).
- **`not bootstrapped yet: waiting for ...` every minute.** A new slot that
  nobody has logged in to. Do the [bootstrap](#bootstrap-once-per-pod) against
  this slot's Deployment.
- **No pod, or `Pending`.** The quota has no headroom, and a pod from another
  Deployment stuck in `Terminating` counts against it. `describe rs` for the
  slot shows an `exceeded quota` event. Delete the stuck pod.
- **`Single session · exits when complete`, and no `Capacity` line.** The
  server serves one chat and the app refuses a new one in that slot;
  `Connected` alone does not show that a slot takes new chats. This came from
  an entrypoint that tried `claude remote-control --continue` first, and
  deleting the pod reproduces it for as long as the pod's image has that
  entrypoint. First check that the tag holds the fixed entrypoint: the image
  workflow must have succeeded on `main` at or after the commit that removed
  `--continue`. If the pod still runs an older image, let the one chat finish
  what it is running, then delete only that pod, as in
  [Restart a pod](#restart-a-pod). If it already runs the current image, the
  cause is something else: look before restarting.
- **`Connected · <name>` and `Last State: Terminated, Reason: OOMKilled`.** The
  server is fine now, but the container was killed for memory and the restart
  count says how often. The kernel kills the whole container, so one build
  that outgrows the limit takes down the server and every open session, and a
  session comes back only when the server resumes it, with its in-flight work
  lost. Raise the limit in the slot's file and account for it in
  `resourcequota.yaml`; `slot-2.yaml` is the worked example.
- **`Connected · <name>`, no kills.** The session is alive and busy or waiting.
  `kubectl exec` in and run `ps -eo pid,etime,args --sort=-rss` — a `sleep`
  under a `bash -c` is the session pacing itself, a command running for a long
  time is a build or a test, and nothing at all is a session waiting on a
  permission prompt that only the app can answer. Open the session and scroll
  to the bottom.

Otherwise replace the pod only when none of those fits, as in [Restart a
pod](#restart-a-pod). It kills every open session in the slot.

## Smoke test, once after the first deploy

Verify the network boundary instead of trusting it. From the pod, the internet:

```bash
kubectl -n agents exec deploy/slot-2 -- curl -sS -m 5 -o /dev/null -w '%{http_code}\n' https://api.github.com/
```

expects `200`. And the Kubernetes API:

```bash
kubectl -n agents exec deploy/slot-2 -- curl -sS -m 5 https://kubernetes.default.svc/; echo "exit $?"
```

expects the connection to fail before any TLS handshake: either refused at
once, exit code 7, or a timeout, exit code 28. Which one depends on the policy
controller: k3s's rejects denied packets, so it is exit 7 here. A certificate
error, exit code 60, means the API server answered, so the policy is not
being enforced.

Run it against either pod: no agent pod is meant to reach the API. The one
that was, `brand`, is retired, with its ServiceAccount and rights.

## When the login expires

A claude.ai login ends 30 days after `claude auth login`, however much the
pod is used; nothing renews it but signing in again
([anthropics/claude-code#108586](https://github.com/anthropics/claude-code/issues/108586)).

Three days ahead, `AgentLoginExpiring` names the pod in Telegram. Each pod
reports its date to Prometheus (`images/claude-agent/login-metrics`), and
this lists them all:

```bash
for p in slot-2 slot-3; do printf '%-10s ' $p; kubectl -n agents exec deploy/$p -c claude -- jq -r '.claudeAiOauth.refreshTokenExpiresAt / 1000 | todate' /home/node/.claude/.credentials.json; done
```

Renew with the login alone; the marker file stays and nothing else from the
bootstrap is repeated. Doing every pod that is close in one sitting keeps
them running out together the next month:

```bash
kubectl -n agents exec -it deploy/slot-2 -c claude -- claude auth login
```

Once a login has ended, the pod stays up and waits: its log says
`not logged in: run this ...` every minute, `AgentLoggedOut` fires after half
an hour, and the server starts within a minute of the login. A session that
was open when the login ended does not reconnect; start a new one.

## An ssh key on the volume

A project whose remote is ssh needs a private key, and the natural place is
`~/.ssh/` on the volume so it survives restarts. Two things about that.

`fsGroup` rewrites its mode. The kubelet does not only set group ownership on a
volume — it walks it and **adds group read/write** — so a key written `0600`
comes back `0660`, and ssh refuses a group-readable private key outright rather
than offering it. The remote then answers `Permission denied (publickey)`, which
points at the wrong end entirely. `fsGroupChangePolicy: OnRootMismatch` in the
pod's `securityContext` stops the rewrite; the manifests here set it.

And prefer a **deploy key** scoped to the one project over a personal key that
opens everything you have access to. The pod runs a model's commands, and while
the NetworkPolicy keeps it off the LAN and the tailnet, anything on the public
internet is still reachable from inside. A key's blast radius is whatever it
unlocks.

## An agent pod cannot help recover its own cluster

The `homelab` pod, now retired, was a Claude Code server working on the
repository that defines the cluster it ran in. That is circular, and it fails
in the one case where it would be most useful: if the cluster is down, so is
the agent that could help reason about why. The same holds for any agent pod
given this repository again.

[ADR 0006](../decisions/0006-claude-code-remote-control-pods.md) argued for
moving agents *off* the workstation and did not consider this, so it is recorded
here rather than there. The mitigation is not a second cluster — it is
remembering that the agent is a convenience and not a dependency:

- Recovery work is done from the **workstation**, which holds a checkout and can
  run Claude Code locally. [Disaster recovery](disaster-recovery.md) assumes
  nothing in the cluster is available.
- The repo is on GitHub and the age key is in the emergency kit, so nothing
  the cluster needs to come back lives only on an agent volume. What does live
  only there - session transcripts, unpushed work - is in the nightly backup.

The failure is mild in practice and worth naming anyway: an agent restarted
mid-change during its own cluster's image update, which is exactly the shape of
the problem in miniature.

## Known limits

- No Docker inside the pod. Projects whose tests need a Docker daemon are not
  served yet.
- A general slot has no `--spawn worktree`, because there is no repository at
  its working directory to branch from. Two concurrent sessions in one slot
  share a directory and can edit the same files. Giving the slot a `REPO_URL`
  restores the isolation.
- No cluster access, no LAN, no tailnet from inside, by policy, and no lab
  service but SearXNG. The one exception, the `brand` pod, is retired; the
  CronJobs it made run on in `brand-jobs` (`clusters/lab/brand-jobs/README.md`).
- Deleting a project's manifest prunes its volume: the checkout, the login and
  any uncommitted work go with it. Commit or push first.
- The volumes are in the nightly backup
  ([`clusters/lab/backup/`](../../clusters/lab/backup/README.md)), every one,
  after the rest of the list in `cronjob-backup.yaml`; targets added through
  the ConfigMap `backup-extra` run after them. They were left out at first
  as "a clone, a login, or a cache", which overlooked what only they hold:
  every Claude Code session's full transcript, and work not yet pushed. The
  restic pod there runs as uid 1000 under the `restricted` profile this
  namespace enforces, and the quota keeps one pod's room for it
  (`resourcequota.yaml`).
