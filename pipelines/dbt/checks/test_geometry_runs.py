"""Exercise the rendered projection on synthetic ods.logs rows, without a server."""

import json
from pathlib import Path
import re
import sqlite3
import unittest

from jinja2 import Environment, StrictUndefined


MODEL = Path(__file__).resolve().parents[1] / "models" / "ods" / "geometry_runs.sql"
OPERATIONS = (
    "geometry_inspect", "geometry_measure", "geometry_clearance", "geometry_collision",
    "geometry_assembly", "geometry_thickness", "geometry_printability", "geometry_compare",
    "geometry_reference", "cad_evaluate", "cad_import", "cad_inspect", "cad_parameters",
    "cad_section", "cad_export", "blender_build", "blender_inspect", "blender_render",
    "blender_multiview", "blender_turntable", "blender_export",
)
CONTROLS = ("geometry_submit", "geometry_status", "geometry_result", "geometry_cancel")
COLUMNS = {
    "run_id", "ts", "tool", "ok", "duration_ms", "ingested_at", "operation", "job_ref",
    "state", "failure_kind", "params_bytes", "input_files", "input_bytes", "request_bytes",
    "worker_requests", "worker_status", "worker_error", "report_bytes", "output_files",
    "output_bytes", "saved_files", "reused_files",
}


def json_field(text, key):
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value.get(key) if isinstance(value, dict) else None


def json_string(text, key):
    value = json_field(text, key)
    return value if isinstance(value, str) else ""


def json_raw(text, key):
    value = json_field(text, key)
    return json.dumps(value, separators=(",", ":")) if value is not None else ""


class GeometryRuns(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.execute("create table logs(ts, namespace, container, body, ingested_at)")
        # SQLite handles the real CTE, filter, projection, window and replay SQL.
        # Shim only the ClickHouse scalar functions used by the projection.
        self.db.create_function("JSONExtractString", 2, json_string)
        self.db.create_function("JSONExtractRaw", 2, json_raw)
        self.db.create_function("match", 2, lambda value, pattern: bool(re.search(pattern, value)))
        self.db.create_function("toUInt64OrNull", 1, lambda value: self.uint(value, 64))
        self.db.create_function("toUInt16OrNull", 1, lambda value: self.uint(value, 16))

    @staticmethod
    def uint(value, bits):
        if value is None:
            return None
        try:
            number = int(value)
        except ValueError:
            return None
        return number if 0 <= number < 2 ** bits else None

    def log(self, run_id, *, ts=10, ingested_at=100, namespace="lab-mcp", container="lab-mcp",
            tool="geometry_inspect", **fields):
        body = dict(event="lab-mcp", tool=tool, ok=True, ms=0, run={"run_id": run_id})
        body.update(fields)
        self.db.execute("insert into logs values (?, ?, ?, ?, ?)",
                        (ts, namespace, container, json.dumps(body), ingested_at))

    def projection(self, incremental=False):
        self.assertTrue(MODEL.is_file(), "ods.geometry_runs projection is missing")
        template = Environment(undefined=StrictUndefined).from_string(MODEL.read_text())
        return template.render(
            config=lambda **_: "", ref=lambda name: name,
            is_incremental=lambda: incremental, this="geometry_runs",
        )

    def rows(self):
        return [dict(row) for row in self.db.execute(self.projection())]

    def test_only_registered_geometry_tools_from_lab_mcp(self):
        tools = OPERATIONS + CONTROLS
        for index, tool in enumerate(tools):
            self.log(f"{index:016x}", tool=tool)
        self.log("a000000000000001", tool="geometry_other")
        self.log("a000000000000002", tool="sculta_eval")
        self.log("a000000000000003", namespace="other")
        self.log("a000000000000004", container="other")
        self.log("a000000000000005", event="other")
        self.db.execute("insert into logs values (10, 'lab-mcp', 'lab-mcp', '{', 100)")
        self.assertCountEqual([row["tool"] for row in self.rows()], tools)

    def test_projects_only_typed_operational_columns(self):
        run = dict(
            run_id="1" * 16, operation="cad_export", job_ref="2" * 16, state="succeeded",
            params_bytes=60, input_files=0, input_bytes=0, request_bytes=105, requests=1,
            worker_status=202, report_bytes=42, output_files=2, output_bytes=900,
            saved_files=1, reused_files=1, project_id="synthetic-project", report={"private": True},
            job_id="3" * 32, sha256="4" * 64, filename="synthetic-project.stl",
        )
        self.log(run["run_id"], tool="geometry_result", run=run, ms=25,
                 args={"name": "synthetic-project.stl"}, error="synthetic detail", chars=300)
        [row] = self.rows()
        self.assertEqual(row.keys(), COLUMNS)
        self.assertEqual(row, dict(
            run_id="1" * 16, ts=10, ingested_at=100, tool="geometry_result", ok=1,
            duration_ms=25, operation="cad_export", job_ref="2" * 16, state="succeeded",
            params_bytes=60, input_files=0, input_bytes=0, request_bytes=105, worker_requests=1,
            worker_status=202, report_bytes=42, output_files=2, output_bytes=900, saved_files=1,
            reused_files=1, worker_error=None, failure_kind=None,
        ))

    def test_unsafe_optional_values_are_null_and_missing_is_not_zero(self):
        self.log("5" * 16, ok=False, run=dict(
            run_id="5" * 16, operation="geometry_status", state="synthetic-project",
            job_ref="1" * 32, worker_error="synthetic-project.stl", failure_kind="other",
            params_bytes="11", input_files=True, input_bytes=-1, output_bytes=1.5,
            request_bytes=2 ** 64, worker_status=612, saved_files=0,
        ))
        self.log("6" * 16, tool="geometry_submit", ok=False, run=dict(
            run_id="6" * 16, failure_kind="rejected", worker_error="invalid_params",
            worker_status=400, requests=1,
        ))
        rows = {row["run_id"]: row for row in self.rows()}
        bad = rows["5" * 16]
        for key in ("operation", "state", "job_ref", "worker_error", "failure_kind", "params_bytes",
                    "input_files", "input_bytes", "output_bytes", "request_bytes", "worker_status",
                    "worker_requests", "reused_files"):
            with self.subTest(key=key):
                self.assertIsNone(bad[key])
        self.assertEqual(bad["saved_files"], 0)
        self.assertEqual(bad["ok"], 0)
        rejected = rows["6" * 16]
        self.assertEqual(rejected["failure_kind"], "rejected")
        self.assertEqual(rejected["worker_error"], "invalid_params")
        self.assertEqual(rejected["worker_status"], 400)

    def test_rejects_rows_without_valid_required_fields(self):
        self.log("7" * 16)
        for run_id in ("", "a" * 32, "G" * 16, "a" * 16 + "\n", 123):
            self.log(run_id)
        self.log("8" * 16, ok=1)
        self.log("9" * 16, ms="0")
        self.log("a" * 16, ms=-1)
        self.log("b" * 16, run={})
        self.assertEqual([row["run_id"] for row in self.rows()], ["7" * 16])

    def test_latest_duplicate_once_and_incremental_replays_skip_existing_ids(self):
        existing = "0" * 16
        self.log(existing, ts=20, ingested_at=110, ms=12)
        self.log(existing, ts=10, ingested_at=110, ms=11)
        self.log(existing, ts=30, ingested_at=100, ms=10)
        self.db.execute("create table geometry_runs as " + self.projection())
        self.assertEqual(tuple(self.db.execute(
            "select run_id, duration_ms from geometry_runs").fetchone()), (existing, 12))
        self.log(existing, ingested_at=120, ms=99)
        self.log("1" * 16, ingested_at=110)  # same ingestion timestamp
        self.log("2" * 16, ingested_at=99)   # an older unseen line
        self.log("2" * 16, ingested_at=99)
        batch = self.projection(incremental=True)
        self.assertCountEqual([row["run_id"] for row in self.db.execute(batch)], ["1" * 16, "2" * 16])
        self.db.execute("insert into geometry_runs " + batch)
        self.assertEqual(list(self.db.execute(batch)), [])
        self.assertEqual([row[0] for row in self.db.execute(
            "select duration_ms from geometry_runs where run_id = ?", (existing,))], [12])


if __name__ == "__main__":
    unittest.main()
