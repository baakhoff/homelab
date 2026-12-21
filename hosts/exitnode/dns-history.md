# Pi-hole history reader

`dns_history.py` reports one hour of **observed** matches from the existing local
Pi-hole FTL database. It is off unless explicitly enabled on each invocation.
It does not collect, store, ship, or schedule anything, and does not change the
`dns-metrics` health check, timer, or monitoring.

## Output

A successful invocation writes one JSON object to stdout. Example with synthetic aliases:

```json
{
  "bucket_start_utc": "2026-01-01T09:00:00Z",
  "coverage": "unknown",
  "status": "observed_matches",
  "counts": [{"client_alias": "unit-a", "reply_class": "ip", "count": 3}]
}
```

Default counts group the allowed domains together by client alias and reply
class. `--by-domain` adds `domain_alias` to each count and requires an alias for
every allowed domain. Only groups with matches are returned. `no_matches_observed`
with `counts: []` may mean no matching queries, a gap in logging or retention,
redacted identities, or data not yet flushed. Even when matches were observed,
`coverage` remains `unknown`: this source cannot prove hour completeness, and an
absent group is not a known zero. Re-running the same hour can change its counts.

`reply_class` is FTL's answer classification, not the DNS RCODE or whether
Pi-hole blocked a query. The supported classes, in FTL enum order (0–13), are
`unknown`, `nodata`, `nxdomain`, `cname`, `ip`, `domain`, `rrname`, `servfail`,
`refused`, `notimp`, `other`, `dnssec`, `none`, and `blob`. Null, nonintegers and
out-of-range values are `unclassified`, distinct from FTL's explicit `unknown`.
Raw addresses, domains, names, rows, identifiers, paths, and SQLite diagnostics
are not returned. Refusals have no JSON or partial counts: exit 2 for disabled,
invalid arguments/configuration/hour; exit 3 for an unavailable or busy database,
unsupported schema/runtime, or exceeded budget. Stderr contains a fixed reason.

## Configuration and limits

Supply a private UTF-8 JSON mapping file via `--config` (absolute path, local
regular file, owned by the invoking user, no group or other mode bits, at most
16 KiB). Keep it outside the checkout in a private directory with no sharing
ACLs. There is no default config or database path. Example with synthetic values:

```json
{
  "database": "/path/to/existing/pihole-FTL.db",
  "clients": {"192.0.2.7": "unit-a"},
  "domains": {"synthetic.test": "target-a"},
  "grace_seconds": 300
}
```

- `clients` and `domains` each take 1–16 entries. Clients are exact IPv4 or IPv6
  address text as represented by FTL, not CIDRs, names, or globs. Equivalent
  IP spellings cannot be entered as separate clients. Unspecified addresses,
  including FTL's hidden-client placeholder, are not valid clients. Domains must be lowercase,
  dotted ASCII DNS names without a trailing dot; IDNs must use lowercase A-labels.
  Both comparisons are exact and case-sensitive, with no suffix matching.
- Aliases are unique across both maps and match `[a-z][a-z0-9_-]{0,23}`. Use opaque
  aliases, not real device names. A domain value can be `null` when a per-domain
  breakdown is not wanted. Omit ambiguous or reassigned client addresses. Aliases
  and small counts are not anonymization; keep even aggregate output private.
- An hour is `[start,start+1h)` in UTC. `--hour YYYY-MM-DDTHH:00:00Z` selects one
  explicitly; otherwise the latest eligible closed hour is used. Its start must
  be within the last seven days and its end must be at least `grace_seconds` in
  the past. Grace defaults to 300 seconds and accepts integers from 300 to 3600.
- SQLite checks for more than 20,000 timestamped rows in the hour **before**
  allowlist filtering. Counting to one beyond the cap rejects the entire request;
  it does not sample. A 50 ms SQLite busy timeout, a two-second monotonic SQLite
  query deadline, and a progress check every 1,000 VM instructions (at most
  10,000 checks) also bound the work, including scans outside the hour. The query
  budget can be exhausted below 20,000 rows, for example when matches are spread
  across many allowed clients and domains. The deadline is cooperative, not a
  guarantee against stalled operating-system I/O.
  An existing WAL over 64 MiB is rejected at preflight. No retry is automatic.

## Data and compatibility

The reader owns no data. It uses Python 3.11+ with SQLite 3.37+. When explicitly
enabled, the Python version is checked before reading the mapping or database;
a failed check exits 3 with `dns-history: unsupported runtime`. The reader uses the
[FTL v6.6 database view][view] and [reply enum][enum] as its schema reference:
`queries` must be a view exposing `timestamp`, `client`, `domain`, `reply_type`,
backed by the ordinary `query_storage`, `domain_by_id`, and `client_by_id` tables.
The view resolves linked IDs or passes older text through. Missing or unresolved
clients/domains cannot match. The timestamp must be a numeric Unix timestamp;
other timestamp types are outside this contract. A matching schema is not proof
of a particular installed FTL release, retention, or privacy setting.

One SQLite snapshot supplies both the size check and the aggregate. The database
is opened with `mode=ro`, `query_only` enabled and SQLite temporary storage in
memory. It must be a local regular file; the invoking identity must already have
read access but not write access to the database, any existing sidecars, or the
database directory. This also prevents SQLite from creating sidecars. On WAL
sources SQLite must be able to use the existing WAL/shared-memory files in
read-only mode. There is no `immutable=1` fallback, WAL copy, or database copy.
Use an owner-controlled path to the trusted FTL database, not a symlink, network
filesystem, or untrusted SQLite file.

## Owner activation and rollback

1. Check the disabled path from this directory. It must print only
   `dns-history: disabled` and exit 2, without reading a mapping or database.

   ```sh
   python3 -IB ./dns_history.py
   ```

2. Before enabling it, verify the installed FTL/SQLite versions and schema,
   reply enum, existing read-only permissions (including WAL access), and a
   grace that covers the observed FTL flush delay. Approve the exact client and
   domain allowlists privately. Do not enable or extend raw query retention,
   relax privacy settings, grant new permissions, or use `sudo` to make the tool
   work. If any prerequisite fails, leave it off.
3. Prepare the private config as the existing read-only identity, then make one
   local foreground invocation. A refusal is not a zero count. Do not paste or
   send either the mapping or the aggregate to logs or a shared channel.

   ```sh
   python3 -IB ./dns_history.py --enable --config "$HOME/.config/dns-history.json"
   ```

Rollback: stop using `--enable` and, if no longer wanted, remove only the private
mapping and any manually installed copy of the reader. Do not change or remove
Pi-hole's database, sidecars, logging/retention settings or health checks.

The standalone tests in `tests/test_dns_history.py` use only synthetic SQLite
fixtures; run them as an unprivileged user so the file-permission checks are real.
They do not establish compatibility or runtime on the Pi.

[view]: https://github.com/pi-hole/FTL/blob/v6.6/src/database/query-table.c#L1098-L1105
[enum]: https://github.com/pi-hole/FTL/blob/v6.6/src/enums.h#L59-L75
