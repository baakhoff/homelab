# alerts: Alertmanager, alert groups and silences (read only)

GET only. Paths are relative to `/api/v2`.

## Endpoints
- GET /alerts: JSON list of alerts. The `active`, `silenced`, `inhibited` and `unprocessed` flags default to true; set a flag to false to exclude that category. `receiver` is a regex; `receiver_matchers` filters by receiver labels. Check `status.state` (`unprocessed`, `active` or `suppressed`), `status.silencedBy` and `status.inhibitedBy`.
  Example: `api_call("alerts", "GET", "/alerts", query={"filter": ['alertname="ExampleQueueSlow"', 'severity="warning"']})`.
- GET /alerts/groups: JSON list of routing groups with their receivers and alerts. Filters: `active`, `silenced`, `inhibited`, `muted`, `filter`, `receiver` and `receiver_matchers`. `muted=false` excludes groups whose alerts are all muted.
  Example: `api_call("alerts", "GET", "/alerts/groups", query={"receiver": "^example-team$"})`.
- GET /silences: JSON list of silences. `filter` finds only silences containing each requested matcher with the same label, operator and value. An empty list does not mean the alert is not silenced. Use `active`, `expired` and `pending` to exclude states (all default to true). `status.state` is `expired`, `active` or `pending`.
  Example: `api_call("alerts", "GET", "/silences", query={"filter": ['alertname="ExampleQueueSlow"']})`.
- GET /silence/{id}: one silence by its UUID.

To check whether an alert is silenced, read `status.silencedBy` on the alert from `GET /alerts`, then use `GET /silence/{id}` for each ID.

In `query`, give `filter` as a list. Each matcher is sent as its own `filter` parameter.

Use `metrics` to see which Prometheus rules are pending or firing. Use `alerts` to see what Alertmanager received, how it grouped alerts, which receivers they route to, and which alerts are silenced or inhibited.
