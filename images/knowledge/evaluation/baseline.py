"""Rank a local corpus with Unicode word or character-trigram overlap."""

import argparse
import json
import math
import re
import time
import unicodedata

from evaluate import Invalid, fields, question, read_jsonl, reference, require

WORDS = re.compile(r"[^\W_]+")
ID_TERMS = re.compile(r"[a-z0-9._-]+")


def document(row):
    fields(row, "source", "id", "title", "text")
    key = reference({name: row[name] for name in ("source", "id")})
    title, text = row["title"], row["text"]
    require(isinstance(title, str) and isinstance(text, str), "invalid document text")
    return key, f"{key[1]} {title} {text}"


def normalized(text):
    return unicodedata.normalize("NFKC", text).casefold()


def terms(text, mode):
    words = WORDS.findall(normalized(text))
    if mode == "words":
        return set(words)
    padded = (f"^{word}$" for word in words)
    return {word[i:i + 3] for word in padded for i in range(len(word) - 2)}


def lexical_rank(index, text, mode, limit):
    query = terms(text, mode)
    exact_terms = set(ID_TERMS.findall(normalized(text)))
    stripped_terms = {token.rstrip(".") for token in exact_terms}
    matches = []
    for (source, id_), features in index.items():
        overlap = len(query & features)
        key = id_.casefold()
        priority = 0 if key in exact_terms else 1 if key in stripped_terms else 2
        if priority < 2 or overlap:
            score = overlap / math.sqrt(len(query) * len(features)) if overlap else 0.0
            matches.append((priority, -score, source, id_))
    return [{"source": source, "id": id_} for _, _, source, id_ in sorted(matches)[:limit]]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("corpus")
    parser.add_argument("questions")
    parser.add_argument("--mode", choices=("words", "trigrams"), default="words")
    parser.add_argument("--limit", type=int, choices=range(1, 11), default=10)
    args = parser.parse_args()
    try:
        corpus = read_jsonl(args.corpus, document)
        questions = read_jsonl(args.questions, question)
    except Invalid as exc:
        parser.exit(2, f"Baseline refused: {exc}\n")
    except (OSError, UnicodeError):
        parser.exit(2, "Baseline refused: unreadable input\n")
    index = {key: terms(text, args.mode) for key, text in corpus.items()}
    for qid, query in sorted(questions.items()):
        start = time.perf_counter_ns()
        hits = lexical_rank(index, query, args.mode, args.limit)
        elapsed = (time.perf_counter_ns() - start) / 1_000_000
        print(json.dumps({"qid": qid, "latency_ms": elapsed, "hits": hits}, allow_nan=False))


if __name__ == "__main__":
    main()
