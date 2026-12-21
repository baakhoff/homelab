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

    def insert(self, table, payload, kafka_ts, ingested_at=None, key=""):
        self.offset += 1
        row = {"partition": 0, "offset": self.offset, "key": key, "kafka_ts": stamp(kafka_ts),
               "ingested_at": stamp(ingested_at or kafka_ts), "payload": payload}
        self.db.query(f"INSERT INTO raw.{table} FORMAT JSONEachRow " + json.dumps(row))

    def record(self, source, endpoint, rid, record, extracted, run_id="synthetic-run"):
        # The envelope and key every job's _Raw.send writes.
        payload = json.dumps({"source": source, "endpoint": endpoint, "extracted_at": extracted.isoformat(),
                              "run_id": run_id, "id": rid, "record": record, "sensitive": False,
                              "sensitive_kinds": [], "sensitive_fingerprints": []}, ensure_ascii=False)
        self.insert(source, payload, extracted, key=f"{endpoint}:{rid}")

    def receipt(self, source, run, account, status, finished, *, attempt=1, records=1, error=None,
                ingested=None):
        body = sr.receipt(source, f"scheduled__{run.isoformat()}", run.isoformat(), account, attempt,
                          status, run, finished, records, error)
        self.insert(source, json.dumps(body, ensure_ascii=False), finished, ingested or finished,
                    key=f"sync:{body['id']}")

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
        self.receipt("telegram", last, "work", "failed", last + timedelta(minutes=9), attempt=2, error=ended)
        self.receipt("telegram", last, "quiet", "partial", last + timedelta(minutes=5))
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
        self.assertEqual([int(v) for v in syncs], [13, 13])  # duplicates once, bogus ones not at all
        rows = self.freshness()
        self.assertEqual(sorted(rows), [("garmin", ""), ("homeassistant", ""), ("telegram", "main"),
                                        ("telegram", "quiet"), ("telegram", "spare"), ("telegram", "work"),
                                        ("warehouse", "")])
        h = timedelta(hours=1)
        main, work = rows[("telegram", "main")], rows[("telegram", "work")]
        self.assertEqual((main["last_status"], int(main["in_latest_run"]), int(main["failures_since_success"])),
                         ("ok", 1, 0))
        self.assertNear(main["last_success_at"], self.now - h + timedelta(minutes=5))
        self.assertEqual(int(main["future_events"]), 1)
        self.assertEqual((work["last_status"], work["last_error_kind"], int(work["failures_since_success"])),
                         ("failed", "auth", 3))
        self.assertNear(work["last_success_at"], self.now - timedelta(days=3) + timedelta(minutes=5))
        self.assertNear(work["last_attempt_at"], self.now - h + timedelta(minutes=9))
        self.assertEqual(int(rows[("telegram", "spare")]["in_latest_run"]), 0)
        quiet = rows[("telegram", "quiet")]
        self.assertEqual(quiet["last_status"], "partial")
        self.assertNear(quiet["data_event_at"], self.now - timedelta(days=10))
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

    def test_report_reads_the_built_evidence(self):
        self.scenario()
        self.build()
        text = self.report()
        self.assertIn("warehouse: OK", text)
        self.assertRegex(text, r"telegram/main: sync OK")
        self.assertRegex(text, r"telegram/work: sync STALE")
        self.assertIn("auth", text)
        self.assertRegex(text, r"telegram/spare: sync STALE")
        self.assertIn("not in the newest run", text)
        self.assertRegex(text, r"telegram/quiet: sync OK")
        self.assertIn("idle", text)
        self.assertRegex(text, r"garmin: sync OK")
        self.assertIn("clock", text)
        self.assertRegex(text, r"homeassistant: arrival OK")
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


def telegram_session_ended():
    error = type("SessionEnded", (RuntimeError,), {})("synthetic session text")
    return error


if __name__ == "__main__":
    unittest.main()
