import json
import math
from pathlib import Path
import subprocess
import sys

import pytest

EVAL = Path(__file__).resolve().parents[1] / "evaluation"


def jsonl(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return path


def ref(id_, source="outline"):
    return {"source": source, "id": id_}


def label(qid, language, *relevant):
    return {"qid": qid, "language": language, "relevant": list(relevant)}


def run(qid, ms, *hits):
    return {"qid": qid, "latency_ms": ms, "hits": list(hits)}


def cli(script, *args):
    return subprocess.run(
        [sys.executable, "-B", str(EVAL / script), *map(str, args)],
        capture_output=True, text=True, check=False,
    )


def test_paired_document_metrics_and_language_slices(tmp_path):
    a, b = ref("same"), ref("second")
    distractor = ref("same", "paperless")
    labels = jsonl(tmp_path / "labels", [label("q1", "en", a, b), label("q2", "ru", a)])
    base = jsonl(tmp_path / "base", [run("q1", 10, distractor, a, b), run("q2", 40)])
    cand = jsonl(tmp_path / "cand", [run("q2", 50, a), run("q1", 20, distractor, b, a)])
    result = cli("evaluate.py", labels, base, cand, "--k", 1)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["k"] == 1
    assert report["overall"]["baseline"] == {
        "count": 2, "recall": 0, "hit_rate": 0, "mrr": 0, "ndcg": 0,
        "latency_p50_ms": 10, "latency_p95_ms": 40,
    }
    assert report["overall"]["candidate"]["hit_rate"] == 0.5
    assert report["overall"]["delta"]["latency_p95_ms"] == 10
    assert report["by_language"]["ru"]["candidate"]["mrr"] == 1
    assert report["by_language"]["en"]["candidate"]["ndcg"] == 0

    larger = cli("evaluate.py", labels, base,
                 jsonl(cand, [run("q1", 20), run("q2", 50, a)]), "--k", 2)
    assert larger.returncode == 0, larger.stderr
    report = json.loads(larger.stdout)
    assert report["by_language"]["en"]["baseline"]["recall"] == 0.5
    assert report["by_language"]["en"]["baseline"]["mrr"] == 0.5
    assert math.isclose(report["by_language"]["en"]["baseline"]["ndcg"], 1 / (1 + math.log2(3)))
    assert report["regressions"] == [{
        "qid": "q1", "language": "en", "delta": {
            "recall": -0.5, "hit_rate": -1, "mrr": -0.5, "ndcg": -1 / (1 + math.log2(3)),
        },
    }]
    assert "same" not in larger.stdout


@pytest.mark.parametrize("raw", [
    '{"qid":"SECRET_MARKER","qid":"q1","latency_ms":1,"hits":[]}\n',
    '{"qid":"q1","latency_ms":1,"hits":[{"source":"outline","id":"SECRET_MARKER","id":"a"}]}\n',
    '{"qid":"q1","latency_ms":' + "9" * 5000 + ',"hits":[]}\n',
    '{"qid":"q1","latency_ms":1,"hits":' + "[" * 2000 + "]" * 2000 + '}\n',
    '{"qid":"q1","latency_ms":true,"hits":[]}\n',
    '{"qid":"q1","latency_ms":NaN,"hits":[]}\n',
    '{"qid":"q1","latency_ms":1e999,"hits":[]}\n',
    '{"qid":"q1","latency_ms":-1,"hits":[]}\n',
    '{"qid":"q1","latency_ms":1,"hits":[{"source":"outline","id":"non/ascii"}]}\n',
    '{"qid":"q1","latency_ms":1,"hits":[{"source":"unknown","id":"a"}]}\n',
    '{"qid":"q1","latency_ms":1,"hits":[{"source":"outline","id":"a","text":"SECRET_MARKER"}]}\n',
    json.dumps(run("q1", 1, ref("a"), ref("a"))),
    json.dumps(run("q1", 1)) + "\n" + json.dumps(run("q1", 2)),
    json.dumps(run("extra", 1)),
    json.dumps(run("q1", 1)) + "\n" + json.dumps(run("extra", 2)),
    "", "\n", "SECRET_MARKER",
])
def test_candidate_refuses_invalid_runs_without_partial_output(tmp_path, raw):
    labels = jsonl(tmp_path / "labels", [label("q1", "en", ref("a"))])
    base = jsonl(tmp_path / "base", [run("q1", 10)])
    candidate = tmp_path / "cand"
    candidate.write_text(raw, encoding="utf-8")
    result = cli("evaluate.py", labels, base, candidate)
    assert result.returncode == 2
    assert not result.stdout
    assert "Evaluation refused" in result.stderr
    assert "SECRET_MARKER" not in result.stderr


def test_both_runs_require_all_labels(tmp_path):
    labels = jsonl(tmp_path / "labels", [label(qid, "en", ref("a")) for qid in ("q1", "q2")])
    complete = jsonl(tmp_path / "complete", [run(qid, 10) for qid in ("q1", "q2")])
    short = jsonl(tmp_path / "short", [run("q1", 10)])
    for before, after in ((short, complete), (complete, short)):
        result = cli("evaluate.py", labels, before, after)
        assert result.returncode == 2 and not result.stdout
        assert "query IDs do not match labels" in result.stderr
