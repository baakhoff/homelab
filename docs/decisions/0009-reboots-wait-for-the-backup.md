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
waits while such an alert is firing, no reboot on any node for those three
days either.

The window and the schedule were each chosen on their own, and nothing tied
them together. The backup grew into the window.

## Decision

While a Job in the `backup` namespace is active, an alert fires:
`BackupRunning`, from kube-state-metrics' `kube_job_status_active`.
Alertmanager routes it to the `null` receiver, so it sends nothing. kured's
settings stay as they are: while an alert outside its ignore list is firing
it already approves no drain, and it asks before it takes its lock and
cordons a node.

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

- While the alert is firing, kured approves no new drain, on any node. It
  asks once per pass, before it takes the lock, and not again while it
  drains (up to 30 minutes) or before it reboots: a drain it approved
  before the alert fired goes on.
- The alert starts up to about a minute after a Job does, with a scrape and
  an evaluation every 30 seconds. A Job that starts inside the window can
  start after kured has asked: a run started by hand, or the weekly prune,
  which starts as the window opens in winter once it is resumed. For those,
  take kured's lock by hand first, as the backup README says.
- It counts the Jobs in the `backup` namespace: the driver, which stays
  active from the first target to the last. The restic Jobs run in the
  services' own namespaces and are not counted. If the driver fails or is
  killed, the alert ends within about a minute, while a restic Job it
  started can still be running until its own deadline; `KubeJobFailed`
  fires 15 minutes after Prometheus first sees the Job as failed, and in
  between nothing from this run holds kured.
- Evicting the driver is what fails a run outright, since its Job allows no
  retry. An evicted restic pod does not by itself: the driver tries failed
  targets once more after a pause.
- On a night the backup runs late, kured gets fewer of its hourly checks in
  the window; on a night with none left, reboots wait for a later night.
  `HostRebootRequired` says so after three days, as before.
- The hold depends on kube-state-metrics. While it cannot be scraped, the
  alert ends once its series go stale, and holds nothing. If Prometheus is
  down, kured cannot ask, and holds every reboot.
- A run that hangs costs one night's reboots, since its deadline is past
  the window. It then fails, and its Job holds reboots through
  `KubeJobFailed` for as long as the Job is kept, as any failed run does.
- There is a new alert that fires every night and is sent nowhere. It shows
  in Prometheus and Alertmanager while a backup runs, which is also the
  simplest way to see the hold. The Pi's display counts firing alerts as
  problems and leaves this one out by name; anything new that counts them
  has to do the same.
