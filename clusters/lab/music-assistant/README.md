# Music Assistant

The house's music server: it searches the streaming sources added to it
(YouTube Music among them), keeps a library and queues, and plays to the
speakers on the LAN. Three Yandex stations running Pulsar (a Station Mini 2
and two Station Lite) are among those speakers - Sendspin players, announced
through mDNS or given by address. How the stations are set up:
[docs/runbooks/voice-satellites.md](../../../docs/runbooks/voice-satellites.md).

At <https://music.lab.baakhoff.com>, and on Homepage under Play. The web
page and the API share port 8095; players receive audio on 8097 (the stream
server) and Sendspin players connect on 8927.

## Stages

Music Assistant arrived in stages, because its first admin account belongs to
whoever finishes its setup page first, and because the host network it needs
is refused by the namespace's Pod Security baseline. All of them are done:
`STAGE` says `host-network` and the volume is on the nightly backup list.

1. **Setup** - how this folder began (`STAGE` said `setup`). The server ran
   on the ordinary pod network, its web server was held to 127.0.0.1:8095
   from inside its own process, nothing routed to it, and the owner made the
   admin account through a port-forward ("Login"). The backup's RoleBinding
   and `restic-repo` Secret were in place; the volume was not yet on the
   nightly list.
2. **Activation** - three later changes, each after the checks of the one
   before: an admission policy for this namespace, the namespace's Pod
   Security label, then the host network with the Service and Ingress. Each
   copied its files here and moved `STAGE` (`admission`, `pod-security`,
   `host-network`); the tests refuse a step applied in part or mixed. Their
   files and the owner's checks: `activation/music-assistant/README.md`.
3. **Backup enrolment** - a patch in the same folder, applied once its
   prerequisites were live; independent of the activation.

## How it is put together

- **The server** (`deployment.yaml`), upstream's image `ghcr.io/music-assistant/server`,
  pinned to a release by digest. One replica, `Recreate`, SQLite on the
  volume.
- **The guard** (`guard.yaml`), a script from a ConfigMap that runs inside
  the server's own process. Music Assistant has no flag or variable for its
  listen address; it is the `bind_ip` setting of its web server in
  `/data/settings.json`, and when a bind there fails the server binds every
  interface instead. The pod puts the guard's `mass` first on `PATH`, so the
  image's own entrypoint starts the server through it at every start of the
  container. In the setup stage it pins `bind_ip` 127.0.0.1 and `bind_port`
  8095, then holds the web server's listener: any other address or port, IPv6
  or the fallback to all interfaces included, ends the process before it
  listens. It refuses to start at all on a settings file it cannot read, or
  on an image other than the one it was read against. The probes run the
  guard inside the pod too: port 8095 must listen on loopback only and
  `/info` must answer there. At activation step 3 the guard instead opens the
  server to every interface, at every start, and only while an enabled admin
  account exists.
- **Locked during the setup stage**: there was no Service and no Ingress for
  the server, and a NetworkPolicy refused all ingress to its pod. Activation
  step 3 removed that policy and added the Service and the Ingress.
- **On the host network** (ADR 0013). Music Assistant finds local players over
  multicast mDNS and tells them where to fetch audio, so it needs the node's own
  LAN interface rather than a pod network. It binds 8095, 8097 and 8927 on the
  node's address, it can reach anything the node can, the NAS included, and no
  NetworkPolicy applies to it. DNS stays the cluster's
  (`dnsPolicy: ClusterFirstWithHostNet`).
- **Admission**: Pod Security baseline refuses the host network and has no
  per-pod exception, so a ValidatingAdmissionPolicy scoped to this namespace
  enforces baseline instead, with the host network allowed for the server's own
  pod only (ADR 0013). No privileged container, and no change outside this
  namespace.
- **The PO token server** (`pot-provider.yaml`), a second Deployment in the
  pod network. The YouTube Music source asks it for Google's proof-of-origin
  tokens; it is stateless and has no Ingress. Its endpoint is
  unauthenticated, so it runs with `replicas: 1` only once YouTube Music is
  added, and `pot-provider-from-server` admits ingress only on 4416, only
  from the node pod-network addresses the server's host-network requests
  arrive under: the flannel.1 (`.0`) and cni0 (`.1`) address of each node
  the server can run on (`node02` 10.42.0.0/24, `node03` 10.42.1.0/24,
  `node04` 10.42.2.0/24; measured live, setup step 4 below). Anything else
  on those nodes that reaches pod IPs as the node - kubelet's probes of the
  pod, other host-network pods such as node-exporter - passes too; pods
  hold other addresses in those blocks and are refused.
- **The volume** `music-assistant-data` (10Gi, `ceph-block`) holds everything:
  the settings, the database, accounts and tokens, and the caches under
  `/data/.cache`.
- **No Pocket ID gate** (the activation's `ingress.yaml` says why): Music
  Assistant keeps its own accounts, and the phone app and the Home Assistant
  integration present an MA token, which a cookie gate would block. Pocket ID
  is not a sign-in provider MA speaks, so it is an exception like Vaultwarden
  and Plex.

## Login

Music Assistant makes the first account that completes its setup page the
admin. The page answers only while no account exists, and only for 15 minutes
after each start (`SETUP_WINDOW_MINUTES` in the server's web controller) - a
deadline, not a lock. The lock is that in the setup stage the server listens
on 127.0.0.1 inside its pod, which only a port-forward reaches. On the
workstation:

```bash
kubectl -n music-assistant port-forward deploy/music-assistant 8095:8095
```

Expect `Forwarding from 127.0.0.1:8095 -> 8095`. Leave it running, open
<http://localhost:8095> in a browser on the same machine, make the admin
account, then stop the port-forward with Ctrl-C. The server's log prints a
setup URL with the pod's address; that one does not answer, by design.

Missed the 15 minutes: restart the server and the page is open again.

```bash
kubectl -n music-assistant delete pod -l app.kubernetes.io/name=music-assistant
```

More users are made in Settings -> Users. Home Assistant signs in through its
own pairing once the integration is added (below).

Setup-stage checks (the state before any activation step; kept for a
rebuild):

```bash
kubectl -n music-assistant get pods
```

Expect one pod, `music-assistant-...` `1/1 Running`. The PO token server was
stopped (`replicas: 0`) until its own pull request (setup step 4).

```bash
kubectl -n music-assistant logs deploy/music-assistant -c music-assistant | grep 'guard:'
```

Expect `guard: web server pinned to 127.0.0.1:8095`, then
`guard: armed: web server held to 127.0.0.1:8095`. A `guard: refused` line
and the container restarting means the server tried to listen elsewhere:
send the log back.

```bash
kubectl -n music-assistant get svc,ingress,endpoints
```

Expect only `service/pot-provider` and `endpoints/pot-provider` with no
addresses (`<none>`), and no Ingress.

## Setup, in this order

1. **Admin account** - "Login" above, in the setup stage.
2. **Activation** - `activation/music-assistant/README.md`, steps 1 to 3.
   Everything below needs step 3: the host network for discovery, the
   Ingress for the URL.
3. **The stations as players.** Music Assistant discovers Sendspin players
   by itself; a Pulsar station announces `_sendspin._tcp` on the LAN (8928 on
   the station). If a station's log says connected to the server but no
   player appears in MA, set the Sendspin provider's log level to Debug and
   read its log for `Ignoring disabled sendspin client: <id>`: MA keeps a
   stored player record per Sendspin client id and drops a client whose
   record is `enabled: false`. Enable the record under Settings -> Players ->
   Status filter -> Disabled, restart Pulsar, and put the log level back to
   Global. Then name the player, put it in the same HA area as its ESPHome
   device, and turn on exposing the player to HA and to Assist. If
   discovery finds nothing: both must be on the same flat network, the
   server's node must see the station's multicast announce, and the node and
   the station must reach each other: 8928 on the station, 8927 and 8097 on
   the node.
4. **YouTube Music source.** The **PO token helper** runs first: its pull
   request (`clusters/lab/music-assistant/pot-provider.yaml`, described in
   `activation/music-assistant/README.md`, "The PO token helper") sets
   `replicas: 1` and replaces the ingress lock with
   `pot-provider-from-server`, which admits the server's node addresses
   only. Check it once Flux has applied that merge:

   ```bash
   kubectl -n music-assistant get pods,svc,endpoints -l app.kubernetes.io/name=pot-provider
   ```

   Expect the `pot-provider-...` pod `1/1 Running`, its Service and an
   endpoint with the pod's address. Then Settings -> Music -> Add a music
   source -> YouTube Music. It needs YouTube Music Premium on the Google
   account (Free and Premium Lite fail to add), the account's login cookie,
   and the PO token server URL:
   - **Login Cookie** from an incognito window at music.youtube.com signed in:
     DevTools -> Network -> filter `/browse` -> reload -> the request ->
     Request Headers -> the whole `Cookie` value. It must contain
     `__Secure-3PAPISID`; close the window without logging out.
   - **PO Token Server URL**: `http://pot-provider.music-assistant.svc.cluster.local:4416`
   - Username: the Gmail address (or a brand account id).
   The cookie expires after a while; when playback stops with `401: Unauthorized`
   or `Unable to fetch PO Token`, repeat the cookie step. The setup is
   unofficial and best-effort - YouTube offers no API for this.

5. **Home Assistant.** Settings -> Devices & services -> Add integration ->
   Music Assistant, server URL `https://music.lab.baakhoff.com`. Home Assistant
   checks the server at that URL, then opens `<url>/login` in your browser to
   approve the pairing, so the URL must work from both - a cluster-only
   `svc.cluster.local` name does not open in the browser. If Home Assistant
   offers a discovered server instead, its URL is the node's address on 8095,
   which also works from the LAN. Players then appear as `media_player`
   entities; HA 2026.12.2+ plus the Pulsar integration adds the spoken music
   skills.

6. **Voice control and music everywhere.** The spoken music phrases are
   Pulsar's own local skills: its Settings -> Music wizard takes a playlist
   (or the «Включи музыку» choice) per phrase - «Включи мою волну», «Включи
   избранное», «Включи музыку» - and its player check wants the MA player in
   the same HA area as the station and exposed to Assist; press Check again
   after changing either. **Music on all stations at once** is a group:
   Settings -> Players -> + Add group player, tick the stations (Sendspin
   keeps them in sync), turn on Expose player to Home Assistant for the
   group, then reload the Music Assistant integration in HA (Settings ->
   Devices & services -> Music Assistant -> Reload) so the group's
   `media_player` entity appears. In Pulsar's wizard the «Включи музыку
   везде» step lists only HA `media_player` entities from the music_assistant
   platform whose state attribute `mass_player_type` is `group` - Pulsar
   reads Home Assistant's registry, not MA's API; a group missing there is
   not exposed or HA was not reloaded. «Алиса, включи музыку везде» applies
   the «Включи музыку» choice to that ready-made group; it does not create a
   group or move the queue, and «стоп» stops the group. For requests Pulsar
   does not know by heart, HA's **Model Context Protocol Client** integration
   pointed at this server's `/mcp` endpoint and given to the conversation
   agent lets the AI resolve them.

## Backup

Enrolled. `backup-driver` has a RoleBinding in the namespace, the `restic-repo`
Secret for it is in `clusters/lab/backup/`, encrypted, like every other one, and
the volume is on the nightly list in `BACKUP_TARGETS`
(`clusters/lab/backup/cronjob-backup.yaml`, with its row in
`clusters/lab/backup/README.md`) next to the other targets. The enrolment steps
and rollback are in `activation/music-assistant/README.md` ("Backup enrolment").

The first run after enrolment wrote a snapshot of
`/data/music-assistant/music-assistant-data` - 411 files, 14 directories,
85.9 MiB - and a restore into a fresh `ceph-block` claim in the `backup`
namespace (a `restic/restic` Job of that path and target) brought back the
same 411 files and 85.9 MiB. So the snapshot is restorable, not merely
written; a completed Job alone would prove neither.

## Things to know

- **The host-network pod is not contained by the cluster's network rules.**
  It reaches the LAN as the node does (ADR 0013); that is the price of
  multicast discovery.
- **Ports 8095, 8097 and 8927 are taken on whichever node the pod runs on.**
  Nothing else in the lab uses them.
- **The phone app and a browser outside the lab** reach the server at
  <https://music.lab.baakhoff.com>; there is no gate, so the MA account's
  password is what protects it.
- **Upgrades**: Renovate cannot move this alone. The image is pinned by
  digest in `deployment.yaml` and the activation's Deployment, and the guard
  holds the server's listener and writes its settings by names read from
  2.11.1, and refuses to start any other build. A new release means reading
  those names again (`contract()` in `guard.yaml` names them), then moving
  `VERIFIED_IMAGE`, `VERIFIED_VERSION` and `VERIFIED_REVISION` in
  `guard.yaml`, both Deployments and the tests' `IMAGE` together;
  `tests/music-assistant` and its image check fail until they agree. The
  database migrates on first start. Do not switch between stable and beta by
  changing the tag.
- **Settings apply at once**: source and account settings live in the
  server's database; a restart is only needed if the volume or the Secret
  changes. The web server's own listen address is the guard's, rewritten at
  every start; changing it in the UI does nothing lasting.

## What goes to the warehouse

Nothing yet. The play history sits in the SQLite database; to feed ClickHouse
raw the ingest needs an API token created for it in Music Assistant (Settings
-> Users), which can only be made once the server runs - the same order the
Forgejo feed took.

## In lab-mcp

Nothing yet. Music Assistant's API can search, play and set volume; tools for
it come after the API token exists.
