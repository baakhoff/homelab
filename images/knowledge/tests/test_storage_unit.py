"""Offline unit tests for knowledge.storage: pure functions, no stores, no network."""

import math
import os
import re
import struct
import subprocess
import sys

import pytest

import knowledge.storage.store as store_module
from knowledge.storage import EMBEDDING_MODEL, Store, StoreError, StoreInvalid, fingerprint, sparse
from knowledge.storage.common import unit_vector
from knowledge.storage.store import embed_input, passage_key, point_id, prepare, read_config

MIB = 1 << 20

DOC = {
    "source": "outline",
    "id": "doc-1",
    "title": "Boiler manual",
    "text": "Bleed the radiators before winter.",
    "url": "/doc/boiler-manual-abc123",
    "updated_at": "2026-12-01T10:00:00Z",
}
FIELDS = ("source", "id", "title", "text", "url", "updated_at")


# --- fingerprint -----------------------------------------------------------------------------

def test_fingerprint_is_sha256_hex_and_ignores_chunks():
    value = fingerprint(DOC)
    assert re.fullmatch(r"[0-9a-f]{64}", value)
    assert fingerprint({**DOC, "chunks": ["anything"]}) == value


@pytest.mark.parametrize("field", FIELDS)
def test_fingerprint_covers_every_adapter_field(field):
    assert fingerprint({**DOC, field: DOC[field] + "x"}) != fingerprint(DOC)


def test_fingerprint_is_unambiguous_across_field_boundaries():
    left = {**DOC, "title": "ab", "text": "c"}
    right = {**DOC, "title": "a", "text": "bc"}
    assert fingerprint(left) != fingerprint(right)


@pytest.mark.parametrize("doc", [
    {k: v for k, v in DOC.items() if k != "url"},
    {**DOC, "updated_at": None},
    {**DOC, "text": b"bytes"},
    "not a dict",
])
def test_fingerprint_rejects_missing_or_non_string_fields(doc):
    with pytest.raises(StoreInvalid):
        fingerprint(doc)


class _NoHashing:
    @staticmethod
    def sha256(*args):
        raise AssertionError("hashed an oversized text")


@pytest.mark.parametrize("text", ["x" * (MIB + 1), "é" * (MIB // 2) + "x", "😀" * (MIB // 4) + "x", "x" * (4 * MIB)])
def test_text_over_one_mib_is_rejected_before_hashing(monkeypatch, text):
    monkeypatch.setattr(store_module, "hashlib", _NoHashing)
    with pytest.raises(StoreInvalid):
        fingerprint({**DOC, "text": text})
    with pytest.raises(StoreInvalid):
        prepare("outline", {**DOC, "text": text, "chunks": ["c"]})


@pytest.mark.parametrize("text", ["x" * MIB, "é" * (MIB // 2), "😀" * (MIB // 4)])
def test_text_of_exactly_one_mib_is_accepted(text):
    assert re.fullmatch(r"[0-9a-f]{64}", fingerprint({**DOC, "text": text}))


# --- sparse BM25 terms -------------------------------------------------------------------------

def test_terms_fold_case_and_diacritics_across_scripts():
    terms = set(sparse.terms("Café ZÜRICH Čačak Ёлка"))
    assert {"cafe", "zurich", "cacak", "елка"} <= terms


def test_terms_keep_exact_identifiers_and_their_parts():
    terms = sparse.terms("See INV-2024-0042, pg_dump and v1.16.3.")
    for term in ("~inv-2024-0042", "inv", "2024", "0042", "~pg_dump", "pg", "dump", "~v1.16.3"):
        assert term in terms
    assert "~see" not in terms and "~and" not in terms


def test_terms_add_prefix_stems_so_inflected_forms_meet():
    assert ">докум" in sparse.terms("документы") and ">докум" in sparse.terms("документов")
    assert ">invoi" in sparse.terms("invoices") and ">invoi" in sparse.terms("invoiced")
    assert not [t for t in sparse.terms("pump 2024 abc123") if t.startswith(">")]


def test_terms_split_cjk_runs_into_bigrams():
    terms = sparse.terms("東京都庁 and 서울")
    assert {"東京", "京都", "都庁", "서울", "and"} <= set(terms)
    assert "東京都庁" not in terms


def test_encode_document_follows_bm25_saturation():
    vector = sparse.encode("alpha alpha beta")
    assert len(vector["indices"]) == len(set(vector["indices"])) == 2
    assert vector["indices"] == sorted(vector["indices"])
    assert all(0 <= i < 2**32 for i in vector["indices"])
    by_term = dict(zip(vector["indices"], vector["values"]))
    alpha, beta = (by_term[sparse.encode(t, query=True)["indices"][0]] for t in ("alpha", "beta"))
    k1, b, avg, length = 1.2, 0.75, 256.0, 3
    norm = k1 * (1 - b + b * length / avg)
    assert math.isclose(alpha, 2 * (k1 + 1) / (2 + norm))
    assert math.isclose(beta, 1 * (k1 + 1) / (1 + norm))


def test_encode_query_uses_unit_weights_and_empty_text_is_empty():
    assert sparse.encode("alpha alpha beta", query=True)["values"] == [1.0, 1.0]
    assert sparse.encode("... --- !!!") == {"indices": [], "values": []}


def test_encode_indices_do_not_depend_on_python_hash_seed():
    code = "from knowledge.storage import sparse; print(sparse.encode('Invoice INV-7 Ёлка')['indices'])"
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    outputs = {
        subprocess.run([sys.executable, "-B", "-c", code], cwd=root, capture_output=True, text=True, check=True,
                       env={**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": root}).stdout
        for seed in ("1", "2", "3")
    }
    assert len(outputs) == 1 and outputs.pop().startswith("[")


# --- document preparation ------------------------------------------------------------------------

GOOD = {**DOC, "chunks": ["Bleed the radiators.", "Check the pressure.", "Bleed the radiators."]}


def test_prepare_returns_metadata_row_and_one_point_per_distinct_chunk():
    item = prepare("outline", GOOD)
    assert item.row == ("doc-1", "Boiler manual", "/doc/boiler-manual-abc123", "2026-12-01T10:00:00Z", fingerprint(DOC))
    assert [chunk for _, chunk in item.points] == ["Bleed the radiators.", "Check the pressure."]
    expected = passage_key(EMBEDDING_MODEL, "outline", "doc-1", "Boiler manual", "Bleed the radiators.")
    assert item.points[0][0] == expected


def test_prepare_skips_documents_without_chunks():
    assert prepare("outline", {**GOOD, "chunks": []}) is None


@pytest.mark.parametrize("change", [
    {"extra": "x"},
    {"source": "paperless"},
    {"id": ""}, {"id": "a" * 129}, {"id": "a/b"}, {"id": "a b"}, {"id": "é"},
    {"title": "t" * 257}, {"title": 3},
    {"url": "relative"}, {"url": "//host/path"}, {"url": "/a/../b"}, {"url": "/a/./b"}, {"url": "/a?b"},
    {"url": "/a#b"}, {"url": "/a%2e"}, {"url": "/a\\b"}, {"url": "/a b"}, {"url": "/é"}, {"url": "/a\x00"},
    {"url": "/" + "a" * 2048},
    {"updated_at": "2" * 41}, {"updated_at": None}, {"updated_at": "yesterday"}, {"updated_at": "<b>2026</b>"},
    {"updated_at": "2026-12-01T10:00:00Z\n"}, {"updated_at": "\u0662\u0660\u0662\u0666-12-01"},
    {"updated_at": "2026-02-30"}, {"updated_at": "2026-13-01"}, {"updated_at": "2026-99-39T87:99:99Z"},
    {"updated_at": "2026-12-01T24:00:00Z"}, {"updated_at": "2026-12-01T10:60Z"}, {"updated_at": "2026-12-01T10:00:60Z"},
    {"updated_at": "2026-12-01T10:00:00+24:00"}, {"updated_at": "0000-01-01"}, {"updated_at": "2026-12-01Z"},
    {"text": "x" * (MIB + 1)}, {"text": "\ud800"},
    {"chunks": "not a list"}, {"chunks": [""]}, {"chunks": ["   "]}, {"chunks": ["x" * 1601]}, {"chunks": [7]},
    {"chunks": ["\ud800"]},
])
def test_prepare_rejects_invalid_documents(change):
    with pytest.raises(StoreInvalid):
        prepare("outline", {**GOOD, **change})


def test_prepare_rejects_missing_keys():
    with pytest.raises(StoreInvalid):
        prepare("outline", {k: v for k, v in GOOD.items() if k != "chunks"})


def test_prepare_accepts_contract_edges():
    edge = {**GOOD, "id": "A-z_0.9" + "x" * 121, "title": "", "url": "", "updated_at": "",
            "text": "é" * (MIB // 2), "chunks": ["y" * 1600]}
    assert prepare("outline", edge).points[0][1] == "y" * 1600


@pytest.mark.parametrize("value", ["2026-12-01", "2026-12-01T10:00Z", "2026-12-01T10:00:00.123456+01:00",
                                   "2026-12-01 10:00:00", "2026-12-01T10:00:00.123456789-0530", "2028-02-29",
                                   "2026-12-31T23:59:59+14:00", "0001-01-01T00:00:00-23:59"])
def test_prepare_accepts_iso_timestamps(value):
    assert prepare("outline", {**GOOD, "updated_at": value}).row[3] == value


def test_passage_keys_change_with_model_source_document_title_and_chunk():
    base = ("m", "outline", "doc-1", "Title", "chunk")
    keys = {passage_key(*base)}
    for position in range(len(base)):
        changed = list(base)
        changed[position] += "x"
        keys.add(passage_key(*changed))
    assert len(keys) == len(base) + 1
    assert passage_key(*base) == passage_key(*base)


def test_point_ids_are_owned_by_one_generation():
    key, other = passage_key("m", "outline", "d", "T", "chunk"), passage_key("m", "outline", "d", "T", "other")
    ids = {point_id(k, g) for k in (key, other) for g in (1, 2, 3, 2**40)}
    assert len(ids) == 8 and point_id(key, 2) == point_id(key, 2) and key not in ids


# --- vectors -------------------------------------------------------------------------------------

def _f32(x):
    return struct.unpack("<f", struct.pack("<f", x))[0]


@pytest.mark.parametrize("raw", [
    [1e40] + [0.0] * 3071, [1e-50] + [0.0] * 3071, [1e308] * 3072, [5e-324] * 3072, [1] * 3072,
    [3.0, -4.0] + [0.0] * 3070, [(-1) ** i * (i + 1) for i in range(3072)], tuple([0.25] * 3072),
])
def test_unit_vector_normalizes_in_binary64_then_narrows_to_binary32(raw):
    vector = unit_vector(raw)
    assert isinstance(vector, list) and len(vector) == 3072
    assert all(type(x) is float and math.isfinite(x) and _f32(x) == x for x in vector)
    assert math.isclose(math.fsum(x * x for x in vector), 1.0, rel_tol=1e-5)


def test_unit_vector_keeps_direction():
    assert unit_vector([3.0, -4.0] + [0.0] * 3070)[:3] == [_f32(0.6), _f32(-0.8), 0.0]
    assert unit_vector([1e-50] + [0.0] * 3071)[:2] == [1.0, 0.0]


@pytest.mark.parametrize("raw", [
    [0.0] * 3072, [-0.0] * 3072, [10 ** 400] + [0.0] * 3071, [math.inf] + [0.0] * 3071, [math.nan] + [1.0] * 3071,
    [True] * 3072, ["1"] * 3072, [0.1] * 3071, [0.1] * 3073, "x" * 3072, None, {i: 0.1 for i in range(3072)},
    [[0.1]] * 3072,
])
def test_unit_vector_rejects_what_cannot_be_stored(raw):
    assert unit_vector(raw) is None


def test_embed_input_prefixes_title_within_provider_bounds():
    assert embed_input("", "chunk") == "chunk"
    assert embed_input("Title", "chunk") == "Title\n\nchunk"
    worst = embed_input("😀" * 256, "😀" * 1600)
    assert len(worst) <= 2048 and len(worst.encode("utf-8")) <= 8000


# --- configuration -------------------------------------------------------------------------------

ENV = {
    "PGHOST": "postgres.knowledge.svc.cluster.local",
    "PGPORT": "5432",
    "PGDATABASE": "knowledge",
    "PGUSER": "knowledge",
    "PGPASSWORD": "synthetic-password",
    "QDRANT_URL": "http://qdrant.knowledge.svc.cluster.local:6333",
    "QDRANT_API_KEY": "synthetic-key",
}


def test_read_config_accepts_contract_values():
    pg, (url, key) = read_config(ENV)
    assert pg == {"host": "postgres.knowledge.svc.cluster.local", "port": 5432, "dbname": "knowledge",
                  "user": "knowledge", "password": "synthetic-password"}
    assert (url, key) == ("http://qdrant.knowledge.svc.cluster.local:6333", "synthetic-key")


def test_read_config_defaults_port_and_drops_trailing_slash():
    env = {k: v for k, v in ENV.items() if k != "PGPORT"}
    pg, (url, _) = read_config({**env, "QDRANT_URL": "https://127.0.0.1:6334/"})
    assert pg["port"] == 5432 and url == "https://127.0.0.1:6334"


@pytest.mark.parametrize("key", [k for k in ENV if k != "PGPORT"])
def test_read_config_requires_each_variable(key):
    with pytest.raises(StoreError, match=key):
        read_config({k: v for k, v in ENV.items() if k != key})


@pytest.mark.parametrize("key,value", [
    ("PGHOST", "host/x"), ("PGHOST", "/tmp/socket"), ("PGHOST", "a b"),
    ("PGPORT", "0"), ("PGPORT", "65536"), ("PGPORT", "5432x"), ("PGPORT", "\uff15\uff14\uff13\uff12"),
    ("PGDATABASE", "know ledge"), ("PGUSER", "a;b"),
    ("QDRANT_URL", "ftp://qdrant:6333"), ("QDRANT_URL", "http://user:pw@qdrant:6333"),
    ("QDRANT_URL", "http://qdrant:6333/path"), ("QDRANT_URL", "http://qdrant:6333?q=1"),
    ("QDRANT_URL", "http://qdrant:6333#f"), ("QDRANT_URL", "http://:6333"), ("QDRANT_URL", "http://qdrant:99999"),
    ("QDRANT_URL", "qdrant:6333"),
    ("QDRANT_API_KEY", "secret value"), ("QDRANT_API_KEY", "secret\nvalue"),
])
def test_read_config_rejects_unsafe_values_without_echoing_them(key, value):
    with pytest.raises(StoreError) as caught:
        read_config({**ENV, key: value})
    assert key in str(caught.value) and value not in str(caught.value)


def test_store_reads_environment_on_construction(monkeypatch):
    for key in ENV:
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(StoreError, match="PGHOST"):
        Store()
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    store = Store()
    with pytest.raises(StoreError, match="not open"):
        store.status(["outline"])
