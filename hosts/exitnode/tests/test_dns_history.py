"""Exercise the one-shot CLI only with synthetic SQLite databases."""

import json
import os
import runpy
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "dns_history.py"


def cli(*args):
    return subprocess.run(
        [sys.executable, "-IB", str(SCRIPT), *map(str, args)],
        text=True, capture_output=True, timeout=5, check=False,
    )


def assert_failure(result, reason, code=2):
    assert result.returncode == code
    assert result.stdout == ""
    assert result.stderr == f"dns-history: {reason}\n"


def test_disabled_does_not_open_config(tmp_path):
    fifo = tmp_path / "private-input"
    os.mkfifo(fifo)
    assert_failure(cli("--config", fifo), "disabled")


def test_enable_flag_cannot_be_abbreviated(tmp_path):
    assert_failure(cli("--en", "--config", tmp_path / "private-input"), "invalid arguments")


@pytest.mark.parametrize(("args", "status", "reason"), [
    ([], 2, "disabled"),
    (["--enable"], 3, "unsupported runtime"),
])
def test_older_python_does_not_open_configuration(tmp_path, capsys, monkeypatch, args, status, reason):
    main = runpy.run_path(str(SCRIPT))["main"]
    monkeypatch.setitem(main.__globals__, "sys", SimpleNamespace(version_info=(3, 10, 0), stderr=sys.stderr))
    reads = []

    def read_config(*args):
        reads.append(args)
        raise ValueError

    monkeypatch.setitem(main.__globals__, "read_config", read_config)
    assert main([*args, "--config", str(tmp_path / "synthetic-config.json")]) == status
    assert capsys.readouterr() == ("", f"dns-history: {reason}\n")
    assert reads == []


CLIENT = "192.0.2.7"
OTHER = "192.0.2.8"
DOMAIN = "synthetic.test"
SECOND_DOMAIN = "second.test"
PRIVATE_DOMAIN = "not-approved.test"
HOUR = 3600


@pytest.fixture
def bucket():
    return (int(datetime.now(timezone.utc).timestamp()) // HOUR - 2) * HOUR


def iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def fixture_db(tmp_path):
    folder = tmp_path / "source"
    folder.mkdir()
    # URI punctuation in the filename must remain a filename, not SQLite parameters.
    db = folder / "query?mode=rw#test.db"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executescript("""
            CREATE TABLE query_storage (id INTEGER PRIMARY KEY, timestamp INTEGER NOT NULL,
                domain INTEGER NOT NULL, client INTEGER NOT NULL, reply_type INTEGER);
            CREATE TABLE domain_by_id (id INTEGER PRIMARY KEY, domain TEXT NOT NULL);
            CREATE TABLE client_by_id (id INTEGER PRIMARY KEY, ip TEXT NOT NULL, name TEXT);
            CREATE INDEX timeidx ON query_storage(timestamp);
            CREATE VIEW queries AS SELECT id, timestamp,
                CASE typeof(domain) WHEN 'integer' THEN
                    (SELECT domain FROM domain_by_id WHERE id = q.domain) ELSE domain END AS domain,
                CASE typeof(client) WHEN 'integer' THEN
                    (SELECT ip FROM client_by_id WHERE id = q.client) ELSE client END AS client,
                reply_type FROM query_storage q;
        """)
        conn.execute("INSERT INTO domain_by_id VALUES (1, ?)", (DOMAIN,))
        conn.execute("INSERT INTO client_by_id VALUES (1, ?, 'private-host')", (CLIENT,))
    yield db
    folder.chmod(0o700)
    db.chmod(0o600)


def freeze(db):
    for path in db.parent.iterdir():
        if path.is_file() and not path.is_symlink():
            path.chmod(0o444)
    db.parent.chmod(0o555)


def insert(db, rows):
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany("INSERT INTO query_storage(timestamp, domain, client, reply_type) VALUES (?, ?, ?, ?)", rows)


def config(tmp_path, db, **changes):
    path = tmp_path / "mapping.json"
    doc = {"database": str(db), "clients": {CLIENT: "unit-a"},
           "domains": {DOMAIN: "target-a", SECOND_DOMAIN: "target-b"}}
    path.write_text(json.dumps(doc | changes), encoding="utf-8")
    path.chmod(0o600)
    return path


def test_exact_matches_alias_only_and_closed_hour(tmp_path, fixture_db, bucket):
    insert(fixture_db, [
        (bucket - 1, 1, 1, 4), (bucket, 1, 1, 4), (bucket + HOUR - 0.5, DOMAIN, CLIENT, 4),
        (bucket + HOUR, 1, 1, 4), (bucket + 1, f"sub.{DOMAIN}", CLIENT, 4),
        (bucket + 2, DOMAIN.upper(), CLIENT, 4), (bucket + 3, f"{DOMAIN}.", CLIENT, 4),
        (bucket + 4, f"{DOMAIN}\0suffix", CLIENT, 4), (bucket + 5, DOMAIN, OTHER, 4),
        (bucket + 6, PRIVATE_DOMAIN, CLIENT, 4), (bucket + 7, SECOND_DOMAIN, CLIENT, 4),
        (bucket + 8, 900, 1, 4), (bucket + 9, 1, 900, 4),
    ])
    path = config(tmp_path, fixture_db)
    freeze(fixture_db)
    before = fixture_db.read_bytes()
    result = cli("--enable", "--config", path, "--hour", iso(bucket))
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    assert json.loads(result.stdout) == {
        "bucket_start_utc": iso(bucket), "coverage": "unknown", "status": "observed_matches",
        "counts": [{"client_alias": "unit-a", "reply_class": "ip", "count": 3}],
    }
    by_domain = cli("--enable", "--by-domain", "--config", path, "--hour", iso(bucket))
    assert by_domain.returncode == 0, by_domain.stderr
    assert json.loads(by_domain.stdout)["counts"] == [
        {"client_alias": "unit-a", "domain_alias": "target-a", "reply_class": "ip", "count": 2},
        {"client_alias": "unit-a", "domain_alias": "target-b", "reply_class": "ip", "count": 1},
    ]
    for marker in (CLIENT, OTHER, DOMAIN, SECOND_DOMAIN, PRIVATE_DOMAIN, "private-host", str(fixture_db)):
        assert marker not in result.stdout + by_domain.stdout
    assert fixture_db.read_bytes() == before
    assert set(fixture_db.parent.iterdir()) == {fixture_db}


@pytest.mark.parametrize("non_matching", [False, True])
def test_no_matches_does_not_claim_zero_or_coverage(tmp_path, fixture_db, bucket, non_matching):
    if non_matching:
        insert(fixture_db, [(bucket, PRIVATE_DOMAIN, CLIENT, 0)])
    path = config(tmp_path, fixture_db, domains={DOMAIN: None})
    freeze(fixture_db)
    result = cli("--enable", "--config", path, "--hour", iso(bucket))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "bucket_start_utc": iso(bucket), "coverage": "unknown", "status": "no_matches_observed", "counts": [],
    }


def test_explicit_unknown_and_unclassified_are_distinct(tmp_path, fixture_db, bucket):
    insert(fixture_db, [(bucket, 1, 1, code) for code in (0, 12, 13, None, 90, -1, "unexpected", 4.25)])
    path = config(tmp_path, fixture_db)
    freeze(fixture_db)
    result = cli("--enable", "--config", path, "--hour", iso(bucket))
    assert result.returncode == 0, result.stderr
    assert {row["reply_class"]: row["count"] for row in json.loads(result.stdout)["counts"]} == {
        "unknown": 1, "none": 1, "blob": 1, "unclassified": 5,
    }


@pytest.mark.parametrize("change", [
    {"clients": {}}, {"clients": {"synthetic.test": "unit-a"}},
    {"clients": {CLIENT: "unit-a", OTHER: "unit-a"}},
    {"clients": {"2001:db8::1": "unit-a", "2001:0db8::1": "unit-b"}},
    {"clients": {"0.0.0.0": "unit-a"}}, {"clients": {"::ffff:0.0.0.0": "unit-a"}},
    {"clients": {CLIENT: "private.host"}}, {"clients": {CLIENT: "unit-a\n"}},
    {"domains": {}}, {"domains": {"*.test": "target-a"}},
    {"domains": {"UPPER.test": None}}, {"domains": {"tail.test.": None}},
    {"domains": {DOMAIN: False}}, {"domains": {DOMAIN: "unit-a"}},
    {"domains": {DOMAIN: "target-a", SECOND_DOMAIN: "target-a"}},
    {"grace_seconds": True}, {"grace_seconds": 299}, {"grace_seconds": 3601},
    {"unexpected": "private-input"}, {"database": "/"},
    {"clients": {f"192.0.2.{i}": f"synthetic-{i}" for i in range(1, 18)}},
    {"domains": {f"synthetic-{i}.test": None for i in range(17)}},
])
def test_invalid_mapping_rejected_before_database(tmp_path, bucket, change):
    path = config(tmp_path, tmp_path / "no-source", **change)
    assert_failure(cli("--enable", "--config", path, "--hour", iso(bucket)), "invalid configuration")


@pytest.mark.parametrize("kind", ["duplicate", "permissions", "symlink", "fifo", "large", "encoding", "deep"])
def test_unsafe_configuration_files_are_rejected(tmp_path, bucket, kind):
    path = config(tmp_path, tmp_path / "no-source")
    if kind == "duplicate":
        path.write_text(path.read_text().replace(f'"{CLIENT}": "unit-a"',
                                                 f'"{CLIENT}": "unit-a", "{CLIENT}": "unit-b"'))
    elif kind == "permissions":
        path.chmod(0o640)
    elif kind == "symlink":
        link = tmp_path / "config-link"
        link.symlink_to(path)
        path = link
    elif kind == "fifo":
        path = tmp_path / "config-pipe"
        os.mkfifo(path, 0o600)
    elif kind == "large":
        path.write_bytes(b" " * 17_000)
    elif kind == "encoding":
        path.write_bytes(b"\xff")
    else:
        path.write_text("[" * 2500 + "]" * 2500)
    assert_failure(cli("--enable", "--config", path, "--hour", iso(bucket)), "invalid configuration")


def test_breakdown_without_all_domain_aliases_is_rejected_before_database(tmp_path):
    path = config(tmp_path, tmp_path / "no-source", domains={DOMAIN: None, SECOND_DOMAIN: "target-b"})
    assert_failure(cli("--enable", "--by-domain", "--config", path), "invalid configuration")


@pytest.mark.parametrize("hour", ["2099-01-01T12:00:00Z", "2020-01-01T12:00:00Z",
                                    "2026-12-18T12:00:00+00:00", "2026-12-18T12:00:01Z",
                                    "2026-02-30T12:00:00Z", "private-input"])
def test_invalid_hour_never_reaches_database(tmp_path, hour):
    path = config(tmp_path, tmp_path / "no-source")
    assert_failure(cli("--enable", "--config", path, "--hour", hour), "invalid hour")


def test_exact_grace_and_lookback_boundaries(tmp_path, fixture_db, capsys):
    main = runpy.run_path(str(SCRIPT))["main"]
    path = config(tmp_path, fixture_db, grace_seconds=HOUR)
    freeze(fixture_db)
    start = int(datetime(2026, 12, 1, 12, tzinfo=timezone.utc).timestamp())
    args = ["--enable", "--config", str(path)]
    assert main(args, now=start + 2 * HOUR - 1) == 0
    assert json.loads(capsys.readouterr().out)["bucket_start_utc"] == iso(start - HOUR)
    assert main(args + ["--hour", iso(start)], now=start + 2 * HOUR - 1) == 2
    assert capsys.readouterr().err == "dns-history: invalid hour\n"
    assert main(args, now=start + 2 * HOUR) == 0
    assert json.loads(capsys.readouterr().out)["bucket_start_utc"] == iso(start)
    old = args + ["--hour", iso(start)]
    assert main(old, now=start + 7 * 24 * HOUR) == 0
    assert json.loads(capsys.readouterr().out)["bucket_start_utc"] == iso(start)
    assert main(old, now=start + 7 * 24 * HOUR + 1) == 2
    assert capsys.readouterr().err == "dns-history: invalid hour\n"


@pytest.mark.parametrize("problem", ["missing", "corrupt", "schema", "missing_column", "fifo", "no_read",
                                     "writable_directory", "writable_db", "symlink"])
def test_bad_database_never_prints_partial_result_or_raw_error(tmp_path, fixture_db, bucket, problem):
    db = fixture_db
    reason = "database unavailable"
    if problem == "missing":
        db = db.with_name("private-missing")
    elif problem == "corrupt":
        db.write_text("private corrupt marker")
    elif problem in {"schema", "missing_column"}:
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("DROP VIEW queries")
            if problem == "schema":
                conn.execute("CREATE TABLE queries(timestamp, domain, client, reply_type)")
            else:
                conn.execute("CREATE VIEW queries AS SELECT timestamp, domain, client FROM query_storage")
        reason = "unsupported database schema"
    elif problem == "fifo":
        db = db.with_name("private-pipe")
        os.mkfifo(db)
    elif problem == "symlink":
        db = db.with_name("private-link")
        db.symlink_to(fixture_db)
    path = config(tmp_path, db)
    if problem != "writable_directory":
        freeze(fixture_db)
    if problem == "no_read":
        db.chmod(0o000)
    if problem == "writable_db":
        db.chmod(0o600)
    assert_failure(cli("--enable", "--config", path, "--hour", iso(bucket)), reason, code=3)


def test_scan_cap_counts_non_allowlisted_rows_and_returns_no_partial_counts(tmp_path, fixture_db, bucket):
    insert(fixture_db, [(bucket, 1, 1, 4)])
    insert(fixture_db, ((bucket, PRIVATE_DOMAIN, OTHER, None) for _ in range(20_000)))
    path = config(tmp_path, fixture_db)
    freeze(fixture_db)
    assert_failure(cli("--enable", "--config", path, "--hour", iso(bucket)), "row limit exceeded", code=3)


def test_at_scan_cap_with_maximum_allowlists(tmp_path, fixture_db, bucket):
    clients = {f"192.0.2.{i}": f"client-{i}" for i in range(1, 17)}
    domains = {f"target-{i}.test": f"target-{i}" for i in range(1, 17)}
    row = (bucket, list(domains)[-1], list(clients)[-1], 4)
    insert(fixture_db, (row for _ in range(20_000)))
    path = config(tmp_path, fixture_db, clients=clients, domains=domains)
    freeze(fixture_db)
    result = cli("--enable", "--config", path, "--hour", iso(bucket), "--by-domain")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["counts"] == [
        {"client_alias": "client-16", "domain_alias": "target-16", "reply_class": "ip", "count": 20_000},
    ]


def test_query_uses_full_reply_vocabulary(tmp_path, fixture_db, bucket):
    names = ("unknown", "nodata", "nxdomain", "cname", "ip", "domain", "rrname", "servfail",
             "refused", "notimp", "other", "dnssec", "none", "blob")
    insert(fixture_db, ((bucket, 1, 1, code) for code in range(len(names))))
    path = config(tmp_path, fixture_db)
    freeze(fixture_db)
    result = cli("--enable", "--config", path, "--hour", iso(bucket))
    assert result.returncode == 0, result.stderr
    assert [(row["reply_class"], row["count"]) for row in json.loads(result.stdout)["counts"]] == [
        (name, 1) for name in names
    ]


@pytest.mark.parametrize("clock_limit", [False, True])
def test_query_work_budget_returns_no_partial_counts(tmp_path, fixture_db, bucket, capsys, monkeypatch, clock_limit):
    from types import SimpleNamespace

    main = runpy.run_path(str(SCRIPT))["main"]
    insert(fixture_db, ((bucket, 1, 1, 4) for _ in range(4_000)))
    path = config(tmp_path, fixture_db)
    freeze(fixture_db)
    if clock_limit:
        ticks = iter([100, 103])
        monkeypatch.setitem(main.__globals__, "time", SimpleNamespace(monotonic=lambda: next(ticks, 103)))
    else:
        monkeypatch.setitem(main.__globals__, "MAX_PROGRESS_CALLS", 2)
    code = main(["--enable", "--config", str(path), "--hour", iso(bucket)], now=bucket + 2 * HOUR)
    assert code == 3
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "dns-history: query budget exceeded\n"


def test_busy_database_has_fixed_error(tmp_path, fixture_db, bucket):
    path = config(tmp_path, fixture_db)
    with closing(sqlite3.connect(fixture_db)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        freeze(fixture_db)
        assert_failure(cli("--enable", "--config", path, "--hour", iso(bucket)), "database busy", code=3)


def test_existing_wal_size_is_rejected_before_sqlite_open(tmp_path, fixture_db, bucket):
    path = config(tmp_path, fixture_db)
    with fixture_db.with_name(f"{fixture_db.name}-wal").open("wb") as wal:
        wal.truncate(64 * 1024 * 1024 + 1)
    freeze(fixture_db)
    assert_failure(cli("--enable", "--config", path, "--hour", iso(bucket)), "query budget exceeded", code=3)


def test_wal_snapshot_uses_existing_sidecars_without_writing(tmp_path, fixture_db, bucket):
    path = config(tmp_path, fixture_db)
    with closing(sqlite3.connect(fixture_db)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("INSERT INTO query_storage(timestamp, domain, client, reply_type) VALUES (?, 1, 1, 4)",
                       (bucket,))
        writer.commit()
        writer.execute("INSERT INTO query_storage(timestamp, domain, client, reply_type) VALUES (?, 1, 1, 4)",
                       (bucket,))  # uncommitted: not part of the snapshot
        freeze(fixture_db)
        files = set(fixture_db.parent.iterdir())
        assert len(files) == 3
        before = {file: file.read_bytes() for file in files}
        try:
            result = cli("--enable", "--config", path, "--hour", iso(bucket))
            assert result.returncode == 0, result.stderr
            assert json.loads(result.stdout)["counts"] == [{"client_alias": "unit-a", "reply_class": "ip", "count": 1}]
            assert {file: file.read_bytes() for file in fixture_db.parent.iterdir()} == before
        finally:
            fixture_db.parent.chmod(0o700)
            for file in files:
                file.chmod(0o600)
