"""Sync and warehouse freshness, end to end and offline.

The receipts the ingest jobs write (pipelines/dags/sync_receipts.py) go into
raw tables shaped like ClickHouse's own (clusters/lab/data/), the real dbt
models are rendered and built on ClickHouse itself (chdb, in-process), and
lab-mcp's freshness report reads the result with its fixed query - the whole
path, with synthetic records only.

The engine tests need chdb (`--with chdb`, Python 3.11 here: no wheel for
3.13 is cached); without it they are skipped, and say so. The checks above
them need only jinja2.
"""

import ast
import asyncio
import importlib.util
import json
import re
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jinja2 import Environment, StrictUndefined

ROOT = Path(__file__).resolve().parents[3]
DBT = ROOT / "pipelines" / "dbt"
DAGS = ROOT / "pipelines" / "dags"
FRESHNESS = ROOT / "images" / "lab-mcp" / "lab_mcp" / "freshness.py"
ODS = DBT / "models" / "ods"
# Built in this order, each from the ones before it.
MODELS = ("telegram_messages", "telegram_chats", "garmin_records", "ha_states",
          "source_syncs", "source_freshness")
NEW_MODELS = ("source_syncs", "source_freshness")

sys.path.insert(0, str(DAGS))
import sync_receipts as sr  # noqa: E402

try:
    from chdb import session as chdb_session
except ImportError:  # pragma: no cover - depends on the environment
    chdb_session = None

RAW_TABLE = """
CREATE TABLE raw.{name} (
  partition UInt64, offset UInt64, key String, kafka_ts DateTime64(3),
  ingested_at DateTime64(3) DEFAULT now64(3), payload String
) ENGINE = MergeTree PARTITION BY toYYYYMM(kafka_ts) ORDER BY (kafka_ts, offset)
"""


def freshness_constant(name):
    tree = ast.parse(FRESHNESS.read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == name for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError(f"{name} not found in {FRESHNESS.name}")


def render(name, invocation="00000000-0000-4000-8000-000000000000"):
    path = ODS / f"{name}.sql"
    if not path.is_file():
        raise AssertionError(f"model {name} is missing")
    macros = (DBT / "macros" / "snapshot.sql").read_text()
    template = Environment(undefined=StrictUndefined).from_string(macros + "\n" + path.read_text())
    return template.render(
        config=lambda **_: "",
        source=lambda schema, table: f"{schema}.{table}",
        ref=lambda model: f"ods.{model}",
        is_incremental=lambda: False,
        this=f"ods.{name}",
        invocation_id=invocation,
    )


def cron_every(cron):
    minute, hour, *rest = cron.split()
    if not minute.isdigit() or rest != ["*", "*", "*"]:
        raise AssertionError(f"unexpected schedule {cron}")
    if hour == "*":
        return 3600
    if m := re.fullmatch(r"\*/(\d+)", hour):
        return int(m[1]) * 3600
    raise AssertionError(f"unexpected schedule {cron}")


class StaticChecks(unittest.TestCase):
    def test_schedules_match_the_job_files(self):
        schedules = freshness_constant("SCHEDULES")
        for source, file in (("telegram", "telegram.py"), ("garmin", "garmin.py"),
                             ("warehouse", "warehouse.py")):
            with self.subTest(source=source):
                dag_id, cron, every = schedules[source][:3]
                text = (DAGS / file).read_text()
                found = re.search(r'dag_id="' + re.escape(dag_id) + r'".*?schedule="([^"]+)"', text, re.S)
                self.assertIsNotNone(found, f"{dag_id} not in {file}")
                self.assertEqual(found[1], cron)
                self.assertEqual(cron_every(cron), every)

    def test_report_query_is_fixed_and_reads_only_the_freshness_model(self):
        query = freshness_constant("QUERY")
        self.assertIn("FROM ods.source_freshness", query)
        self.assertNotRegex(query, r"(?i)\braw\.|\{|\}|%s|system\.")
        self.assertRegex(query, r"LIMIT \d+\s*$")
        columns = freshness_constant("COLUMNS")
        for column in columns:
            self.assertRegex(query, rf"\b{column}\b")
        self.assertEqual(freshness_constant("NOW_QUERY"), "SELECT toString(now64(3, 'UTC'))")

    def test_raw_reads_are_bounded_by_arrival_windows(self):
        for name in NEW_MODELS:
            sql = render(name)
            for match in re.finditer(r"\braw\.(\w+)", sql):
                with self.subTest(model=name, table=match[1]):
                    self.assertRegex(sql[match.end():match.end() + 200], r"kafka_ts >= ")

    def test_the_receipt_prefilter_matches_what_the_jobs_write(self):
        sql = render("source_syncs")
        sent = []

        class Producer:
            def produce(self, topic, key, value, on_delivery=None):
                sent.append((key.decode(), json.loads(value)))

            def poll(self, _timeout=0):
                return 0

        receipts = sr.Receipts(Producer(), "raw.garmin", "garmin", "r", "x", 1)
        self.assertTrue(receipts.send("", "ok", datetime(2026, 1, 1, tzinfo=timezone.utc), 0))
        [(key, body)] = sent
        # The Kafka key is a column of its own: read before any JSON is parsed.
        prefilter = re.search(r"startsWith\(key, '([^']+)'\)", sql)
        self.assertIsNotNone(prefilter, "no cheap prefilter before the JSON is parsed")
        self.assertTrue(key.startswith(prefilter[1]))
        self.assertIn(f"JSONExtractString(payload, 'endpoint') = '{body['endpoint']}'", sql)
        self.assertIn(f"JSONExtractInt(record, 'receipt') = {body['record']['receipt']}", sql)
        self.assertRegex(sql, r"status in \('ok', 'partial', 'failed'\)")
        self.assertRegex(sql, re.escape(repr(sr.ERROR_KINDS)[1:-1].replace('"', "'")))


def stamp(moment):
    # With its zone: the engine here runs in the machine's own zone, which
    # need not be UTC, and the models must not depend on it.
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def load_report():
    """freshness.py as lab-mcp imports it, with core.ToolError stood in for."""
    package = types.ModuleType("freshness_pkg")
    package.__path__ = [str(FRESHNESS.parent)]
    core = types.ModuleType("freshness_pkg.core")
    core.ToolError = type("ToolError", (Exception,), {})
    sys.modules["freshness_pkg"], sys.modules["freshness_pkg.core"] = package, core
    spec = importlib.util.spec_from_file_location("freshness_pkg.freshness", FRESHNESS)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, core.ToolError


@unittest.skipIf(chdb_session is None, "chdb is not installed: run with --with chdb (see pipelines/freshness.md)")
class Native(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(prefix="freshness-")
        self.db = chdb_session.Session(self.dir.name)
        self.db.query("SET date_time_input_format = 'best_effort'")
        self.db.query("CREATE DATABASE raw")
        self.db.query("CREATE DATABASE ods")
        for name in ("telegram", "garmin", "homeassistant"):
            self.db.query(RAW_TABLE.format(name=name))
        self.offset = 0
        self.now = datetime.now(timezone.utc)

    def tearDown(self):
        self.db.close()
        self.dir.cleanup()

    def json(self, sql):
        return json.loads(self.db.query(sql, "JSONCompact").bytes())

    def insert(self, table, payload, kafka_ts, ingested_at=None, key="", partition=0):
        # Offsets count up in the order rows are inserted: the order they arrived in.
        self.offset += 1
        row = {"partition": partition, "offset": self.offset, "key": key, "kafka_ts": stamp(kafka_ts),
               "ingested_at": stamp(ingested_at or kafka_ts), "payload": payload}
        self.db.query(f"INSERT INTO raw.{table} FORMAT JSONEachRow " + json.dumps(row))

    def record(self, source, endpoint, rid, record, extracted, run_id="synthetic-run"):
        # The envelope and key every job's _Raw.send writes.
        payload = json.dumps({"source": source, "endpoint": endpoint, "extracted_at": extracted.isoformat(),
                              "run_id": run_id, "id": rid, "record": record, "sensitive": False,
                              "sensitive_kinds": [], "sensitive_fingerprints": []}, ensure_ascii=False)
        self.insert(source, payload, extracted, key=f"{endpoint}:{rid}")

    def receipt(self, source, run, account, status, finished, *, attempt=1, records=1, error=None,
                ingested=None, started=None, partition=0):
        body = sr.receipt(source, f"scheduled__{run.isoformat()}", run.isoformat(), account, attempt,
                          status, started or run, finished, records, error)
        self.insert(source, json.dumps(body, ensure_ascii=False), finished, ingested or finished,
                    key=f"sync:{body['id']}", partition=partition)
        return body

    def insert_body(self, table, body, key=None, at=None):
        # A receipt as given, however wrong: what reaches raw is not up to the job.
        at = at or self.now - timedelta(minutes=10)
        self.insert(table, json.dumps(body, ensure_ascii=False), at, key=key or f"sync:{body.get('id')}")

    def build(self):
        for name in MODELS:
            self.db.query(f"DROP TABLE IF EXISTS ods.{name}")
            self.db.query(f"CREATE TABLE ods.{name} ENGINE = MergeTree ORDER BY tuple() AS {render(name)}")

    def freshness(self):
        result = self.json("SELECT * FROM ods.source_freshness ORDER BY source, account")
        names = [c["name"] for c in result["meta"]]
        return {(row[0], row[1]): dict(zip(names, row)) for row in result["data"]}

    def report(self, source=""):
        module, tool_error = load_report()

        async def clickhouse(sql):
            try:
                return json.loads(self.db.query(sql, "JSONCompact").bytes())
            except Exception as e:  # what lab-mcp's _clickhouse turns a refusal into
                raise tool_error(f"ClickHouse refused the query: {e}") from None

        return asyncio.run(module.report(clickhouse, source))

    def scenario(self):
        now, h, d = self.now, timedelta(hours=1), timedelta(days=1)
        old, prev, last = now - 3 * d, now - 2 * h, now - h
        ended = telegram_session_ended()
        for account in ("main", "work", "spare", "quiet"):
            self.receipt("telegram", old, account, "ok", old + timedelta(minutes=5))
        for account, status, error in (("main", "ok", None), ("work", "failed", ended), ("quiet", "ok", None)):
            self.receipt("telegram", prev, account, status, prev + timedelta(minutes=5), error=error)
        self.receipt("telegram", last, "main", "ok", last + timedelta(minutes=5), records=4)
        self.receipt("telegram", last, "main", "ok", last + timedelta(minutes=5), records=4)  # redelivered
        self.receipt("telegram", last, "work", "failed", last + timedelta(minutes=4), error=ended)
        self.receipt("telegram", last, "quiet", "partial", last + timedelta(minutes=5))
        # The task failed for work's sake, so its retry read every account again.
        self.receipt("telegram", last, "main", "ok", last + timedelta(minutes=7), attempt=2, records=4)
        self.receipt("telegram", last, "quiet", "partial", last + timedelta(minutes=8), attempt=2)
        self.receipt("telegram", last, "work", "failed", last + timedelta(minutes=9), attempt=2, error=ended)
        # An old receipt delivered late must not pass for the newest.
        self.receipt("telegram", old, "work", "ok", old + timedelta(minutes=5), ingested=now - timedelta(minutes=10))
        for account, sent, extracted in (("main", last - timedelta(minutes=10), last),
                                         ("main", now + 2 * h, last),  # dated ahead of the clock
                                         ("work", old, old), ("spare", old, old),
                                         ("quiet", now - 10 * d, now - 10 * d)):
            self.record("telegram", "messages", f"{account}:{sent.timestamp()}",
                        {"account": account, "chat_id": 1, "id": 1, "date": sent.isoformat()}, extracted)
        for account, listed in (("main", last), ("work", old), ("spare", old), ("quiet", last)):
            self.record("telegram", "chats", f"{account}:1", {"account": account, "id": 1}, listed)
        garmin_run, earlier_run = now - timedelta(minutes=35), now - 6 * h - timedelta(minutes=35)
        self.receipt("garmin", earlier_run, "", "ok", now - 6 * h)
        self.record("garmin", "daily/summary", now.date().isoformat(), {"steps": 1}, earlier_run)
        # Nothing new since, and the job's clock an hour ahead: its receipt
        # says it finished later than it arrived.
        self.receipt("garmin", garmin_run, "", "ok", now + h, records=0, ingested=now - timedelta(minutes=5))
        # Not a receipt this version knows, and not a status at all: neither counts.
        bogus = json.loads(json.dumps(sr.receipt("garmin", "r", "x", "", 1, "ok", now, now, 0)))
        bogus["record"]["status"] = "done"
        self.insert("garmin", json.dumps(bogus), now, key="sync:r/-/1")
        bogus["record"].update(status="ok", receipt=2)
        bogus["id"] = "r/-/2"
        self.insert("garmin", json.dumps(bogus), now, key="sync:r/-/2")
        changed = now - timedelta(minutes=3)
        self.insert("homeassistant", json.dumps({"entity_id": "sensor.synthetic_temperature", "state": "21.5",
                                                 "attributes": {}, "last_changed": changed.isoformat(),
                                                 "last_updated": changed.isoformat()}), changed,
                    key="sensor.synthetic_temperature")

    def assertNear(self, value, expected, slack=timedelta(seconds=5)):
        self.assertIsNotNone(value)
        moment = datetime.fromisoformat(str(value).replace(" ", "T")).replace(tzinfo=timezone.utc)
        self.assertLessEqual(abs(moment - expected), slack, f"{value} is not {expected}")

    def test_models_hold_sync_and_build_evidence_apart_from_the_data(self):
        self.scenario()
        self.build()
        syncs = self.json("SELECT count(), uniqExact(attempt_key) FROM ods.source_syncs")["data"][0]
        self.assertEqual([int(v) for v in syncs], [15, 15])  # duplicates once, bogus ones not at all
        rows = self.freshness()
        self.assertEqual(sorted(rows), [("garmin", ""), ("homeassistant", ""), ("telegram", "main"),
                                        ("telegram", "quiet"), ("telegram", "spare"), ("telegram", "work"),
                                        ("warehouse", "")])
        h = timedelta(hours=1)
        main, work = rows[("telegram", "main")], rows[("telegram", "work")]
        self.assertEqual((main["last_status"], int(main["in_latest_run"]), int(main["failures_since_success"]),
                          int(main["order_uncertain"]), int(main["conflicts_7d"])), ("ok", 1, 0, 0, 0))
        self.assertNear(main["last_success_at"], self.now - h + timedelta(minutes=7))
        self.assertEqual(int(main["future_events"]), 1)
        self.assertEqual((work["last_status"], work["last_error_kind"], int(work["failures_since_success"])),
                         ("failed", "auth", 3))
        self.assertNear(work["last_success_at"], self.now - timedelta(days=3) + timedelta(minutes=5))
        self.assertNear(work["last_attempt_at"], self.now - h + timedelta(minutes=9))
        self.assertEqual(int(rows[("telegram", "spare")]["in_latest_run"]), 0)
        quiet = rows[("telegram", "quiet")]
        self.assertEqual(quiet["last_status"], "partial")
        # Its newest message was read ten days ago: outside the seven days of data read.
        self.assertIsNone(quiet["data_event_at"])
        self.assertNear(quiet["listed_at"], self.now - h)
        garmin = rows[("garmin", "")]
        self.assertNear(garmin["last_success_at"], self.now - timedelta(minutes=5))
        self.assertGreaterEqual(int(garmin["clock_ahead_s"]), 3500)
        # The data's own extraction, not the newer receipt's.
        self.assertNear(garmin["data_extracted_at"], self.now - timedelta(hours=6, minutes=35))
        self.assertEqual(int(garmin["attempts_7d"]), 2)
        ha = rows[("homeassistant", "")]
        self.assertIsNone(ha["last_attempt_at"])
        for column in ("raw_arrived_at", "model_ingested_at", "data_event_at"):
            self.assertNear(ha[column], self.now - timedelta(minutes=3))
        built = rows[("warehouse", "")]
        self.assertNear(built["built_at"], self.now, slack=timedelta(minutes=1))
        self.assertEqual(built["build_id"], "00000000-0000-4000-8000-000000000000")
        self.assertEqual(len({r["built_at"] for r in rows.values()}), 1)
        # Receipts are source_syncs' alone: the general Garmin model keeps to the data.
        inventory = self.json("SELECT endpoint, count() FROM ods.garmin_records GROUP BY endpoint ORDER BY 1")
        self.assertEqual([[e, int(n)] for e, n in inventory["data"]], [["daily/summary", 1]])

    def test_report_reads_the_built_evidence(self):
        self.scenario()
        self.build()
        text = self.report()
        self.assertIn("warehouse: OK", text)
        self.assertRegex(text, r"telegram/main: sync OK")
        # The newest try failed: FAILING, with the old success as its own line.
        self.assertRegex(text, r"telegram/work: sync FAILING")
        self.assertIn("auth", text)
        self.assertRegex(block(text, "telegram/work"), r"last observed complete success .*: STALE")
        # No receipt from the newest observed try: not known why, so not judged.
        self.assertRegex(text, r"telegram/spare: sync UNKNOWN")
        self.assertIn("no receipt from the newest observed try", text)
        self.assertRegex(text, r"telegram/quiet: sync PARTIAL")
        self.assertRegex(text, r"garmin: sync OK")
        self.assertIn("clock", text)
        self.assertRegex(text, r"homeassistant: raw arrival OK, ODS arrival OK")
        self.assertIn("dated in the future", text)
        only = self.report("garmin")
        self.assertIn("garmin: sync OK", only)
        self.assertNotIn("telegram/", only)

    def test_nothing_ingested_yet_is_unknown_not_ok(self):
        self.build()
        rows = self.freshness()
        self.assertEqual(sorted(rows), [("warehouse", "")])
        text = self.report()
        self.assertIn("warehouse: OK", text)
        for source in ("telegram", "garmin", "homeassistant"):
            self.assertRegex(text, rf"{source}: UNKNOWN")
        self.assertNotRegex(text, r"(telegram|garmin|homeassistant)[^\n]*: (sync|arrival) OK")

    def test_before_the_first_build_everything_is_unknown(self):
        self.scenario()
        text = self.report()
        self.assertIn("UNKNOWN", text)
        self.assertNotIn("OK", text)

    def test_the_newest_try_leads_whatever_the_last_success(self):
        # Every account worked 73 minutes ago; then the newest run said this.
        now, h = self.now, timedelta(hours=1)
        before, newest = now - 78 * timedelta(minutes=1), now - 18 * timedelta(minutes=1)
        for account in ("healthy", "failed", "partial", "stopped", "zero"):
            self.receipt("telegram", before, account, "ok", before + timedelta(minutes=5))
        for account, status, records, error in (("healthy", "ok", 3, None),
                                                ("failed", "failed", 0, TimeoutError()),
                                                ("partial", "partial", 2, None), ("initial", "partial", 2, None),
                                                ("zero", "ok", 0, None)):
            self.receipt("telegram", newest, account, status, newest + timedelta(minutes=5), records=records,
                         error=error)
        # healthy's newest message is three days old: idle, not stale.
        self.record("telegram", "messages", "healthy:1",
                    {"account": "healthy", "chat_id": 1, "id": 1, "date": (now - 3 * 24 * h).isoformat()},
                    now - timedelta(minutes=13))
        self.build()
        text = self.report("telegram")
        expected = {"healthy": "OK", "failed": "FAILING", "partial": "PARTIAL", "stopped": "UNKNOWN",
                    "initial": "PARTIAL", "zero": "OK"}
        for account, health in expected.items():
            with self.subTest(account=account):
                self.assertTrue(block(text, f"telegram/{account}").startswith(
                    f"telegram/{account}: sync {health}, warehouse OK"), text)
        for account in ("failed", "partial", "stopped"):
            self.assertRegex(block(text, f"telegram/{account}"), r"last observed complete success .*\(1h 1\dm ago\)")
        self.assertRegex(block(text, "telegram/healthy"),
                         r"last observed complete success .*\(13m ago\), 3 records: OK")
        self.assertIn("idle - no new events for 3d", block(text, "telegram/healthy"))
        self.assertIn("failed (timeout)", block(text, "telegram/failed"))
        self.assertIn("not known which", block(text, "telegram/stopped"))
        self.assertIn("no complete success observed in the last 35 days", block(text, "telegram/initial"))
        self.assertRegex(block(text, "telegram/zero"), r"0 records: OK")
        self.assertNotRegex(block(text, "telegram/zero"), r"sync (FAILING|UNKNOWN)")

    def test_receipts_that_disagree_with_themselves_are_never_a_success(self):
        now, m = self.now, timedelta(minutes=1)
        run = now - 60 * m
        good = sr.receipt("telegram", "scheduled__x", "x", "bad", 1, "ok", run, now - 30 * m, 0)
        wrong = []
        body = json.loads(json.dumps(good))
        body["source"] = "garmin"  # another source's receipt on this topic
        wrong.append((body, None))
        wrong.append((json.loads(json.dumps(good)), "sync:scheduled__y/bad/1"))  # key is not the id
        body = json.loads(json.dumps(good))
        body["id"] = "scheduled__y/bad/1"  # id is not this run's
        wrong.append((body, None))
        for field in ("account", "try", "started_at", "finished_at", "records", "status", "receipt"):
            body = json.loads(json.dumps(good))
            del body["record"][field]
            wrong.append((body, None))
        body = json.loads(json.dumps(good))
        del body["run_id"]
        wrong.append((body, None))
        body = json.loads(json.dumps(good))
        body["record"]["records"] = "0"  # a count as text is not a count
        wrong.append((body, None))
        body = json.loads(json.dumps(good))
        body["record"]["finished_at"] = "soon"
        wrong.append((body, None))
        wrong.append((sr.receipt("telegram", "scheduled__x", "x", "bad", None, "ok", run, now - 30 * m, 0), None))
        wrong.append((sr.receipt("telegram", "scheduled__x", "x", "", 1, "ok", run, now - 30 * m, 0), None))
        for body, key in wrong:
            self.insert_body("telegram", body, key)
        self.insert_body("garmin", sr.receipt("garmin", "scheduled__x", "x", "main", 1, "ok", run, now - 30 * m, 0))
        # Two copies of one try that disagree: neither is believed.
        self.receipt("telegram", run, "conflict", "ok", now - 30 * m, records=0)
        self.receipt("telegram", run, "conflict", "failed", now - 30 * m, records=0, error=TimeoutError())
        # A retry on a worker whose clock is 14 minutes slow: it still comes after try 1.
        self.receipt("telegram", run, "retry", "ok", now - 30 * m)
        self.receipt("telegram", run, "retry", "failed", now - 32 * m, attempt=2, started=run - 14 * m,
                     error=TimeoutError(), ingested=now - 18 * m)
        self.build()
        accounts = self.json("SELECT DISTINCT source, account FROM ods.source_syncs ORDER BY 1, 2")["data"]
        self.assertEqual(accounts, [["telegram", "conflict"], ["telegram", "retry"]])
        rows = self.freshness()
        self.assertNotIn(("telegram", "bad"), rows)
        self.assertNotIn(("telegram", ""), rows)
        conflict, retry = rows[("telegram", "conflict")], rows[("telegram", "retry")]
        self.assertEqual((conflict["last_status"], int(conflict["conflicts_7d"])), ("conflict", 1))
        self.assertIsNone(conflict["last_success_at"])
        self.assertEqual((retry["last_status"], int(retry["failures_since_success"])), ("failed", 1))
        text = self.report("telegram")
        self.assertTrue(block(text, "telegram/conflict").startswith("telegram/conflict: sync UNKNOWN"))
        self.assertIn("receipts disagree", block(text, "telegram/conflict"))
        self.assertTrue(block(text, "telegram/retry").startswith("telegram/retry: sync FAILING"))
        self.assertNotIn("telegram/bad", text)

    def test_runs_whose_order_clock_and_arrival_dispute_are_unknown(self):
        now, m = self.now, timedelta(minutes=1)
        earlier, later, long_ago = now - 80 * m, now - 25 * m, now - 4 * 60 * m
        # Arrival order says the earlier run's failure came last; its clock says
        # it ended three minutes before the later run's success. Which run is
        # the source's newest is then not known, so no account is judged.
        self.receipt("telegram", later, "order", "ok", now - 20 * m)
        self.receipt("telegram", later, "late", "ok", now - 21 * m)
        self.receipt("telegram", earlier, "order", "failed", now - 23 * m, error=TimeoutError())
        # Hours older by its clock: a receipt delivered late, not the newest.
        self.receipt("telegram", long_ago, "late", "failed", long_ago + 10 * m, error=TimeoutError(),
                     ingested=now - 5 * m)
        self.build()
        rows = self.freshness()
        for account in ("order", "late"):
            self.assertEqual(int(rows[("telegram", account)]["order_uncertain"]), 1, account)
        text = self.report("telegram")
        for account in ("order", "late"):
            self.assertTrue(block(text, f"telegram/{account}").startswith(f"telegram/{account}: sync UNKNOWN"))
            self.assertIn("which try came last is not certain", block(text, f"telegram/{account}"))

    def test_an_old_receipt_delivered_late_does_not_replace_the_newer_run(self):
        now, m = self.now, timedelta(minutes=1)
        later, long_ago = now - 25 * m, now - 4 * 60 * m
        self.receipt("telegram", later, "late", "ok", now - 21 * m)
        self.receipt("telegram", long_ago, "late", "failed", long_ago + 10 * m, error=TimeoutError(),
                     ingested=now - 5 * m)
        self.build()
        late = self.freshness()[("telegram", "late")]
        self.assertEqual((late["last_status"], int(late["order_uncertain"]), int(late["in_latest_run"])),
                         ("ok", 0, 1))
        self.assertTrue(block(self.report("telegram"), "telegram/late").startswith("telegram/late: sync OK"))

    def test_every_account_is_judged_by_the_newest_observed_try_of_the_newest_run(self):
        # One task try reads every account, so a retry that sent a receipt
        # for one account and none for another leaves that other unknown,
        # whatever its earlier try or run said.
        now, m = self.now, timedelta(minutes=1)
        first, second = now - 80 * m, now - 20 * m
        for account in ("primary", "secondary"):
            self.receipt("telegram", first, account, "ok", first + 5 * m)
        self.receipt("telegram", second, "primary", "ok", second + 3 * m, records=2)
        self.receipt("telegram", second, "secondary", "failed", second + 4 * m, error=TimeoutError())
        self.receipt("telegram", second, "secondary", "ok", second + 12 * m, attempt=2)
        self.build()
        rows = self.freshness()
        primary, secondary = rows[("telegram", "primary")], rows[("telegram", "secondary")]
        self.assertEqual((int(primary["in_latest_run"]), int(secondary["in_latest_run"])), (0, 1))
        self.assertEqual((secondary["last_status"], int(secondary["order_uncertain"])), ("ok", 0))
        self.assertNear(primary["last_success_at"], second + 3 * m)  # its history is kept apart
        text = self.report("telegram")
        main = block(text, "telegram/primary")
        self.assertTrue(main.startswith("telegram/primary: sync UNKNOWN"), main)
        self.assertIn("no receipt from the newest observed try", main)
        self.assertRegex(main, r"last observed complete success .*, 2 records: OK")
        self.assertTrue(block(text, "telegram/secondary").startswith("telegram/secondary: sync OK"))
        # Its own receipt from that try is what leads, once there is one.
        self.receipt("telegram", second, "primary", "failed", second + 11 * m, attempt=2, error=TimeoutError())
        self.build()
        primary = self.freshness()[("telegram", "primary")]
        self.assertEqual((int(primary["in_latest_run"]), primary["last_status"]), (1, "failed"))
        self.assertTrue(block(self.report("telegram"), "telegram/primary").startswith("telegram/primary: sync FAILING"))

    def order_flag(self, gap, *, disjoint=False, partitions=(0, 0)):
        """Two runs; the one that ended `gap` seconds earlier by its clock arrived last."""
        self.tearDown()
        self.setUp()
        newer = self.now - timedelta(minutes=20)
        older_account = "older" if disjoint else "newer"
        older_end = newer - timedelta(seconds=gap)
        self.receipt("telegram", newer - timedelta(minutes=10), "newer", "ok", newer, partition=partitions[0])
        # The older run started before it ended, however wide the gap.
        self.receipt("telegram", min(newer - timedelta(minutes=50), older_end - timedelta(minutes=10)),
                     older_account, "ok", older_end, partition=partitions[1])
        self.build()
        rows = self.freshness()
        return {account: int(row["order_uncertain"]) for (_, account), row in rows.items() if _ == "telegram"}

    def test_a_disputed_order_is_at_most_thirty_minutes_inclusive(self):
        flags = [self.order_flag(gap)["newer"] for gap in (1799, 1800, 1800.001, 1801)]
        self.assertEqual(flags, [1, 1, 0, 0])

    def test_the_order_is_disputed_for_the_whole_source_even_across_disjoint_accounts(self):
        # Each account sent one receipt, in a different run: five minutes
        # apart by the clocks, the other way round by arrival.
        self.assertEqual(self.order_flag(300, disjoint=True), {"newer": 1, "older": 1})
        text = self.report("telegram")
        for account in ("newer", "older"):
            self.assertTrue(block(text, f"telegram/{account}").startswith(f"telegram/{account}: sync UNKNOWN"))
        # Arrival agreeing with the clocks: the newest run is known, and the
        # account without a receipt there is the one not judged.
        self.tearDown()
        self.setUp()
        newer = self.now - timedelta(minutes=20)
        self.receipt("telegram", newer - timedelta(minutes=15), "older", "ok", newer - timedelta(minutes=5))
        self.receipt("telegram", newer - timedelta(minutes=10), "newer", "ok", newer)
        self.build()
        text = self.report("telegram")
        self.assertTrue(block(text, "telegram/newer").startswith("telegram/newer: sync OK"))
        self.assertTrue(block(text, "telegram/older").startswith("telegram/older: sync UNKNOWN"))
        self.assertIn("no receipt from the newest observed try", block(text, "telegram/older"))

    def test_offsets_in_different_partitions_do_not_order_runs(self):
        # The newer run's receipt sits in another partition: its offset says
        # nothing about the older one's, so within the band the order is in doubt.
        self.assertEqual(self.order_flag(300, disjoint=True, partitions=(1, 0)), {"newer": 1, "older": 1})
        self.assertEqual(self.order_flag(300, partitions=(1, 0))["newer"], 1)
        # Outside the band the clocks decide, partitions or not.
        self.assertEqual(self.order_flag(7200, disjoint=True, partitions=(1, 0)), {"newer": 0, "older": 0})

    def test_receipts_must_carry_every_field_with_its_type_and_their_full_count(self):
        now, m = self.now, timedelta(minutes=1)
        run = now - 30 * m
        run_id = f"scheduled__{run.isoformat()}"

        def body(account, status="ok", attempt=1, **record):
            error = TimeoutError() if status == "failed" else None
            made = json.loads(json.dumps(sr.receipt("telegram", run_id, run.isoformat(), account, 1, status, run,
                                                    now - 25 * m, 0, error)))
            made["id"] = f"{run_id}/{account}/{attempt}"
            made["record"]["try"] = attempt
            for field, value in record.items():
                if value is KeyError:
                    del made["record"][field]
                else:
                    made["record"][field] = value
            return made

        cases = {
            "kindless": body("kindless", "failed", error_kind=KeyError),
            "kindnumber": body("kindnumber", "failed", error_kind=1),
            "kindunknown": body("kindunknown", "failed", error_kind="boom"),
            "failed": body("failed", "failed"),
            "nullkind": body("nullkind"),
            "nokind": body("nokind", error_kind=KeyError),
            "kindonok": body("kindonok", error_kind="timeout"),
            "zero": body("zero", records=0),
            "wide": body("wide", records=2**32),
            "widest": body("widest", records=2**64 - 1),
            "beyond": body("beyond", records=2**64),
            "negative": body("negative", records=-1),
            "fraction": body("fraction", records=1.0),
            "widetry": body("widetry", attempt=2**32),
        }
        for made in cases.values():
            self.insert_body("telegram", made, at=now - 25 * m)
        self.build()
        kept = self.json("SELECT account, status, error_kind, toString(records) FROM ods.source_syncs ORDER BY 1")
        # A kind off the fixed list is still a string on a failure: `other`.
        self.assertEqual(kept["data"], [["failed", "failed", "timeout", "0"],
                                        ["kindunknown", "failed", "other", "0"], ["nullkind", "ok", None, "0"],
                                        ["wide", "ok", None, "4294967296"],
                                        ["widest", "ok", None, "18446744073709551615"], ["zero", "ok", None, "0"]])
        rows = self.freshness()
        self.assertEqual(int(rows[("telegram", "widest")]["last_success_records"]), 2**64 - 1)
        self.assertEqual(int(rows[("telegram", "wide")]["last_success_records"]), 2**32)
        text = self.report("telegram")
        self.assertRegex(block(text, "telegram/widest"), r"18446744073709551615 records: OK")
        self.assertRegex(block(text, "telegram/wide"), r"4294967296 records: OK")
        self.assertTrue(block(text, "telegram/failed").startswith("telegram/failed: sync FAILING"))

    def test_homeassistant_raw_and_ods_arrivals_are_told_apart(self):
        now = self.now
        # Arrives now with a state eight days old: in ods.ha_states, outside the event window read.
        old = now - timedelta(days=8)
        self.insert("homeassistant", json.dumps({"entity_id": "sensor.synthetic_late", "state": "1",
                                                 "attributes": {}, "last_changed": old.isoformat(),
                                                 "last_updated": old.isoformat()}), now - timedelta(minutes=2),
                    key="sensor.synthetic_late")
        # A fresh arrival ods.ha_states does not take (no entity).
        self.insert("homeassistant", json.dumps({"state": "1"}), now - timedelta(minutes=1), key="")
        self.build()
        taken = self.json("SELECT count() FROM ods.ha_states")["data"][0][0]
        self.assertEqual(int(taken), 1)
        ha = self.freshness()[("homeassistant", "")]
        self.assertNear(ha["raw_arrived_at"], now - timedelta(minutes=1))
        self.assertIsNone(ha["model_ingested_at"])
        text = self.report("homeassistant")
        self.assertTrue(block(text, "homeassistant").startswith(
            "homeassistant: raw arrival OK, ODS arrival UNKNOWN, warehouse OK"), text)
        self.assertIn("a state dated earlier that arrived later is not seen", text)

    def test_history_outside_the_windows_is_neither_read_nor_reported(self):
        ancient = self.now - timedelta(days=200)
        self.record("telegram", "messages", "ancient:1",
                    {"account": "ancient", "chat_id": 1, "id": 1, "date": ancient.isoformat()}, ancient)
        self.record("telegram", "chats", "ancient:1", {"account": "ancient", "id": 1}, ancient)
        self.receipt("telegram", ancient, "ancient", "ok", ancient + timedelta(minutes=5))
        self.record("garmin", "daily/summary", "2026-01-01", {"steps": 1}, ancient)
        self.insert("homeassistant", json.dumps({"entity_id": "sensor.synthetic_old", "state": "1",
                                                 "attributes": {}, "last_changed": ancient.isoformat(),
                                                 "last_updated": ancient.isoformat()}), ancient,
                    key="sensor.synthetic_old")
        self.build()
        self.assertEqual(sorted(self.freshness()), [("warehouse", "")])
        sql = render("source_freshness")
        plan = "\n".join(r[0] for r in self.json(f"EXPLAIN indexes = 1 {sql}")["data"])
        for table in ("raw.telegram", "raw.garmin", "raw.homeassistant"):
            with self.subTest(table=table):
                self.assertRegex(plan, rf"ReadFromMergeTree \({re.escape(table)}\)")
        # The raw tables are read through their time order, never whole.
        self.assertNotIn("ods.telegram_messages", plan)
        self.assertNotIn("ods.garmin_records", plan)
        self.assertRegex(plan, r"PrimaryKey[\s\S]*?Keys:[\s\S]*?kafka_ts")


def block(text, name):
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith(f"{name}:")), None)
    if start is None:
        raise AssertionError(f"no line for {name} in:\n{text}")
    end = next((i for i in range(start + 1, len(lines)) if not lines[i].startswith(" ")), len(lines))
    return "\n".join(lines[start:end])


def telegram_session_ended():
    error = type("SessionEnded", (RuntimeError,), {})("synthetic session text")
    return error


if __name__ == "__main__":
    unittest.main()
