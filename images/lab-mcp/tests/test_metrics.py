"""Exercise the metrics tool through Prometheus's HTTP boundary."""

import asyncio

import httpx
import pytest

from lab_mcp import core


@pytest.fixture
def prom(monkeypatch):
    monkeypatch.setenv("METRICS_URL", "http://127.0.0.1/api/v1")
    seen = []

    def run(response=None, **kwargs):
        from lab_mcp.metrics import metrics_query

        def handle(request):
            seen.append(request)
            assert response is not None, "invalid input reached Prometheus"
            return response

        async def invoke():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
                core.set_client(client)
                try:
                    return await metrics_query(**kwargs)
                finally:
                    core.set_client(None)

        return asyncio.run(invoke())

    return run, seen


def result(kind, data, **extra):
    return httpx.Response(200, json={"status": "success", "data": {
        "resultType": kind, "result": data,
    }, **extra})


def test_instant_get_encodes_query_and_displays_zero(prom):
    run, seen = prom
    query = r'up{job="bridge\\one&two"}'
    answer = run(result("vector", [{"metric": {"job": "bridge", "__name__": "up"},
                                    "value": [0.125, "0"]}]), query=query)
    assert len(seen) == 1
    assert (seen[0].method, seen[0].url.host, seen[0].url.path) == (
        "GET", "127.0.0.1", "/api/v1/query",
    )
    assert seen[0].url.params["query"] == query
    assert seen[0].url.params["timeout"] == "10s"
    assert "time" not in seen[0].url.params
    assert '__name__="up"' in answer and 'job="bridge"' in answer
    assert "1970-01-01T00:00:00.125Z  0" in answer


def test_timed_instant_empty_result_preserves_notice(prom):
    run, seen = prom
    at = "2026-01-01T00:00:00+01:00"
    answer = run(result("vector", [], warnings=["partial upstream coverage"]), query="up", time=at)
    assert seen[0].url.params["time"] == at
    assert "No samples matched" in answer and "partial upstream coverage" in answer


@pytest.mark.parametrize("kwargs, reason", [
    ({"query": " "}, "query"),
    ({"query": "q" * 2049}, "query"),
    ({"start": "0"}, "start, end and step"),
    ({"time": "0", "start": "0", "end": "1", "step": "1"}, "cannot be combined"),
    ({"time": "2026-01-01T00:00:00"}, "RFC3339"),
    ({"time": "NaN"}, "RFC3339"),
    ({"start": "2", "end": "1", "step": "1"}, "end must"),
    ({"start": "1970-01-01T00:00:00.000000002Z", "end": "1970-01-01T00:00:00.000000001Z",
      "step": "1ms"}, "end must"),
    ({"start": "0", "end": "604801", "step": "1d"}, "7 days"),
    ({"start": "0", "end": "1970-01-08T00:00:00.000000001Z", "step": "1d"}, "7 days"),
    ({"start": "0", "end": "1", "step": "0s"}, "step"),
    ({"start": "0", "end": "999", "step": "0.999"}, "1,000"),
    ({"start": "0", "end": "1", "step": "0.0001"}, "millisecond"),
    ({"labels": ["a", "a"]}, "labels"),
    ({"labels": ["a\npath"]}, "labels"),
    ({"limit": True}, "limit"),
    ({"limit": 101}, "limit"),
])
def test_invalid_arguments_never_send_request(prom, kwargs, reason):
    run, seen = prom
    with pytest.raises(core.ToolError, match=reason):
        run(**{"query": "up", **kwargs})
    assert seen == []


@pytest.mark.parametrize("labels, reason", [
    ("", "invalid or empty label name"),
    (" ", "invalid or empty label name"),
    ("job,", "invalid or empty label name"),
    (["9job"], "invalid or empty label name"),
    (["a" * 65], "invalid or empty label name"),
    ([None], "invalid or empty label name"),
    (["job", "job"], "duplicate label names"),
    ("job, job", "duplicate label names"),
    ([f"label{i}" for i in range(13)], "at most 12 names"),
    ("j" * 1025, "1,024 characters"),
    ({"job": True}, "list or comma-separated text"),
])
def test_invalid_labels_explain_why_without_sending_request(prom, labels, reason):
    run, seen = prom
    with pytest.raises(core.ToolError, match=reason):
        run(query="up", labels=labels)
    assert seen == []


@pytest.mark.parametrize("status", [200, 422])
def test_api_error_is_actionable_and_bounded(prom, status):
    run, seen = prom
    with pytest.raises(core.ToolError, match="bad_data.*invalid query") as caught:
        run(httpx.Response(status, json={"status": "error", "errorType": "bad_data",
                                         "error": "invalid query " + "z" * 5000}), query="up")
    assert len(str(caught.value)) < 500
    assert len(seen) == 1


@pytest.mark.parametrize("response", [
    httpx.Response(502, text="not for display"),
    httpx.Response(200, content=b"not for display", headers={"content-type": "application/octet-stream"}),
    httpx.Response(206, json={"status": "success", "data": {"resultType": "vector", "result": []}}),
    httpx.Response(200, json={"status": "success", "data": {"resultType": "vector"}}),
])
def test_unusable_response_is_an_error_not_empty_success(prom, response):
    run, _ = prom
    with pytest.raises(core.ToolError, match="Prometheus") as caught:
        run(response, query="up")
    assert "not for display" not in str(caught.value)


def test_range_projection_labels_and_series_are_deterministic(prom):
    run, seen = prom
    a = {"metric": {"instance": "a", "job": 'line\n"\\'}, "values": [[190, "0"], [100, "NaN"]]}
    b = {"metric": {"job": 'line\n"\\', "instance": "b"}, "values": [[190, "+Inf"], [100, "-Inf"]]}
    args = dict(query="up", start="1970-01-01T01:01:40+01:00", end="190", step="1m30s")
    text = run(result("matrix", [b, a]), labels="job", **args)
    assert text == run(result("matrix", [a, b]), labels=["job"], **args)
    rows = [line for line in text.splitlines() if "1970-01-01T" in line]
    assert len(rows) == 4
    assert all(r'job="line\n\"\\"' in row and "instance" not in row for row in rows)
    assert rows[0].split("1970-", 1)[0] == rows[1].split("1970-", 1)[0]
    assert rows[0].split("1970-", 1)[0] != rows[2].split("1970-", 1)[0]
    assert [row.rsplit("  ", 1)[-1] for row in rows] == ["NaN", "0", "-Inf", "+Inf"]
    assert "add labels" in text
    assert seen[0].url.path == "/api/v1/query_range"
    assert {field: seen[0].url.params[field] for field in ("start", "end", "step")} == {
        field: args[field] for field in ("start", "end", "step")
    }


@pytest.mark.parametrize("kind,value,expected", [("scalar", "0", "0"), ("string", "a\nb", r'"a\nb"')])
def test_single_value_types(prom, kind, value, expected):
    run, _ = prom
    text = run(result(kind, [-0.01, value], infos=["API info"]), query="query")
    assert f"1969-12-31T23:59:59.990Z  {expected}" in text
    assert kind in text and "Info: " in text and "API info" in text


def test_histogram_points_are_disclosed_not_treated_as_zero_or_empty(prom):
    run, _ = prom
    histogram = {"count": "1", "sum": "2"}
    text = run(result("vector", [{"metric": {}, "histogram": [0, histogram]}]), query="query")
    assert "1 native histogram sample(s) unsupported" in text
    assert "No samples matched" not in text
    text = run(result("matrix", [{"metric": {}, "values": [[0, "0"]],
                                 "histograms": [[1, histogram], [2, histogram]]}]), query="query")
    assert "2 native histogram sample(s) unsupported" in text
    assert "1970-01-01T00:00:00.000Z  0" in text


@pytest.mark.parametrize("kind,data", [
    ("custom", []), ("vector", [{"metric": []}]), ("matrix", [{"metric": {}}]),
    ("matrix", [{"metric": {}, "values": []}]), ("matrix", [{"metric": {}, "histograms": [None]}]),
    ("vector", [{"metric": {}, "value": [0, "not a number"]}]),
    ("vector", [{"metric": {"job": 2}, "value": [0, "0"]}]),
    ("scalar", ["0", "0"]), ("scalar", [True, "0"]), ("scalar", [1e20, "0"]),
    ("vector", [{"metric": {}, "value": [0, "0"]}] * 2),
])
def test_bad_shape_is_not_mistaken_for_no_matches(prom, kind, data):
    run, _ = prom
    with pytest.raises(core.ToolError, match="Prometheus.*malformed"):
        run(result(kind, data), query="query")


@pytest.mark.parametrize("limit, expected", [(1, ["900"]), (3, ["900", "500", "1"])])
def test_instant_vector_keeps_prometheus_order_before_row_limit(prom, limit, expected):
    run, _ = prom
    entries = [{"metric": {"instance": name}, "value": [0, value]}
               for name, value in [("z-big", "900"), ("m-mid", "500"), ("a-small", "1")]]
    text = run(result("vector", entries), query="sort_desc(up)", labels=[], limit=limit)
    rows = [line for line in text.splitlines() if "1970-01-01T" in line]
    assert [row.rsplit("  ", 1)[-1] for row in rows] == expected
    assert "[series 3]" in rows[0] and "add labels" in text


def test_truncated_matrix_counts_only_series_with_printed_rows(prom):
    run, _ = prom
    entries = [
        {"metric": {"instance": "c"}, "values": [[0, "4"], [1, "5"]]},
        {"metric": {"instance": "a"}, "histograms": [[0, {"count": "1", "sum": "2"}]]},
        {"metric": {"instance": "b"}, "values": [[1, "3"], [0, "2"]]},
    ]
    text = run(result("matrix", entries), query="up", start="0", end="1", step="1", limit=2)
    rows = [line for line in text.splitlines() if "1970-01-01T" in line]
    assert [row.rsplit("  ", 1)[-1] for row in rows] == ["2", "3"]
    assert all('instance="b"' in row for row in rows)
    assert "1 native histogram sample(s) unsupported" in text
    assert "2 numeric/string sample(s) omitted" in text
    assert "Rows shown for 1 of 3 returned series" in text


def test_announces_row_and_upstream_series_limits(prom):
    run, seen = prom
    entries = [{"metric": {"shard": str(i)}, "value": [0, "0"]} for i in range(100)]
    text = run(result("vector", entries), query="query", labels=[], limit=2)
    assert seen[0].url.params["limit"] == "100"
    assert text.count("1970-01-01T") == 2
    assert "98 numeric/string sample(s) omitted" in text
    assert "Rows shown for 2 of 100 returned series" in text
    assert "100-series limit" in text


def test_announces_character_budget_and_clipped_notices(prom):
    run, _ = prom
    entries = [{"metric": {"job": "j" * 200, "instance": "i" * 200, "pod": "p" * 200,
                          "node": "n" * 200, "shard": str(i)}, "value": [0, "0"]} for i in range(90)]
    text = run(result("vector", entries, warnings=["w" * 1000] * 8, infos=["attention"]),
               query="query", limit=100)
    assert len(text) < 8000
    shown = text.count("1970-01-01T")
    assert 0 < shown < len(entries)
    assert f"{len(entries) - shown} numeric/string sample(s) omitted (5,200 row characters)" in text
    assert f"Rows shown for {shown} of {len(entries)} returned series" in text
    assert "truncated" in text and "3 more warnings omitted" in text and "attention" in text


def test_mislabeled_json_does_not_write_workspace(prom, monkeypatch, tmp_path):
    monkeypatch.setattr(core, "WORK", tmp_path)
    run, _ = prom
    response = result("vector", [])
    response.headers["content-type"] = "application/octet-stream"
    assert "No samples matched" in run(response, query="query")
    assert list(tmp_path.iterdir()) == []


def test_successful_json_over_reader_limit_is_rejected(prom, monkeypatch):
    monkeypatch.setattr(core, "MAX_TEXT_BYTES", 200)
    run, _ = prom
    with pytest.raises(core.ToolError, match="exceeded the byte limit"):
        run(result("vector", [], extension="x" * 1000), query="query")
