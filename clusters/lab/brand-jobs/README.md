# brand-jobs

Scheduled work for the brand project: Kubernetes CronJobs that the `brand`
agent pod created, ran and deleted itself, through the Kubernetes API, in this
namespace and nowhere else. That pod is retired, with its ServiceAccount, Role
and RoleBinding; the CronJobs it left were never in this repository, so Flux
does not prune them, and they keep running on their own schedules.

## The exception to GitOps

Everything else in the lab is in this repository and Flux applies it. The
CronJobs here are not: brand created them live, so the namespace's *contents*
exist only in the cluster. Flux owns the frame around them - the namespace,
the jobs' account, the quota and the network policy, all in this directory -
and never touches what is inside, because those objects are not in its
inventory and pruning only removes what Flux itself applied.

The cost is that a rebuilt cluster comes back with an empty namespace. The
manifests of anything worth keeping belong in the brand project's own
repositories, to `kubectl apply` from there, so a lost CronJob is one command
away.

## Who can change them

No agent. The brand pod could manage CronJobs, Jobs, ConfigMaps and Secrets
here until it was retired; now a change to a job, running one now
(`kubectl create job --from=cronjob/<name> <run-name>`) or deleting one is
the owner's, with their own cluster access. A job's script and its
credentials stay here and never enter the repository.

Every job runs as this namespace's `default` account (`rbac.yaml`), which has
no rights and mounts no token unless a job's pod spec asks for one - and then
it is a token for nothing. No job can reach the Kubernetes API at all.

## What a job may reach

Cluster DNS, the internet, the Firefly API broker, Vikunja's API, Immich's
API, ClickHouse's HTTP port (8123) and Outline's API (`networkpolicy.yaml`,
with matching rules in those five services' own policies) - so a scheduled
post fetches its photo when it fires, with the key in the Secret `immich`
here (`IMMICH_API_KEY`, the same key as brand's, made by the owner:
`clusters/lab/immich/README.md`, step 9; the jobs still use it, so it is not
revoked with the brand pod). Not the house LAN, the tailnet or any other lab
service. Nothing can reach a job.

## Writing a CronJob that is admitted

The namespace enforces the `restricted` Pod Security level, and a pod that
does not meet it is refused when the Job tries to create it - which shows up
as a Job with no pods and a `FailedCreate` event, not as an error from
`kubectl apply`. Every container needs:

```yaml
securityContext:
  runAsNonRoot: true
  runAsUser: 1000          # or whatever non-root uid the image uses
  allowPrivilegeEscalation: false
  capabilities:
    drop: [ALL]
  seccompProfile:
    type: RuntimeDefault
```

Resources default to a 64Mi request and a 256Mi limit (`resourcequota.yaml`),
and a container may not ask for more than 1Gi. The namespace as a whole is
capped at four pods and 1Gi of requested memory at once, and at twenty
CronJobs. Set `successfulJobsHistoryLimit` and `failedJobsHistoryLimit` low
and `concurrencyPolicy: Forbid` unless overlap is intended.

A failed job raises the cluster's `KubeJobFailed` alert in Telegram, like any
other. Deleting the failed Job clears it.

## Checking it from a terminal

```bash
kubectl -n brand-jobs get cronjobs,jobs,pods
kubectl -n brand-jobs get roles,rolebindings
```

The first lists the jobs and their last runs. The second should list
nothing: the one Role and binding this directory had went with the brand pod.
