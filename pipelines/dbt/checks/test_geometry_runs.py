"""Exercise the rendered projection on synthetic ods.logs rows, without a server."""

import ast
import json
from pathlib import Path
import re
import sqlite3
import unittest

from jinja2 import Environment, StrictUndefined


MODEL = Path(__file__).resolve().parents[1] / "models" / "ods" / "geometry_runs.sql"
MCP = Path(__file__).resolve().parents[3] / "images" / "lab-mcp" / "lab_mcp"
HOUR = 3600  # The fixture's ingestion timestamps are integer seconds.
COLUMNS = {
    "run_id", "ts", "tool", "ok", "duration_ms", "ingested_at", "operation", "job_ref",
    "state", "failure_kind", "params_bytes", "input_files", "input_bytes", "request_bytes",
    "worker_requests", "worker_status", "worker_error", "report_bytes", "output_files",
    "output_bytes", "saved_files", "reused_files",
}


def assigned_value(tree, name):
    for node in tree.body:
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        if any(isinstance(target, ast.Name) and target.id == name for target in targets):
            return node.value
    raise AssertionError(f"Missing emitter assignment: {name}")


def emitter_worker_errors():
    geometry = ast.parse((MCP / "geometry.py").read_text())
    declaration = assigned_value(geometry, "WORKER_ERRORS")
    assert isinstance(declaration, ast.Call) and isinstance(declaration.func, ast.Name)
    assert declaration.func.id == "frozenset" and len(declaration.args) == 1 and not declaration.keywords
    literals = declaration.args[0]
    assert isinstance(literals, ast.Set), "Expected literal worker error codes"
    codes = [ast.literal_eval(item) for item in literals.elts]
    assert all(isinstance(code, str) for code in codes), "Expected string worker error codes"
    return codes


def failure_values(expr, scope):
    """Resolve only string literals, both arms of a ternary, or a single prior local assignment."""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return {expr.value}
    if isinstance(expr, ast.IfExp):
        return failure_values(expr.body, scope) | failure_values(expr.orelse, scope)
    if isinstance(expr, ast.Name) and isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
        writes = [node for node in ast.walk(scope) if isinstance(node, ast.Name) and node.id == expr.id
                  and isinstance(node.ctx, (ast.Store, ast.Del))]
        if len(writes) == 1:
            for statement in scope.body:
                if isinstance(statement, ast.Assign) and statement.targets == writes and statement.lineno < expr.lineno:
                    return failure_values(statement.value, scope)
    raise AssertionError(f"Cannot resolve failure kind on line {expr.lineno}: {ast.unparse(expr)}")


def geometry_failures(tree):
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    failures = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name) or node.func.id not in ("_fail", "_note"):
            continue
        scope = parents.get(node)
        while scope is not None and not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            scope = parents.get(scope)
        if node.func.id == "_fail":
            kind = node.args[0] if node.args else next(kw.value for kw in node.keywords if kw.arg == "kind")
            failures.update(failure_values(kind, scope))
        else:
            for kw in node.keywords:
                if kw.arg != "failure_kind":
                    continue
                # _fail itself forwards its first argument; its callers are checked above.
                if (isinstance(scope, ast.FunctionDef) and scope.name == "_fail" and parents[node] is scope.body[0]
                        and isinstance(kw.value, ast.Name) and kw.value.id == scope.args.args[0].arg):
                    continue
                failures.update(failure_values(kw.value, scope))
    return failures


def emitter_contract():
    # Read the declarations and emission sites without importing the service.
    geometry = ast.parse((MCP / "geometry.py").read_text())
    app = ast.parse((MCP / "app.py").read_text())
    operations = [ast.literal_eval(key) for key in assigned_value(geometry, "OPERATIONS").keys]
    functions = {node.name for node in geometry.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    tools = []
    for entry in assigned_value(geometry, "GEOMETRY_TOOLS").elts:
        if entry.id in functions:
            tools.append(entry.id)
        else:
            # The factory sets the registered callable's __name__ to its operation argument.
            factory = assigned_value(geometry, entry.id)
            if not isinstance(factory, ast.Call) or not isinstance(factory.func, ast.Name) or factory.func.id != "_operation_tool":
                raise AssertionError(f"Unknown tool declaration for {entry.id}")
            tools.append(ast.literal_eval(factory.args[0]))
    states = ast.literal_eval(assigned_value(geometry, "STATES"))
    logged = next(node for node in app.body if isinstance(node, ast.FunctionDef) and node.name == "_logged")
    fallbacks = [ast.literal_eval(node.args[1]) for node in ast.walk(logged)
                 if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                 and node.func.attr == "setdefault" and len(node.args) == 2
                 and isinstance(node.args[0], ast.Constant) and node.args[0].value == "failure_kind"]
    assert len(fallbacks) == 1, "MCP runner's default failure category changed"
    return operations, tools, states, geometry_failures(geometry) | set(fallbacks)


class MaxOrNull:
    def __init__(self):
        self.value = None

    def step(self, value):
        if value is not None and (self.value is None or value > self.value):
            self.value = value

    def finalize(self):
        return self.value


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
        self.db.create_function("startsWith", 2, lambda value, prefix: value.startswith(prefix))
        self.db.create_function("subtractHours", 2, lambda value, hours: None if value is None else value - hours * HOUR)
        self.db.create_aggregate("maxOrNull", 1, MaxOrNull)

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
            tool="geometry_inspect", compact=False, **fields):
        body = dict(event="lab-mcp", tool=tool, ok=True, ms=0, run={"run_id": run_id})
        body.update(fields)
        self.db.execute("insert into logs values (?, ?, ?, ?, ?)",
                        (ts, namespace, container, json.dumps(body, separators=(",", ":") if compact else None), ingested_at))

    def projection(self, incremental=False):
        self.assertTrue(MODEL.is_file(), "ods.geometry_runs projection is missing")
        template = Environment(undefined=StrictUndefined).from_string(MODEL.read_text())
        rendered = template.render(
            config=lambda **_: "", ref=lambda name: name,
            is_incremental=lambda: incremental, this="geometry_runs",
        )
        # PREWHERE is the same predicate, read before heavier columns in ClickHouse.
        return re.sub(r"\bprewhere\b", "where", rendered, flags=re.IGNORECASE)

    def rows(self):
        return [dict(row) for row in self.db.execute(self.projection())]

    def test_only_registered_geometry_tools_from_lab_mcp(self):
        _, tools, _, _ = emitter_contract()
        for index, tool in enumerate(tools):
            self.log(f"{index:016x}", tool=tool)
        self.log("a000000000000001", tool="geometry_other")
        self.log("a000000000000002", tool="sculta_eval")
        self.log("a000000000000003", namespace="other")
        self.log("a000000000000004", container="other")
        self.log("a000000000000005", event="other")
        self.db.execute("insert into logs values (10, 'lab-mcp', 'lab-mcp', '{', 100)")
        self.assertCountEqual([row["tool"] for row in self.rows()], tools)

    def assert_sql_allowlist(self, sql, field, expected):
        enum = re.search(re.escape(field) + r"\s+in\s+\(([^)]+)\)", sql)
        if enum is None:
            self.fail(f"No SQL allowlist for {field}")
        self.assertCountEqual(ast.literal_eval("(" + enum[1] + ",)"), expected)

    def test_allowlists_match_the_emitter(self):
        sql = self.projection()
        fields = ("raw_operation", "JSONExtractString(body, 'tool')", "raw_state", "raw_failure_kind")
        for field, expected in zip(fields, emitter_contract(), strict=True):
            with self.subTest(field=field):
                self.assert_sql_allowlist(sql, field, expected)

    def test_worker_error_allowlist_matches_the_emitter(self):
        codes = emitter_worker_errors()
        self.assert_sql_allowlist(self.projection(), "raw_worker_error", codes)
        for index, code in enumerate(codes):
            run_id = f"{index:016x}"
            self.log(run_id, ok=False, run={"run_id": run_id, "worker_error": code})
        self.assertCountEqual([row["worker_error"] for row in self.rows()], codes)

    def test_event_prefilter_matches_core_log_serialization(self):
        self.log("1" * 16)
        self.log("2" * 16, compact=True)  # same JSON fields, not core.log's wire prefix
        self.assertEqual([row["run_id"] for row in self.rows()], ["1" * 16])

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

    def test_incremental_window_keeps_ties_and_catch_up_without_reopening_old_ids(self):
        old_id, watermark_id = "0" * 16, "1" * 16
        watermark = 14 * 24 * HOUR
        cutoff = watermark - 48 * HOUR
        self.log(old_id, ingested_at=1)
        self.log(watermark_id, ingested_at=watermark)
        self.db.execute("create table geometry_runs as " + self.projection())

        self.log(old_id, ingested_at=watermark + HOUR)  # recent replay of a call older than the window
        self.log("2" * 16, ingested_at=cutoff - 1)      # unseen, but outside the window
        self.log("3" * 16, ingested_at=cutoff)          # inclusive boundary
        self.log("4" * 16, ingested_at=watermark)       # newly visible at the watermark
        self.log("5" * 16, ingested_at=watermark + HOUR)
        self.log("6" * 16, ingested_at=watermark + 10 * 24 * HOUR)  # long outage since last success
        batch = self.projection(incremental=True)
        self.assertCountEqual([row["run_id"] for row in self.db.execute(batch)],
                              ["3" * 16, "4" * 16, "5" * 16, "6" * 16])
        self.db.execute("insert into geometry_runs " + batch)
        self.assertEqual(list(self.db.execute(batch)), [])

    def test_empty_target_bootstraps_from_retained_logs(self):
        self.db.execute("create table geometry_runs as " + self.projection())
        self.log("1" * 16, ingested_at=1)
        self.log("2" * 16, ingested_at=30 * 24 * HOUR)
        self.assertCountEqual([row["run_id"] for row in self.db.execute(self.projection(incremental=True))],
                              ["1" * 16, "2" * 16])


if __name__ == "__main__":
    unittest.main()
