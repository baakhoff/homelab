# 0013 — Music Assistant runs on the host network so it can find LAN players

- Status: accepted
- Date: 2026-12-20

## Context

The house's music now has to reach the Yandex Station that runs Pulsar. In
Pulsar the station is a Sendspin player: it announces `_sendspin._tcp` over
mDNS on the LAN and Music Assistant - the music server Home Assistant works
with - discovers players that way and streams to the address it saw them on.
Upstream ships Music Assistant as a Home Assistant app or a Docker container,
and for Docker its documentation requires `network_mode: host` (or macvlan):
the server discovers local players over multicast mDNS/uPnP and players open
connections back to the server's LAN address. It names Kubernetes as
unsupported.

Here Home Assistant is Home Assistant Container in k3s, so the app route does
not exist. A pod on the ordinary pod network has no multicast (flannel
forwards none) and no LAN-addressable IP, so it would discover no player.

The alternatives were: running Music Assistant on the NAS through TrueNAS
apps - the NAS configuration is not in git (ADR 0008) and the thing would
live outside the repo, its backup and its network rules - or a pod on the
host network, inside the repo, with everything else the lab gives a service.

## Decision

Music Assistant is its own Deployment in `clusters/lab/music-assistant/` on
the cluster, with `hostNetwork: true` and
`dnsPolicy: ClusterFirstWithHostNet`. It is the only pod in the lab on the
host network.

- **Pod Security `baseline`, not `restricted`.** The restricted profile
  forbids `hostNetwork`. The rest of the hardening stays: uid 1000, no
  capabilities, no privilege escalation, RuntimeDefault seccomp, no
  service-account token, only its own volume mounted.
- **No NetworkPolicy applies to it.** A host-network pod is the node's
  network namespace, where Kubernetes network rules do not reach; it can
  reach the LAN (the NAS included) the way the node does. The namespace has a
  `networkpolicy-no-nas.yaml` like every other open namespace, but no rule in
  it reaches the server pod; it covers only the PO token server, which is
  not on the host network.
- **Its ports are the node's.** 8095 (web UI and API) and 8097 (stream server)
  bind on the node it is scheduled on. Nothing else in the lab uses them.
- **The PO token server** the YouTube Music source needs runs as a normal pod
  in the same namespace, so its unauthenticated HTTP port is cluster-only.

## Consequences

- Music Assistant discovers the station (and any other Sendspin, AirPlay,
  Chromecast or uPnP player later added) by mDNS, and players reach it at the
  node's LAN address.
- The service gets the ordinary lab shape otherwise: a Ceph volume in the
  nightly backup, an Ingress on the wildcard, Homepage tile, README.
- The containment the lab usually has from NetworkPolicies is absent for
  this one pod: a compromise of the server is a foothold on the node's
  network, like the node itself. It is bought back as far as the container
  runtime allows (non-root, no capabilities, no token, one volume).
- If upstream ever adds a beacon-multicast or explicit-player path that works
  from the pod network, this ADR can be superseded and the pod moved back.
