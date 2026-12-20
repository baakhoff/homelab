# Architecture Decision Records

One file per decision, numbered, never edited after acceptance — superseded instead.

Format per ADR:

```markdown
# NNNN — Title

- Status: proposed | accepted | superseded by NNNN
- Date: YYYY-MM-DD

## Context
What situation forces a decision.

## Decision
What was chosen.

## Consequences
What follows — good and bad.
```

## Index

- [0001 — Public GitHub repo, private working notes](0001-public-github-repo.md)
- [0002 — Bare-metal Ubuntu Server on the first node](0002-bare-metal-first-node.md)
- [0003 — epicurus runs as a compose stack in Incus](0003-epicurus-compose-in-incus.md) — superseded by 0007
- [0004 — restic to S3 object storage for backups](0004-restic-to-object-storage.md)
- [0005 — The Pi is the house DNS and the tailnet's door, outside the cluster](0005-pi-house-dns-and-tailnet-door.md)
- [0006 — Claude Code instances run in the cluster as Remote Control server pods](0006-claude-code-remote-control-pods.md)
- [0007 — epicurus is rebuilt on Kubernetes, not moved](0007-epicurus-rebuilt-on-kubernetes.md)
- [0008 — TrueNAS Community Edition on the NAS, not Ubuntu with ZFS by hand](0008-truenas-for-the-nas.md)
- [0009 — Reboots wait for the backup, through an alert kured already reads](0009-reboots-wait-for-the-backup.md)
- [0010 — Sculta runs as a stateless worker with no network, reached only through lab-mcp](0010-sculta-runs-as-a-worker-with-no-network.md)
- [0011 — Geometry runs as a gated worker with no network, reached only through lab-mcp](0011-geometry-runs-as-a-gated-worker-with-no-network.md)
- [0012 — The knowledge base is a gated, derived index, reached only through lab-mcp](0012-knowledge-base-is-a-gated-derived-index.md)
- [0013 — Music Assistant runs on the host network so it can find LAN players](0013-music-assistant-on-the-host-network.md)
