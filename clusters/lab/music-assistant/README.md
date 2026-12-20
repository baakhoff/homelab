# Music Assistant

The house's music server: it searches the streaming sources added to it
(YouTube Music among them), keeps a library and queues, and plays to the
speakers on the LAN. The Yandex Station Mini 2 running Pulsar is one of those
speakers - a Sendspin player, announced through mDNS.

At <https://music.lab.baakhoff.com>, and on Homepage under Play. The web page
and the API share port 8095; players receive audio on port 8097.

## How it is put together

- **The server** (`deployment.yaml`), upstream's image `ghcr.io/music-assistant/server`,
  pinned to a release tag. One replica, `Recreate`, SQLite on the volume.
- **On the host network, the only pod in the lab that is** (ADR 0013). Music
  Assistant finds local players over multicast mDNS and tells them where to
  fetch audio, so it needs the node's own LAN interface rather than a pod
  network. Consequences: it binds 8095 and 8097 on the node's address; it can
  reach anything the node can, the NAS included; and no NetworkPolicy applies
  to it.
- **DNS is the cluster's** (`dnsPolicy: ClusterFirstWithHostNet`), so the
  cluster names - `pot-provider.music-assistant.svc.cluster.local` among them -
  resolve inside the pod as they do for any other.
- **The PO token server** (`pot-provider.yaml`), a second Deployment in the
  pod network. The YouTube Music source asks it for Google's proof-of-origin
  tokens; it is stateless, has no Ingress, and is left in the pod network
  because the endpoint is unauthenticated.
- **The volume** `music-assistant-data` (10Gi, `ceph-block`) holds everything:
  the database, accounts and tokens, and the caches under `/data/.cache`.
  Nightly restic backup, `music-assistant/music-assistant-data` in
  `BACKUP_TARGETS`.
- **No Pocket ID gate** (`ingress.yaml` says why): Music Assistant keeps its
  own accounts, and the phone app and the Home Assistant integration present
  an MA token, which a cookie gate would block. Pocket ID is not a sign-in
  provider MA speaks, so it is an exception like Vaultwarden and Plex.

## Login

The first visitor creates the admin account at <https://music.lab.baakhoff.com>.
That setup page only answers for **15 minutes after the server starts**
(`SETUP_WINDOW_MINUTES` in the server's controller), so create it straight
after the first rollout. Missed the window: restart the server and it is open
again for 15 minutes.

```bash
kubectl -n music-assistant delete pod -l app.kubernetes.io/name=music-assistant
```

More users are made in Settings -> Users. Home Assistant can also sign in
through its own OAuth link once the integration is added.

## Setup, in this order

1. **Admin account** - the paragraph above, right after the first rollout.
2. **The station as a player.** Music Assistant discovers Sendspin players
   by itself; the Pulsar station announces `_sendspin._tcp` on the LAN. If no
   "Яндекс Станция Мини 2" player appears, check that both are on the same
   flat network and reachable: the server must see the multicast on the node
   it runs on (the station's log prints the announce).
3. **YouTube Music source.** Settings -> Music -> Add a music source ->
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
4. **Home Assistant.** Settings -> Devices & services -> Add integration ->
   Music Assistant, server URL
   `http://music-assistant.music-assistant.svc.cluster.local` (cluster
   network, so no gate or ingress in the way; the page URL works too) and
   approve the pairing when Music Assistant asks. Players then appear as
   `media_player` entities; HA 2026.12.2+ plus the Pulsar integration adds the
   spoken music skills.

## Backup

The data volume is on the nightly list (`music-assistant/music-assistant-data`)
and `backup-driver` has a RoleBinding in the namespace. The `restic-repo`
Secret for this namespace is the owner's, like every other one:

```bash
sops -d clusters/lab/backup/restic-repo-vaultwarden.sops.yaml \
  | sed -E 's/^( +)namespace: vaultwarden$/\1namespace: music-assistant/' \
  > clusters/lab/backup/restic-repo-music-assistant.sops.yaml
grep -E '^ +namespace:' clusters/lab/backup/restic-repo-music-assistant.sops.yaml
sops --encrypt --in-place clusters/lab/backup/restic-repo-music-assistant.sops.yaml
```

Without that Secret the next nightly run fails at this target.

## Things to know

- **The host-network pod is not contained by the cluster's network rules.**
  It reaches the LAN as the node does (see ADR 0013); that is the price of
  multicast discovery.
- **Ports 8095 and 8097 are taken on whichever node the pod runs on.** Nothing
  else in the lab uses them.
- **The phone app and a browser outside the lab** reach the server at
  <https://music.lab.baakhoff.com>; there is no gate, so the MA account's
  password is what protects it.
- **Upgrades**: bump the image tag in `deployment.yaml` (Renovate opens them);
  the database migrates on first start. Do not switch between stable and beta
  by changing the tag.
- **Restart after changing source or account settings**: the settings live in
  SQLite and apply at once; a restart is only needed if the database or the
  Secret changes.

## What goes to the warehouse

Nothing yet. The play history sits in the SQLite database; to feed ClickHouse
raw the ingest needs an API token created for it in Music Assistant (Settings
-> Users), which can only be made once the server runs - the same order the
Forgejo feed took.

## In lab-mcp

Nothing yet. Music Assistant's API can search, play and set volume; tools for
it come after the API token exists.
