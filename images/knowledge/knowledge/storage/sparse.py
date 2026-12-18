"""Language-agnostic BM25 term weights for Qdrant sparse vectors.

Qdrant multiplies these by IDF at query time (the collection's `modifier: idf`), so a document
vector carries only the saturated term frequency and a query vector carries weight 1 per term.
IDF is counted over the whole collection, not over the published snapshots: points of other
sources, of failed attempts and of generations awaiting cleanup all count, so the same snapshot
can rank differently over time. Search filters which points are returned, not how they are scored.
Terms: Unicode words, case and diacritics folded; a 5-letter prefix stem for longer alphabetic
words (inflected forms meet in any language); CJK bigrams; and each identifier-like run
(`INV-2024-0042`, `pg_dump`, `v1.16.3`) kept whole as `~<run>`, so an exact match gets a higher
BM25 score. That is one input to rank fusion, not a guarantee of first place in the results.
"""

import hashlib
import re
import unicodedata
from collections import Counter

K1, B, AVERAGE_LENGTH = 1.2, 0.75, 256.0
_CJK = "\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff"
_RUN = re.compile(r"[\w.\-/:#@+]+")
_WORD = re.compile(r"[^\W_]+")
_SEGMENT = re.compile(f"[{_CJK}]+|[^{_CJK}]+")
_IS_CJK = re.compile(f"[{_CJK}]")
_EDGE = ".-/:#@+_"


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFD", text.casefold())
    return unicodedata.normalize("NFKC", "".join(c for c in decomposed if not unicodedata.combining(c)))


def terms(text: str) -> list[str]:
    out = []
    for run in _RUN.findall(_fold(text)):
        run = run.strip(_EDGE)
        words = _WORD.findall(run)
        if words and words != [run]:
            out.append("~" + run)
        for word in words:
            for part in _SEGMENT.findall(word):
                if _IS_CJK.match(part):
                    out.extend(part[i:i + 2] for i in range(max(1, len(part) - 1)))
                    continue
                out.append(part)
                if len(part) > 5 and part.isalpha():
                    out.append(">" + part[:5])
    return out


def _index(term: str) -> int:
    return int.from_bytes(hashlib.blake2b(term.encode("utf-8"), digest_size=4).digest(), "big")


def encode(text: str, query: bool = False) -> dict:
    counts = Counter(_index(t) for t in terms(text))
    length = sum(counts.values())
    norm = K1 * (1 - B + B * length / AVERAGE_LENGTH)
    indices = sorted(counts)
    values = [1.0 if query else counts[i] * (K1 + 1) / (counts[i] + norm) for i in indices]
    return {"indices": indices, "values": values}
