"""Compare two ranked retrieval runs without contacting any service."""

import argparse
import json
import math
import re
from statistics import fmean
from sys import float_info

SOURCES = frozenset({"outline", "paperless", "karakeep", "vikunja"})
IDENTIFIER = re.compile(r"[A-Za-z0-9._-]{1,128}")
LANGUAGE = re.compile(r"[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*")
QUALITY = ("recall", "hit_rate", "mrr", "ndcg")


class Invalid(ValueError):
    """A content-free validation error."""


def require(condition, reason):
    if not condition:
        raise Invalid(reason)


def fields(row, *keys):
    require(isinstance(row, dict) and row.keys() == set(keys), "wrong fields")


def identifier(value):
    require(isinstance(value, str) and IDENTIFIER.fullmatch(value), "invalid identifier")
    return value


def reference(row):
    fields(row, "source", "id")
    source = row["source"]
    require(isinstance(source, str) and source in SOURCES, "invalid source")
    return source, identifier(row["id"])


def references(rows):
    require(isinstance(rows, list), "expected reference list")
    refs = tuple(map(reference, rows))
    require(len(set(refs)) == len(refs), "duplicate reference")
    return refs


def label(row):
    fields(row, "qid", "language", "relevant")
    language = row["language"]
    require(isinstance(language, str) and LANGUAGE.fullmatch(language), "invalid language")
    relevant = frozenset(references(row["relevant"]))
    require(relevant, "empty relevance set")
    return identifier(row["qid"]), (language, relevant)


def question(row):
    fields(row, "qid", "query")
    query = row["query"]
    require(isinstance(query, str) and 0 < len(query.strip()) <= 512, "invalid query")
    query = query.strip()
    query.encode("utf-8")  # Reject escaped surrogate code points before use.
    return identifier(row["qid"]), query


def ranked(row):
    fields(row, "qid", "latency_ms", "hits")
    elapsed = row["latency_ms"]
    require(type(elapsed) in {int, float} and 0 <= elapsed <= float_info.max, "invalid latency")
    return identifier(row["qid"]), (elapsed, references(row["hits"]))


def decode(raw):
    def object_pairs(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "duplicate JSON key")
        return result

    def invalid_constant(_):
        raise Invalid("invalid JSON constant")

    try:
        return json.loads(raw, object_pairs_hook=object_pairs, parse_constant=invalid_constant)
    except Invalid:
        raise
    except (ValueError, RecursionError):
        raise Invalid("invalid JSON") from None


def read_jsonl(path, parse):
    entries = {}
    with open(path, encoding="utf-8") as stream:
        for line_no, line in enumerate(stream, 1):
            try:
                key, value = parse(decode(line))
                require(key not in entries, "duplicate record")
            except Invalid as exc:
                raise Invalid(f"line {line_no}: {exc}") from None
            entries[key] = value
    require(entries, "empty input")
    return entries


def score(relevant, hits, k):
    ranks = [rank for rank, ref in enumerate(hits[:k], 1) if ref in relevant]
    dcg = sum(1 / math.log2(rank + 1) for rank in ranks)
    ideal = sum(1 / math.log2(rank + 1) for rank in range(1, min(k, len(relevant)) + 1))
    return dict(zip(QUALITY, (len(ranks) / len(relevant), float(bool(ranks)),
                              1 / ranks[0] if ranks else 0.0, dcg / ideal)))


def aggregate(qids, scores, runs):
    latencies = sorted(runs[qid][0] for qid in qids)
    n = len(qids)
    return {
        "count": n,
        **{name: fmean(scores[qid][name] for qid in qids) for name in QUALITY},
        "latency_p50_ms": latencies[(50 * n + 99) // 100 - 1],
        "latency_p95_ms": latencies[(95 * n + 99) // 100 - 1],
    }


def compare(labels, baseline, candidate, k):
    require(labels.keys() == baseline.keys(), "baseline query IDs do not match labels")
    require(labels.keys() == candidate.keys(), "candidate query IDs do not match labels")
    qids = sorted(labels)
    before = {qid: score(labels[qid][1], baseline[qid][1], k) for qid in qids}
    after = {qid: score(labels[qid][1], candidate[qid][1], k) for qid in qids}

    def summary(ids):
        b = aggregate(ids, before, baseline)
        c = aggregate(ids, after, candidate)
        return {"baseline": b, "candidate": c,
                "delta": {name: c[name] - b[name] for name in b if name != "count"}}

    languages = {}
    regressions = []
    for qid in qids:
        language = labels[qid][0]
        languages.setdefault(language, []).append(qid)
        deltas = {name: after[qid][name] - before[qid][name] for name in QUALITY}
        if any(delta < 0 for delta in deltas.values()):
            regressions.append({"qid": qid, "language": language, "delta": deltas})
    return {"k": k, "overall": summary(qids), "regressions": regressions,
            "by_language": {language: summary(ids) for language, ids in languages.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("labels")
    parser.add_argument("baseline")
    parser.add_argument("candidate")
    parser.add_argument("--k", type=int, default=5)
    args = parser.parse_args()
    try:
        require(args.k > 0, "cutoff must be positive")
        datasets = [read_jsonl(path, parse) for path, parse in
                    ((args.labels, label), (args.baseline, ranked), (args.candidate, ranked))]
        report = compare(*datasets, args.k)
    except Invalid as exc:
        parser.exit(2, f"Evaluation refused: {exc}\n")
    except (OSError, UnicodeError):
        parser.exit(2, "Evaluation refused: unreadable input\n")
    print(json.dumps(report, sort_keys=True, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
