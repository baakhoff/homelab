# Music Assistant

The house's music server: it searches the streaming sources added to it
(YouTube Music among them), keeps a library and queues, and plays to the
speakers on the LAN. The Yandex Station Mini 2 running Pulsar is one of those
speakers - a Sendspin player, announced through mDNS.

Once activated: at <https://music.lab.baakhoff.com>, and on Homepage under
Play. The web page and the API share port 8095; players receive audio on 8097
(the stream server) and Sendspin players connect on 8927.

## Stages

Music Assistant arrives in stages, because its first admin account belongs to
whoever finishes its setup page first, and because the host network it needs
is refused by the namespace's Pod Security baseline.

1. **Setup** - this folder as it is. The server runs on the ordinary pod
   network, its web server listens on 127.0.0.1 only, nothing routes to it,
   and the owner makes the admin account through a port-forward ("Login").
   The backup's RoleBinding and `restic-repo` Secret are in place; the volume
   is not yet on the nightly list.
2. **Activation** - three later changes, each after the checks of the one
   before: an admission policy for this namespace, the namespace's Pod
   Security label, then the host network with the Service and Ingress. Their
   files and the owner's checks: `activation/music-assistant/README.md`.
3. **Backup enrolment** - a patch in the same folder, once its prerequisites
   are live; independent of the activation.

## How it is put together

- **The server** (`deployment.yaml`), upstream's image `ghcr.io/music-assistant/server`,
  pinned to a release tag. One replica, `Recreate`, SQLite on the volume.
- **The guard** (`guard.yaml`), a script the server's pod runs from a
  ConfigMap with the server's own image. Music Assistant has no flag or
  variable for its listen address; it is the `bind_ip` setting of its web
  server in `/data/settings.json`. In the setup stage an init container pins
  it to 127.0.0.1 before every start, and refuses to start the pod on a
  settings file it cannot read. The probes run the guard inside the pod too:
  port 8095 must listen on loopback only and `/info` must answer there. At
  activation step 3 the init container instead opens the server to every
  interface, and only when an enabled admin account exists.
- **Locked in the setup stage**: no Service and no Ingress for the server,
  and `networkpolicy-setup-no-ingress.yaml` refuses all ingress to its pod.
- **On the host network once activated** (ADR 0013). Music Assistant finds
  local players over multicast mDNS and tells them where to fetch audio, so it
  needs the node's own LAN interface rather than a pod network. Then it binds
  8095, 8097 and 8927 on the node's address, it can reach anything the node
  can, the NAS included, and no NetworkPolicy applies to it. DNS stays the
  cluster's (`dnsPolicy: ClusterFirstWithHostNet`).
- **Admission once activated**: Pod Security baseline refuses the host
  network and has no per-pod exception, so a ValidatingAdmissionPolicy scoped
  to this namespace enforces baseline instead, with the host network allowed
  for the server's own pod only (ADR 0013). No privileged container, and no
  change outside this namespace.
- **The PO token server** (`pot-provider.yaml`), a second Deployment in the
  pod network. The YouTube Music source asks it for Google's proof-of-origin
  tokens; it is stateless, has no Ingress, and stays in the pod network
  because the endpoint is unauthenticated.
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

Setup-stage checks, before any activation step:

```bash
kubectl -n music-assistant get pods
```

Expect `music-assistant-...` `1/1 Running` and `pot-provider-...` `1/1 Running`.

```bash
kubectl -n music-assistant logs deploy/music-assistant -c bind-loopback
```

Expect `guard: web server pinned to 127.0.0.1`.

```bash
kubectl -n music-assistant get svc,ingress
```

Expect only `service/pot-provider`.

## Setup, in this order

1. **Admin account** - "Login" above, in the setup stage.
2. **Activation** - `activation/music-assistant/README.md`, steps 1 to 3.
   Everything below needs step 3: the host network for discovery, the
   Ingress for the URL.
3. **The station as a player.** Music Assistant discovers Sendspin players
   by itself; the Pulsar station announces `_sendspin._tcp` on the LAN. If no
   "Яндекс Станция Мини 2" player appears, check that both are on the same
   flat network and reachable: the server must see the multicast on the node
   it runs on (the station's log prints the announce), and the station must
   reach the node on 8927 and 8097.
4. **YouTube Music source.** Settings -> Music -> Add a music source ->
   YouTube Music. It needs YouTube Music Premium on the Google account (Free
   and Premium Lite fail to add), the account's login cookie, and the PO token
   server URL:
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

## Backup

Staged. `backup-driver` has a RoleBinding in the namespace and the
`restic-repo` Secret for it is in `clusters/lab/backup/`, encrypted, the
owner's like every other one. The volume is not on the nightly list yet: a
target whose Secret, RoleBinding or volume is not live fails, and after the
retry pass fails the whole night's run. It joins `BACKUP_TARGETS` with the
patch and checks in `activation/music-assistant/README.md` ("Backup
enrolment"), after the admin account exists so the first snapshot has files
in it.

## Things to know

- **Once activated, the host-network pod is not contained by the cluster's
  network rules.** It reaches the LAN as the node does (ADR 0013); that is the
  price of multicast discovery.
- **Ports 8095, 8097 and 8927 are taken on whichever node the pod runs on**,
  once activated. Nothing else in the lab uses them.
- **The phone app and a browser outside the lab** reach the server at
  <https://music.lab.baakhoff.com>; there is no gate, so the MA account's
  password is what protects it.
- **Upgrades**: bump the image tag in `deployment.yaml` (Renovate opens them).
  The guard writes the server's settings file by paths and keys read from
  2.11.1, so a new tag means reading them again in the new release, then
  moving `VERIFIED_IMAGE` in `guard.yaml`, the activation's Deployment and the
  tests' `IMAGE` along; `tests/music-assistant` fails until they agree. The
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
