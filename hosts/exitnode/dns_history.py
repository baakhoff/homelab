"""On-demand summaries of retained Pi-hole DNS history."""

import argparse
import ipaddress
import json
import os
import re
import sqlite3
import stat
import sys
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

HOUR = 3600
LOOKBACK = 7 * 24 * HOUR
MAX_CONFIG = 16 * 1024
MAX_MAPPINGS = 16
MAX_ROWS = 20_000
MAX_WAL = 64 * 1024 * 1024
QUERY_SECONDS = 2
PROGRESS_INTERVAL = 1000
MAX_PROGRESS_CALLS = 10_000

UTC_HOUR = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:00:00Z")
ALIAS = re.compile(r"[a-z][a-z0-9_-]{0,23}")
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")

# Pi-hole FTL enum reply_type, not DNS RCODE or the query's policy disposition.
REPLY_CLASSES = (
    "unknown", "nodata", "nxdomain", "cname", "ip", "domain", "rrname", "servfail",
    "refused", "notimp", "other", "dnssec", "none", "blob",
)
WINDOW = "q.timestamp >= ? AND q.timestamp < ? AND typeof(q.timestamp) IN ('integer', 'real')"


class Unavailable(Exception):
    """A fixed, public failure label; never a SQLite or filesystem error."""


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def absolute_path(value):
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//") or "\0" in value:
        raise ValueError
    path = Path(value)
    if len(value.encode("utf-8")) > 4096 or not path.name or ".." in path.parts:
        raise ValueError
    return path


def read_config(name, by_domain):
    path = absolute_path(name)
    # Nonblocking open and fstat avoid following a symlink or waiting on a pipe.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_size > MAX_CONFIG):
            raise ValueError
        raw = stream.read(MAX_CONFIG + 1)
    if len(raw) > MAX_CONFIG:
        raise ValueError
    doc = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    required = {"database", "clients", "domains"}
    if not isinstance(doc, dict) or not required <= doc.keys() <= required | {"grace_seconds"}:
        raise ValueError
    db = absolute_path(doc["database"])
    clients, domains = doc["clients"], doc["domains"]
    grace = doc.get("grace_seconds", 300)
    if type(grace) is not int or not 300 <= grace <= HOUR:
        raise ValueError
    if not all(isinstance(mapping, dict) and 1 <= len(mapping) <= MAX_MAPPINGS
               for mapping in (clients, domains)):
        raise ValueError

    addresses = set()
    for value in clients:
        if "%" in value:  # no IPv6 zone IDs
            raise ValueError
        address = ipaddress.ip_address(value)
        identity = getattr(address, "ipv4_mapped", None) or address
        if identity.is_unspecified:  # FTL uses the unspecified IPv4 address for hidden clients.
            raise ValueError
        addresses.add(identity)
    if len(addresses) != len(clients):
        raise ValueError
    for domain in domains:
        labels = domain.split(".")
        if (len(domain) > 253 or len(labels) < 2 or labels[-1].isdigit()
                or not all(DNS_LABEL.fullmatch(label) for label in labels)):
            raise ValueError
    aliases = list(clients.values()) + [value for value in domains.values() if value is not None]
    if (not all(isinstance(alias, str) and ALIAS.fullmatch(alias) for alias in aliases)
            or len(set(aliases)) != len(aliases) or (by_domain and None in domains.values())):
        raise ValueError
    return db, clients, domains, grace


def bucket_start(hour, now, grace):
    last = (int(now - grace) // HOUR - 1) * HOUR
    if hour is None:
        return last
    if not UTC_HOUR.fullmatch(hour):
        raise ValueError
    start = int(datetime.fromisoformat(hour).timestamp())
    if not now - LOOKBACK <= start <= last:
        raise ValueError
    return start


def readonly_uri(path):
    # mode=ro alone can still let SQLite create WAL sidecars when the folder is writable.
    if os.access(path.parent, os.W_OK):
        raise Unavailable("database unavailable")
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = path.with_name(path.name + suffix)
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            if not suffix:
                raise
            continue
        if (not stat.S_ISREG(info.st_mode) or not os.access(candidate, os.R_OK)
                or os.access(candidate, os.W_OK) or (not suffix and not info.st_size)):
            raise Unavailable("database unavailable")
        if suffix == "-wal" and info.st_size > MAX_WAL:
            raise Unavailable("query budget exceeded")
    return f"{path.as_uri()}?mode=ro"


def check_schema(conn):
    for name, kind in (("queries", "view"), ("query_storage", "table"),
                       ("domain_by_id", "table"), ("client_by_id", "table")):
        # The identifiers above are fixed, not supplied by the caller or the database.
        row = conn.execute(f"PRAGMA main.table_list('{name}')").fetchone()
        if row is None or row[:3] != ("main", name, kind):
            raise Unavailable("unsupported database schema")
    conn.execute("SELECT q.timestamp, q.domain, q.client, q.reply_type FROM main.queries AS q LIMIT 0")


def aggregate(conn, start, clients, domains, by_domain):
    window = (start, start + HOUR)
    (size,) = conn.execute(f"""
        SELECT COUNT(*) FROM (SELECT 1 FROM main.queries AS q WHERE {WINDOW} LIMIT ?)
    """, (*window, MAX_ROWS + 1)).fetchone()
    if size > MAX_ROWS:
        raise Unavailable("row limit exceeded")
    if not size:
        return []

    # Only placeholder counts shape the query. Private values remain bound parameters.
    client_slots = ",".join(["(?, ?)"] * len(clients))
    domain_slots = ",".join(["(?, ?)"] * len(domains))
    params = [item for pair in clients.items() for item in pair]
    for name, alias in domains.items():
        params.extend((name, alias if by_domain else ""))
    # Materialize only the matched aliases and bounded reply codes, not original queries.
    return conn.execute(f"""
        WITH clients(raw, alias) AS (VALUES {client_slots}),
             domains(raw, alias) AS (VALUES {domain_slots}),
             matches AS MATERIALIZED (
                SELECT c.alias AS client_alias, d.alias AS domain_alias,
                       CASE WHEN typeof(q.reply_type) = 'integer' AND q.reply_type BETWEEN 0 AND ?
                            THEN q.reply_type ELSE -1 END AS reply
                FROM main.queries AS q
                CROSS JOIN clients AS c ON q.client COLLATE BINARY = c.raw
                CROSS JOIN domains AS d ON q.domain COLLATE BINARY = d.raw
                WHERE {WINDOW}
             )
        SELECT client_alias, domain_alias, reply, COUNT(*) FROM matches
        GROUP BY client_alias, domain_alias, reply
        ORDER BY client_alias, domain_alias, reply
    """, (*params, len(REPLY_CLASSES) - 1, *window)).fetchall()


def read_counts(path, start, clients, domains, by_domain):
    deadline = time.monotonic() + QUERY_SECONDS
    calls = 0

    def over_budget():
        nonlocal calls
        calls += 1
        return calls >= MAX_PROGRESS_CALLS or time.monotonic() >= deadline

    uri = readonly_uri(path)
    if sqlite3.sqlite_version_info < (3, 37, 0):
        raise Unavailable("unsupported SQLite version")
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0.05, isolation_level=None)) as conn:
            conn.set_progress_handler(over_budget, PROGRESS_INTERVAL)
            conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 64 * 1024)
            conn.execute("PRAGMA query_only = ON")
            conn.execute("PRAGMA trusted_schema = OFF")
            conn.execute("PRAGMA temp_store = MEMORY")
            conn.execute("BEGIN")
            check_schema(conn)
            rows = aggregate(conn, start, clients, domains, by_domain)
    except sqlite3.Error as exc:
        code = getattr(exc, "sqlite_errorcode", 0) & 0xff
        reason = {
            sqlite3.SQLITE_BUSY: "database busy",
            sqlite3.SQLITE_LOCKED: "database busy",
            sqlite3.SQLITE_INTERRUPT: "query budget exceeded",
            sqlite3.SQLITE_ERROR: "unsupported database schema",
        }.get(code, "database unavailable")
        raise Unavailable(reason) from None
    if over_budget():
        raise Unavailable("query budget exceeded")
    return rows


def fail(reason, code=2):
    print(f"dns-history: {reason}", file=sys.stderr)
    return code


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise SystemExit(fail("invalid arguments"))


def main(argv=None, *, now=None):
    parser = Parser(prog="dns-history", allow_abbrev=False, description=__doc__)
    parser.add_argument("--enable", action="store_true", help="explicitly allow this one read")
    parser.add_argument("--config", metavar="PATH", help="private local JSON configuration")
    parser.add_argument("--hour", metavar="YYYY-MM-DDTHH:00:00Z", help="default: latest eligible hour")
    parser.add_argument("--by-domain", action="store_true", help="group by approved domain aliases")
    args = parser.parse_args(argv)
    if not args.enable:
        return fail("disabled")
    if sys.version_info < (3, 11):
        return fail("unsupported runtime", 3)
    if args.config is None:
        return fail("invalid arguments")
    try:
        path, clients, domains, grace = read_config(args.config, args.by_domain)
    except (OSError, ValueError, RecursionError):
        return fail("invalid configuration")
    try:
        start = bucket_start(args.hour, time.time() if now is None else now, grace)
    except (ValueError, OverflowError):
        return fail("invalid hour")
    try:
        rows = read_counts(path, start, clients, domains, args.by_domain)
    except OSError:
        return fail("database unavailable", 3)
    except Unavailable as exc:
        return fail(str(exc), 3)

    counts = []
    for client_alias, domain_alias, reply, count in rows:
        item = {"client_alias": client_alias, "reply_class": REPLY_CLASSES[reply] if reply >= 0 else "unclassified",
                "count": count}
        if args.by_domain:
            item["domain_alias"] = domain_alias
        counts.append(item)
    print(json.dumps({
        "bucket_start_utc": datetime.fromtimestamp(start, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "coverage": "unknown",
        "status": "observed_matches" if counts else "no_matches_observed",
        "counts": counts,
    }, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
