# homelab

Building a homelab out of spare hardware to learn production infrastructure end to end —
networking, clustering, Kubernetes, GitOps, observability — and to host agentic dev
tooling (Claude Code instances) off my main workstation.

The build is documented here as it happens: what exists, how it was set up, and which
decisions were made and why.

## The lab, v2.0

![A 10-inch 3D-printed rack with yellow rails on a wooden floor: a mesh Wi-Fi unit on top, an eight-port switch and a keystone patch panel in the top units, three HP Elite Mini 600 G9 in printed mounts below them, and a shelf of power adapters at the bottom, with yellow patch cords still hanging loose out of the front](docs/images/rack-v2.0.jpg)

Everything from the floor is in the rack: the switch and the keystone patch panel at
the top, the three mini PCs in their mounts, the power adapters on the shelf at the
bottom, and the mesh unit sitting on the lid. The patch cords arrived and are plugged
in but not yet dressed, which is why the front looks the way it does. This photo gets
replaced as the build changes, and the one it replaces moves to
[the lab over time](docs/history.md) — which is what the version number is for.

## Hardware

| Device | Specs | Status |
|---|---|---|
| Raspberry Pi 3B+ `exitnode` | 4× Cortex-A53 @ 1.4 GHz, 1 GB RAM — [details](docs/hardware.md) | in service: Pi-hole DNS, Tailscale exit node + subnet router, wired |
| 3× HP Elite Mini 600 G9 | i5-12500T · 16 GB DDR5 · 512 GB NVMe · 1 GbE — [details](docs/hardware.md) | in service: a three-node k3s cluster with replicated Ceph storage — [bring-up](docs/runbooks/node-bring-up.md) |
| NAS `nas` | Pentium Gold G5400 · 16 GB RAM · 256 GB NVMe boot · WD Red Plus 2 TB · 1 GbE — [details](docs/hardware.md#nas--nas) | installed: TrueNAS Community Edition, wired, alerting to Telegram; pool `tank` with an encrypted SMB share and NFS shares for Immich and Plex, snapshotted, single disk, no off-site copy — [bring-up](docs/runbooks/nas-bring-up.md) |
| Switch | TP-Link TL-SG108E, 8 × 1 GbE, web-managed — [details](docs/hardware.md) | in service: the wired backbone — [the network](docs/network.md) |
| Rack | 10″ 3D-printed, 12U — [KWS Rack V2 and the printed mounts](docs/hardware.md#rack) | in service: switch, patch panel, the three mini PCs and their power adapters are mounted; cables still to be dressed |
| 3× Yandex stations | Station Mini 2 ×1, Station Lite ×2 — [details](docs/hardware.md#speakers--three-yandex-stations) | in service: Home Assistant voice satellites and Music Assistant players, one per room and together as a group — [how](docs/runbooks/voice-satellites.md) |

Hardware that has left service is in [the lab over time](docs/history.md).

## Services

The cluster's web services sign in with a Pocket ID passkey, either through
the app's own login or through the oauth2-proxy gate. Three exceptions:
Vaultwarden keeps its own master password, Plex signs in with plex.tv accounts,
the only login its TV apps know, and Music Assistant keeps its own username and
password because its phone app and the Home Assistant integration use a token
API that a browser gate would block.

| Service | What it is |
|---|---|
| [Homepage](https://gethomepage.dev) | Everyday and Ops dashboards with discovered service links, health dots and cluster status ([layout and maintenance](clusters/lab/homepage/README.md)). |
| [Pocket ID](https://pocket-id.org) | Passkey-only sign-in that every other service in the lab logs in through. |
| [oauth2-proxy](https://github.com/oauth2-proxy/oauth2-proxy) | The login gate for services that have no login of their own. |
| [Vaultwarden](https://github.com/dani-garcia/vaultwarden) | Bitwarden-compatible password vault for the household. |
| [Paperless-ngx](https://github.com/paperless-ngx/paperless-ngx) | Household documents, scanned, OCR'd in four languages and searchable. |
| [ConvertX](https://github.com/C4illin/ConvertX) | Converts files between most formats: images, documents, e-books, audio and video. |
| [Stirling-PDF](https://www.stirlingpdf.com) | Merges, splits, reorders and edits PDFs, and turns a stack of images into one PDF. |
| [cobalt](https://github.com/imputnet/cobalt) | Saves video and audio from a link, streamed straight to the device with nothing kept on the server. |
| [SearXNG](https://github.com/searxng/searxng) | Private web search: one query to dozens of engines, results merged, nothing tracked; the agents search through it too. |
| [lab-mcp](images/lab-mcp/README.md) | The lab's own [MCP](https://modelcontextprotocol.io) server: notes, tasks, photos, documents, the house and the warehouse as tools for an AI agent running on a local model. |
| [IT-Tools](https://github.com/CorentinTh/it-tools) | About eighty small browser-side tools: encoders, formatters, generators and converters. |
| [Firefly III](https://github.com/firefly-iii/firefly-iii) | Household finances: accounts in any currency, budgets, recurring bills and reports. |
| [n8n](https://n8n.io) | Visual automations: schedules, emails and webhooks wired to any service in or outside the lab. |
| [Apache Kafka](https://kafka.apache.org) | The event bus every source writes its raw data to. |
| [Kafbat UI](https://github.com/kafbat/kafka-ui) | A read-only browser view of Kafka: topics, messages and consumer lag. |
| [ClickHouse](https://clickhouse.com) | The column store those events land in, queried in SQL. |
| [Apache Airflow](https://airflow.apache.org) | Runs the data pipelines: API snapshots into Kafka, and the dbt models. |
| [dbt](https://www.getdbt.com) | The SQL models that build the warehouse's layers from the raw data. |
| [CloudBeaver](https://github.com/dbeaver/cloudbeaver) | DBeaver in the browser: every database in the lab, read-only, with an SQL editor and result grids. |
| [Termix](https://github.com/Termix-SSH/Termix) | Every server in one browser page: an SSH terminal, each host's CPU, memory and disk, files over SFTP, Docker containers and tunnels. |
| [Forgejo](https://forgejo.org) | A git server of our own: a copy of every GitHub repository, kept in step, with a web view, issues and pull requests. |
| [Mealie](https://mealie.io) | Recipes imported from any site by link, meal plans and shared shopping lists. |
| [SparkyFitness](https://github.com/CodeWithCJ/SparkyFitness) | Calorie and macro tracking with an AI that logs meals from a photo, plus exercise and weight, with a phone app. |
| [Outline](https://www.getoutline.com) | Notes and documents in a polished web editor, organised in collections, with every edit kept in its history; an agent reads and writes them too. |
| [Karakeep](https://karakeep.app) | Links, notes and files saved from the browser or the phone's share menu, with a copy of each page kept, AI tags and summaries, and full-text search. |
| [BMM](https://github.com/baakhoff/bmm) | Social media management: profiles with their X and Instagram accounts, posts drafted, scheduled and published, and an API and MCP server for everything its web app does. |
| [Dawarich](https://github.com/Freika/dawarich) | Location history from the phone on a map: trips, visits, countries and stats, a self-hosted Google Timeline. |
| [Photon](https://github.com/komoot/photon) | Turns Dawarich's coordinates into streets, cities and places, from OpenStreetMap, without sending them out of the lab. |
| [Immich](https://immich.app) | The family's photos and videos: phones back up to it, with faces, places and search in any language, and the library on the NAS. |
| [Manyfold](https://manyfold.app) | The 3D models in one library on the NAS, by creator, collection and tag, each in a 3D viewer, and sent on to the slicer. |
| [Sculta](https://github.com/wrong-nebula/sculta) | 3D parts from a few lines of text, as measurements, pictures and files to print, for the agents' tools; evaluated in a worker with no network. |
| Geometry worker | Mesh checks, parametric CAD with STEP out and Blender renders for the agents' tools, one job at a time in a worker with no outbound network access. |
| Knowledge base | One search by meaning across Outline, Paperless, Karakeep and Vikunja for the agents' tools, each hit checked against its source; turned on step by step by its runbook, with Outline indexed so far; Karakeep configured, first sync unverified. |
| [Plex](https://www.plex.tv) | Films and series from the NAS to the TVs, phones and browsers, converting on the cluster's Intel graphics what a device cannot play. |
| [Music Assistant](https://music-assistant.io) | Music from the streaming sources added to it, YouTube Music among them, to the speakers of the house; the three Pulsar stations are among its players ([how](clusters/lab/music-assistant/README.md)). |
| [Grafana](https://grafana.com/oss/grafana/) | Dashboards for the cluster's metrics and logs. |
| [Prometheus](https://prometheus.io) | The metrics store and its alert rules. |
| [Alertmanager](https://prometheus.io/docs/alerting/latest/alertmanager/) | Firing alerts and silences; notifications go to Telegram. |
| [Loki](https://grafana.com/oss/loki/) | Log storage for every pod, queried from Grafana. |
| [Trivy Operator](https://github.com/aquasecurity/trivy-operator) | Checks every image the cluster runs for known CVEs, daily; critical ones with a fix go to Telegram. |
| [Headlamp](https://headlamp.dev) | Kubernetes UI: pods, logs, events and Flux state. |
| [epicurus](https://github.com/baakhoff/epicurus) | The assistant: its core, web shell and modules. |
| [Minecraft server](https://github.com/itzg/docker-minecraft-server) | Java Edition server for the household. |
| [Pi-hole](https://pi-hole.net) | DNS and ad blocking for the house and the tailnet, on the Pi. |

## Where things run

- **node02, node03, node04** — k3s with embedded etcd, all three as servers,
  reconciled by Flux from `clusters/lab/`, and from a second, private
  repository for what is better not published
  ([how](clusters/lab/private/README.md)). Rook-Ceph runs an OSD on each and
  serves replicated block storage as the cluster's default StorageClass, with a
  CSI snapshot class on top of it; csi-driver-nfs mounts NAS shares, one
  static volume per share and no StorageClass. cert-manager and ingress-nginx,
  kube-prometheus-stack and Loki, Trivy Operator scanning every image for
  CVEs ([how](clusters/lab/trivy-operator/README.md)), kured rebooting a node
  that a kernel update needs rebooted ([how](clusters/lab/kured/README.md))
  and system-upgrade-controller moving k3s to the version Renovate proposes
  ([how](clusters/lab/system-upgrade/README.md)), Headlamp and Homepage,
  Vaultwarden, epicurus
  ([ADR 0007](docs/decisions/0007-epicurus-rebuilt-on-kubernetes.md)), and the
  agent pods: Claude Code Remote Control servers on volumes that follow the pod
  between nodes ([how](docs/runbooks/agent-pods.md), [how the nodes got
  here](docs/runbooks/node-bring-up.md)), and a Minecraft server for the
  household, the one thing on the cluster that reaches the LAN as raw TCP
  rather than through the ingress controller
  ([how](clusters/lab/minecraft/README.md)), and Pocket ID, a passkey-only
  OpenID Connect provider that Grafana signs in through, and that
  oauth2-proxy puts in front of everything with no login of its own
  ([how](clusters/lab/pocket-id/README.md)), and Paperless, the household's
  documents scanned, OCR'd and searchable
  ([how](clusters/lab/paperless/README.md)), and ConvertX, file conversion
  between most formats in the browser, behind that same gate
  ([how](clusters/lab/convertx/README.md)), and Stirling-PDF beside it for
  merging, splitting and reordering PDFs
  ([how](clusters/lab/stirling-pdf/README.md)), and cobalt, which saves video
  and audio from a link straight to the device
  ([how](clusters/lab/cobalt/README.md)), and SearXNG, private web search for
  the household and the agents ([how](clusters/lab/searxng/README.md)), and IT-Tools, a page of small
  browser-side utilities ([how](clusters/lab/it-tools/README.md)), and
  Firefly III for the household's finances in every currency
  ([how](clusters/lab/firefly/README.md)), and Mealie for recipes, meal plans
  and shopping lists ([how](clusters/lab/mealie/README.md)), and SparkyFitness
  for calories, meals and exercise ([how](clusters/lab/sparkyfitness/README.md)), and
  Dawarich keeping the phones' location history ([how](clusters/lab/dawarich/README.md)), with
  Photon naming its streets and places ([how](clusters/lab/photon/README.md)), and
  Immich for the family's photos and videos, its library on the NAS
  ([how](clusters/lab/immich/README.md)), and
  Plex for films and series, also from the NAS, transcoding on the nodes'
  Intel graphics through Intel's device plugin
  ([how](clusters/lab/plex/README.md)), and
  Outline for notes and documents ([how](clusters/lab/notes/README.md)), and
  Karakeep keeping saved links with a copy of each page ([how](clusters/lab/karakeep/README.md)), and
  Manyfold for the 3D models ([how](clusters/lab/manyfold/README.md)), and
  Sculta turning a few lines of text into 3D parts for the agents, with no
  network at all ([how](clusters/lab/sculta/README.md)), and a geometry
  worker for their mesh checks, CAD and renders, with no outbound network
  access ([how](clusters/lab/geometry/README.md)), and a knowledge base
  searching Outline, Paperless, Karakeep and Vikunja by meaning for the
  agents, turned on step by step with Outline indexed so far and
  Karakeep configured but its first sync unverified
  ([how](clusters/lab/knowledge/README.md)), and
  BMM for social media ([how](clusters/lab/bmm/README.md)), and n8n for
  automations between all of it ([how](clusters/lab/n8n/README.md)), and Kafka
  feeding ClickHouse, where every source's raw data is kept for querying
  ([how](clusters/lab/data/README.md)), and Airflow running the pipelines
  that pull the services' data in and the dbt models that shape it
  ([how](clusters/lab/airflow/README.md)), and CloudBeaver reading every
  database in the lab from the browser ([how](clusters/lab/cloudbeaver/README.md)), and Termix
  opening a terminal on every server ([how](clusters/lab/termix/README.md)), and Forgejo
  keeping a copy of every git repository ([how](clusters/lab/forgejo/README.md)), and
  Music Assistant playing music on the speakers
  ([how](clusters/lab/music-assistant/README.md)). Nightly restic backup of its volumes
  to object storage, taken from CSI snapshots so each one is atomic rather than
  crash-consistent ([how](clusters/lab/backup/README.md)).
- **exitnode** — Pi-hole answering DNS for the house (through the router's DHCP)
  and for the tailnet (through Tailscale's DNS override); Tailscale exit node and
  subnet router, so LAN-only things are reachable from anywhere on the tailnet
  ([how](docs/runbooks/pi-exitnode.md)). Also the lab's jump host and the sender
  for Wake-on-LAN, being the only always-on Linux box on the wired segment.
- **nas** — TrueNAS Community Edition on its own box, outside the cluster
  ([why](docs/decisions/0008-truenas-for-the-nas.md),
  [how](docs/runbooks/nas-bring-up.md)). On the LAN and alerting to the same
  Telegram chat as Alertmanager. One pool on one disk, snapshotted hourly and
  daily, shares an encrypted `personal` dataset to Windows over SMB, and
  Immich's photo library and Plex's films to the cluster's nodes over NFS. No
  redundancy and no off-site copy, so it is not the only copy of anything.
- **Speakers** — three Yandex stations on the Wi-Fi, running Pulsar instead of
  the stock firmware: Home Assistant Assist voice satellites (ESPHome API) and
  Music Assistant players, one per room and grouped for the whole house
  ([how](docs/runbooks/voice-satellites.md)).
- **Workstation** — a client: `kubectl`, `flux`, git. Hosts nothing.

Every machine except the speakers, which are on Wi-Fi, is wired to one managed
switch; addressing, the port map and how it is all reached from outside are in
[the network](docs/network.md).

## Repo layout

```
clusters/           # Flux-reconciled Kubernetes manifests, one directory per component
  lab/              #   the node02-04 cluster
activation/         # staged manifests Flux does not apply, copied into clusters/ one checked step at a time
hosts/              # host-level config installed by hand, outside GitOps
  node01/backup/    #   the retired laptop's restic units, kept as a record
  exitnode/         #   the Pi: sshd hardening, forwarding sysctl, cloud-init guard, wake-nodes
  nodes/            #   node02-04, configured identically: netplan, cloud-init guard, sshd
images/
  claude-agent/     # container image for the Claude Code agent pods, built by GitHub Actions
  paperless-ngx/    # upstream Paperless-ngx plus extra OCR languages, built the same way
  cobalt-web/       # cobalt's web page, which upstream does not publish, built the same way
  airflow/          # Airflow plus Cosmos, the Kafka client and dbt, built the same way
  sculta/           # Sculta's HTTP worker, upstream's release binary checked over HTTP, published the same way
pipelines/          # the data warehouse's Airflow DAGs and dbt project, pulled by Airflow
tests/              # checks on manifests and docs that belong to no image, run by GitHub Actions
docs/
  hardware.md       # hardware inventory and specs
  network.md        # addressing, the switch, how the lab is reached from outside
  history.md        # what the lab looked like before it looked like this
  decisions/        # architecture decision records (ADRs)
  runbooks/         # disaster recovery, the Pi, the cluster nodes, the NAS, the agent pods, the geometry worker, the knowledge base, the voice satellites
```

## Principles

- Everything as code, GitOps where possible — if it's not in the repo, it doesn't exist.
- No secrets in the repo, ever. Encrypted (SOPS/age) once GitOps needs them.
- Docs updated in the same change that alters behavior, not later.
- Docs describe what exists and what was decided — not what might happen.
- Skills over convenience: choices favor what transfers to production work.
