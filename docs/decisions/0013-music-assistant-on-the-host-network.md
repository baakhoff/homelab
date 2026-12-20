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

Two more facts shape how it gets there. Pod Security `baseline`, which the
namespace enforces like the lab's other open namespaces, refuses
`hostNetwork`, and Pod Security has no per-pod exception. And Music
Assistant makes the first account to finish its setup page the admin, from
any client that reaches its web port; the page's 15-minute window after each
start is a deadline, not access control.

## Decision

Music Assistant is its own Deployment in `clusters/lab/music-assistant/` on
the cluster. It ends up with `hostNetwork: true` and
`dnsPolicy: ClusterFirstWithHostNet`, the only pod in the lab on the host
network, in stages (the service README, "Stages"):

- **Setup stage, on the pod network.** The namespace enforces baseline and
  every pod passes it. The server's web server listens on 127.0.0.1 only: an
  init container pins the server's own `bind_ip` setting before every start
  and fails closed, and the probes fail on a listener beyond loopback. No
  Service, no Ingress, and a NetworkPolicy refusing all ingress to the pod.
  The owner makes the admin account through `kubectl port-forward`.
- **Admission by a namespace-scoped ValidatingAdmissionPolicy, not a
  privileged container or a cluster-wide change.** At activation the
  namespace's Pod Security enforce label becomes `privileged` (baseline stays
  as warn and audit), and the policy `music-assistant-pod-security`, matching
  this namespace only and failing closed, enforces every baseline control on
  every pod. Its one exception is the host network, with the host ports equal
  to the container ports that it implies, for the server's pod as the
  ReplicaSet controller creates it from the `music-assistant` Deployment - and
  only while that pod runs non-root, with every capability dropped, no
  privilege escalation, no service-account token and only its own kinds of
  volume. The backup driver's RoleBinding lets it create Jobs here; the Job
  controller's pods never match the exception.
- **The host network only after the admin exists.** The activation's init
  container sets `bind_ip` to all interfaces only when an enabled admin
  account exists in the server's database, so the setup page never answers
  on the LAN.
- **No NetworkPolicy applies to the server once on the host network.** A
  host-network pod is the node's network namespace, where Kubernetes network
  rules do not reach; it can reach the LAN (the NAS included) the way the
  node does. The namespace's `networkpolicy-no-nas.yaml` selects every pod
  (`podSelector: {}`): the PO token server and also the backup's restic Job
  pods, which keep their egress to object storage and lose only the NAS.
- **Its ports are the node's.** 8095 (web UI and API), 8097 (stream server)
  and 8927 (Sendspin) bind on the node it is scheduled on. Nothing else in
  the lab uses them.
- **The PO token server** the YouTube Music source needs runs as a normal pod
  in the same namespace, so its unauthenticated HTTP port is cluster-only.
- **Not `restricted`**, at any stage: besides the host network, the backup's
  restic worker runs as root in namespaces not listed in
  `RESTIC_NONROOT_NAMESPACES`, as here. Moving this namespace to restricted
  needs that list first, or the night's backup of this volume is refused.

## Consequences

- Music Assistant discovers the station (and any other Sendspin, AirPlay,
  Chromecast or uPnP player later added) by mDNS, and players reach it at the
  node's LAN address.
- The service gets the ordinary lab shape otherwise: a Ceph volume in the
  nightly backup once enrolled, an Ingress on the wildcard, Homepage tile,
  README.
- The containment the lab usually has from NetworkPolicies is absent for
  this one pod: a compromise of the server is a foothold on the node's
  network, like the node itself. It is bought back as far as the container
  runtime allows (non-root, no capabilities, no token, one volume), and the
  admission policy keeps the exception to that one pod.
- The guard writes the server's settings file by paths and keys read from
  the pinned release; each upgrade re-reads them. `kubectl debug` is refused
  on the host-network server pod.
- If upstream ever adds a beacon-multicast or explicit-player path that works
  from the pod network, this ADR can be superseded and the pod moved back.
