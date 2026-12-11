# 0009 — Reboots wait for the backup, through an alert kured already reads

- Status: accepted
- Date: 2026-12-11

## Context

kured reboots a node that an update has left needing a reboot, one node at
a time, between 03:00 and 06:00 UTC, and drains it first
([kured](../../clusters/lab/kured/README.md)). The nightly backup starts at
02:00 Copenhagen time, which is 01:00 UTC in winter and 00:00 in summer
([backup](../../clusters/lab/backup/README.md)). In late November a run took
73 to 107 minutes; from 2 to 11 December, 108 to 202, and seven of those ten
runs ended after 03:00 UTC.

On 2026-12-10 kured drained node02 at 03:02 UTC, evicted the backup's
driver, and the run failed. The failed Job keeps `KubeJobFailed` firing
for the three days it is kept: a message twice a day and, because kured
waits while any alert is firing, no reboot on any node for those three days
either.

The window and the schedule were each chosen on their own, and nothing tied
them together. The backup grew into the window.

## Decision

While a Job in the `backup` namespace is active, an alert fires:
`BackupRunning`, from kube-state-metrics' `kube_job_status_active`.
Alertmanager routes it to the `null` receiver, so it sends nothing. kured's
settings stay as they are: it already holds every reboot while an alert
outside its ignore list is firing, and it checks before it cordons a node.

The nightly Job gets a deadline of twenty hours, so that a run that hangs
ends, and says so, before the next night's run is due, instead of holding
reboots and skipping backups until someone notices.

### Alternatives considered

**kured's blocking pod selector**, a label selector kured checks for pods on
its own node before it drains. Rejected as the mechanism because it is per
node: it spares the node the driver or the restic pod is on, and not a run
disturbed by a reboot elsewhere - the Ceph pods that take the snapshot and
the clone, and the OSDs the restic pod reads from, can be on any node. The
driver pod also carries no label of ours to select it by.

**Moving the backup's start or kured's window.** Rejected because it only
makes an overlap less likely. How long a run takes varies from night to
night and has been growing, and the backup keeps Copenhagen time while kured
keeps UTC, so the gap between them changes by an hour twice a year.

## Consequences

- No drain starts while a backup runs, on any node. A drain already under
  way when a Job starts is not stopped. Only a Job that starts inside the
  window can meet one: a run started by hand, or the weekly prune, which
  starts as the window opens in winter once it is resumed.
- On a night the backup runs late, kured gets fewer of its hourly checks in
  the window, or none, and reboots wait for a later night.
  `HostRebootRequired` says so after three days, as before.
- The hold depends on kube-state-metrics. While it is down, the alert
  cannot fire and holds nothing. If Prometheus is down, kured cannot ask,
  and holds every reboot.
- A run that hangs costs one night's reboots, since its deadline is past
  the window. It then fails, and its Job holds reboots through
  `KubeJobFailed` for as long as the Job is kept, as any failed run does.
- There is a new alert that fires every night and is sent nowhere. It shows
  in Prometheus and Alertmanager while a backup runs, which is also the
  simplest way to see the hold. The Pi's display counts firing alerts as
  problems and leaves this one out by name; anything new that counts them
  has to do the same.
