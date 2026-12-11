# CoreDNS

The cluster's DNS is k3s's own CoreDNS add-on, not something this repository
deploys: k3s applies it from `/var/lib/rancher/k3s/server/manifests/` on
every server. It starts with **one pod**. When kured drained the node that
pod was on (2026-11-30), every pod in the cluster lost DNS for about three
minutes, until CoreDNS started again elsewhere: the agent pods failed to
resolve `api.anthropic.com` and restarted five times each.

So it runs **two pods**, on two different nodes, and `pdb.yaml` lets a drain
evict only one at a time. The other keeps answering through every reboot.

## The second pod

k3s's manifest sets no replica count, so k3s leaves a count set by hand
alone, also when it re-applies the manifest at start. Flux cannot own just
that one field of a Deployment k3s owns, so it is one command, once:

```bash
kubectl -n kube-system scale deploy coredns --replicas=2
kubectl -n kube-system get pods -l k8s-app=kube-dns -o wide
```

The two must be on different nodes. k3s's manifest already spreads them
across nodes (`topologySpreadConstraints`, `DoNotSchedule`).

**After rebuilding the cluster from scratch**, run it again: a new cluster
starts with one pod.
