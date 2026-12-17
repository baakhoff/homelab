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
    json.dumps(run("q1", 10**309)),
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


def test_lexical_baseline_prefers_exact_id_and_handles_unicode(tmp_path):
    corpus = jsonl(tmp_path / "corpus", [
        {**ref("other"), "title": "ZX-19 ZX-19", "text": "The code ZX-19 is a reference."},
        {**ref("ZX-19", "paperless"), "title": "Ведомость", "text": "Синяя печать."},
        {**ref("A-1"), "title": "Печать", "text": "Запасная печать."},
        {**ref("B-1"), "title": "Печать", "text": "Запасная печать."},
    ])
    questions = jsonl(tmp_path / "questions", [
        {"qid": "exact", "query": "Find zx-19"},
        {"qid": "unicode", "query": "ПЕЧАТЬ"},
        {"qid": "miss", "query": "쑥"},
    ])
    for mode in ("words", "trigrams"):
        result = cli("baseline.py", corpus, questions, "--mode", mode, "--limit", 2)
        assert result.returncode == 0, result.stderr
        rows = {row["qid"]: row for row in map(json.loads, result.stdout.splitlines())}
        assert set(rows) == {"exact", "unicode", "miss"}
        assert rows["exact"]["hits"][0] == ref("ZX-19", "paperless")
        assert rows["unicode"]["hits"] == [ref("A-1"), ref("B-1")]
        assert rows["miss"]["hits"] == []
        assert all(row["latency_ms"] >= 0 for row in rows.values())
        assert "Запасная" not in result.stdout and "Find" not in result.stdout


@pytest.mark.parametrize("mode", ["words", "trigrams"])
def test_lexical_exact_id_with_sentence_period_preserves_raw_ids(tmp_path, mode):
    corpus = jsonl(tmp_path / "corpus", [
        {**ref("decoy"), "title": "See ZX-407", "text": ""},
        {**ref("ZX-407"), "title": "Fixture", "text": "Unrelated words in this record."},
        {**ref("ZX-408."), "title": "Fixture", "text": "Unrelated words in this record."},
        {**ref("ZX-408"), "title": "See ZX-408", "text": ""},
    ])
    questions = jsonl(tmp_path / "questions", [
        {"qid": "period", "query": "See ZX-407."},
        {"qid": "raw", "query": "See ZX-408."},
    ])
    result = cli("baseline.py", corpus, questions, "--mode", mode)
    assert result.returncode == 0, result.stderr
    first = {row["qid"]: row["hits"][0] for row in map(json.loads, result.stdout.splitlines())}
    assert first == {"period": ref("ZX-407"), "raw": ref("ZX-408.")}


def test_lexical_baseline_modes_have_different_rankings(tmp_path):
    corpus = jsonl(tmp_path / "corpus", [
        {**ref("only"), "title": "Печати", "text": ""},
    ])
    questions = jsonl(tmp_path / "questions", [{"qid": "q", "query": "печатями"}])
    for mode, hits in (("words", []), ("trigrams", [ref("only")])):
        result = cli("baseline.py", corpus, questions, "--mode", mode)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["hits"] == hits


def test_bundled_synthetic_benchmark_runs_end_to_end(tmp_path):
    data = EVAL / "synthetic"
    corpus = {(row["source"], row["id"]): row for row in
              map(json.loads, (data / "corpus.jsonl").read_text(encoding="utf-8").splitlines())}
    labels = list(map(json.loads, (data / "labels.jsonl").read_text(encoding="utf-8").splitlines()))
    by_qid = {row["qid"]: row for row in labels}
    assert by_qid["en-cross"]["language"] == "en"
    assert by_qid["ru-cross"]["language"] == "ru"
    for row in labels:
        for ref_ in row["relevant"]:
            assert (ref_["source"], ref_["id"]) in corpus

    def rankings(raw):
        return {row["qid"]: row["hits"] for row in map(json.loads, raw.splitlines())}

    runs = []
    for mode in ("words", "trigrams"):
        args = [data / "corpus.jsonl", data / "questions.jsonl", "--mode", mode]
        result = cli("baseline.py", *args)
        second = cli("baseline.py", *args)
        assert result.returncode == second.returncode == 0, result.stderr
        hits = rankings(result.stdout)
        assert hits == rankings(second.stdout)
        assert hits["en-id"][0] == by_qid["en-id"]["relevant"][0]
        assert all(ref_ not in hits["en-cross"] for ref_ in by_qid["en-cross"]["relevant"])
        assert all(ref_ not in hits["ru-cross"] for ref_ in by_qid["ru-cross"]["relevant"])
        path = tmp_path / mode
        path.write_text(result.stdout, encoding="utf-8")
        runs.append(path)
    result = cli("evaluate.py", data / "labels.jsonl", *runs)
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["overall"]["baseline"]["count"] == len(labels)
    assert {"en", "ru", "sr-Latn", "sr-Cyrl", "kk"} == report["by_language"].keys()
    assert result.stdout == cli("evaluate.py", data / "labels.jsonl", *runs).stdout
