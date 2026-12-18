"""Passages: the one deterministic path from a source document to indexed text.

Sync indexes what prepare() returns and the API regenerates it from the
live document, so both tests below and the API's verification depend on it
being a pure function of the six adapter fields.
"""
import itertools
import random
import re

import pytest

from knowledge import passages
from knowledge.passages import MAX_PASSAGE_CHARS, check_document, chunk, clean, prepare
from knowledge.storage import StoreInvalid, store


def doc(**fields):
    base = {"source": "outline", "id": "doc-1", "title": "Synthetic note", "text": "Body text.",
            "url": "/doc/synthetic-note-1", "updated_at": "2026-12-01T10:00:00Z"}
    return {**base, **fields}


# -- the adapter contract ---------------------------------------------------

def test_a_conforming_document_passes():
    check_document(doc(), "outline")


@pytest.mark.parametrize("change", [
    {"id": ""}, {"id": "a" * 129}, {"id": "a/b"}, {"id": "a b"}, {"id": "\u0434\u043e\u043a"},
    {"title": "t" * 257}, {"title": 3},
    {"url": "doc/1"}, {"url": "//host/doc"}, {"url": "/a/../b"}, {"url": "/a/./b"}, {"url": "/a?b=1"},
    {"url": "/a#b"}, {"url": "/a%2e"}, {"url": "/a\\b"}, {"url": "https://x/a"}, {"url": "/a b"},
    {"url": "/a//b"}, {"url": "/" + "a" * 1024},
    {"updated_at": "yesterday"}, {"updated_at": "2026-12-01T10:00:00.000000000000000000000000000+00:00"},
    {"text": "x" * (1024 * 1024 + 1)}, {"text": "\ud800"}, {"source": "paperless"},
])
def test_a_document_outside_the_contract_is_refused(change):
    with pytest.raises(ValueError):
        check_document(doc(**change), "outline")


def test_extra_or_missing_keys_are_refused():
    with pytest.raises(ValueError):
        check_document({**doc(), "owner": "x"}, "outline")
    partial = doc()
    del partial["url"]
    with pytest.raises(ValueError):
        check_document(partial, "outline")


def test_empty_url_and_timestamp_are_allowed():
    check_document(doc(url="", updated_at="", title=""), "outline")


# Forms datetime.fromisoformat takes but the store refuses; the store's rule is the one rule.
STORE_REFUSES = [
    "2026-12-01T10:00:00+00:99", "2026-12-01T10:00:00+01", "2026-12-01T10:00:00+01:00:30", "20261201",
    "2026-W48-2", "2026-12-01T10", "2026-12-01T1000", "2026-12-01T10:00:00,5Z", "2026-12-01t10:00:00",
    "2026-12-01T10:00:00.1234567890Z",
]
EVERY_BOUNDARY_ACCEPTS = [
    "", "2026-12-01", "2026-12-01 10:00", "2026-12-01T10:00:00Z", "2026-12-01T10:00:00-0530",
    "2026-12-01T10:00:00.123456789+01:00", "2026-12-31T23:59:59+23:59", "2028-02-29",
    "2026-12-17T21:39:44Z",  # the shape of the store's UTC synced_at
]


@pytest.mark.parametrize("stamp", STORE_REFUSES + EVERY_BOUNDARY_ACCEPTS)
def test_the_contract_and_the_store_accept_the_same_timestamps(stamp):
    sample = doc(updated_at=stamp)
    try:
        check_document(sample, "outline")
    except passages.ContractError:
        checked = False
    else:
        checked = True
    try:
        prepared = store.prepare("outline", {**sample, "chunks": ["Body text."]})
    except StoreInvalid:
        stored = False
    else:
        stored = prepared is not None and prepared.row[3] == stamp
    assert (checked, stored, passages.valid_timestamp(stamp)) == (stamp in EVERY_BOUNDARY_ACCEPTS,) * 3


def test_the_refusal_never_carries_document_content():
    with pytest.raises(ValueError) as caught:
        check_document(doc(id="canary secret"), "outline")
    assert "canary" not in str(caught.value)


# -- chunking ---------------------------------------------------------------

def words(text):
    return re.findall(r"\w+", text)


def covered(body, result):
    """Every word of body, in order, is inside some passage: nothing is lost."""
    joined = "\n".join(result)
    return all(w in joined for w in words(body))


def test_a_short_note_is_one_passage_led_by_its_title():
    assert chunk("Synthetic note", "Body text.") == ["Synthetic note\n\nBody text."]


def test_blank_text_gives_no_passages():
    assert chunk("Title only", "  \n\n\t ") == []


def test_heading_paths_lead_each_section_and_empty_sections_are_skipped():
    text = "Intro line.\n\n# Setup\n\n## Network\n\nUse the bridge.\n\n## Empty\n\n# Usage\n\nRun it."
    assert chunk("Guide", text) == [
        "Guide\n\nIntro line.",
        "Guide \u203a Setup \u203a Network\n\nUse the bridge.",
        "Guide \u203a Usage\n\nRun it.",
    ]


def test_a_leading_heading_equal_to_the_title_is_not_repeated():
    assert chunk("Guide", "# Guide\n\nHello.") == ["Guide\n\nHello."]


def test_hashes_inside_a_code_fence_are_not_headings():
    text = "# Script\n\n```sh\n# not a heading\necho ok\n```\n\nAfter."
    assert chunk("T", text) == ["T \u203a Script\n\n```sh\n# not a heading\necho ok\n```\n\nAfter."]


def test_untitled_text_has_no_header():
    assert chunk("", "Just text.") == ["Just text."]


def test_long_text_is_split_within_the_limit_without_losing_the_tail():
    body = " ".join(f"Sentence number {i} talks about item{i}." for i in range(600)) + " FINAL-TAIL-WORD."
    result = chunk("Long", body)
    assert len(result) > 5
    assert all(len(p) <= MAX_PASSAGE_CHARS for p in result)
    assert all(p.startswith("Long\n\n") for p in result)
    assert "FINAL-TAIL-WORD." in result[-1]
    assert covered(body, result)


def test_consecutive_passages_of_one_section_overlap():
    body = " ".join(f"Fact {i} is stated here." for i in range(400))
    result = chunk("", body)
    for left, right in zip(result, result[1:]):
        assert left[-40:].split()[-1] in right[:400]


def test_splits_prefer_paragraph_then_sentence_boundaries():
    paragraph = "A" * 900 + "."
    body = "\n\n".join([paragraph, paragraph.replace("A", "B"), paragraph.replace("A", "C")])
    result = chunk("", body)
    assert result[0] == paragraph
    assert [p[-1] for p in result] == [".", ".", "."]


def test_text_without_spaces_is_hard_split_and_fully_kept():
    body = "".join(chr(0x4E00 + i) for i in range(6000))  # CJK text with no whitespace at all
    result = chunk("CJK", body)
    assert all(len(p) <= MAX_PASSAGE_CHARS for p in result)
    assert "".join(p.removeprefix("CJK\n\n") for p in result) == body


def test_russian_text_splits_on_sentence_ends():
    sentence = "\u042d\u0442\u043e \u043f\u0440\u0435\u0434\u043b\u043e\u0436\u0435\u043d\u0438\u0435 \u043d\u043e\u043c\u0435\u0440 {}. "
    body = "".join(sentence.format(i) for i in range(200))
    result = chunk("\u0417\u0430\u043c\u0435\u0442\u043a\u0430", body)
    assert len(result) > 1
    assert all(len(p) <= MAX_PASSAGE_CHARS for p in result)
    assert all(p.rstrip().endswith(".") for p in result)
    assert covered(body, result)


def test_repeated_passages_in_one_document_are_kept_once():
    text = "# A\n\nSame words.\n\n# A\n\nSame words."
    assert chunk("T", text) == ["T \u203a A\n\nSame words."]


def test_a_very_long_title_and_heading_path_are_capped():
    text = "".join(f"{'#' * level} {'H' * 300}\n\n" for level in range(1, 7)) + "Body."
    (only,) = chunk("T" * 256, text)
    header, body = only.split("\n\n")
    assert len(header) <= passages.MAX_HEADER_CHARS and header.endswith("\u2026")
    assert body == "Body."


def test_chunking_is_deterministic():
    text = "# A\n\n" + "word " * 2000
    assert chunk("T", text) == chunk("T", text)


def test_random_markdown_keeps_every_word_within_the_limit():
    import random
    rng = random.Random(7)
    vocabulary = ["alpha", "\u0431\u0435\u0442\u0430", "gamma.", "delta,", "\u7d22\u5f15", "x" * 40, "\n", "\n\n", "- item"]
    for _ in range(30):
        parts = []
        for _ in range(rng.randrange(1, 40)):
            parts.append("#" * rng.randrange(1, 7) + " " + rng.choice(vocabulary[:5]) + "\n\n")
            parts.append(" ".join(rng.choice(vocabulary) for _ in range(rng.randrange(0, 600))) + "\n\n")
        text = "".join(parts)
        result = chunk("Random", text)
        assert all(0 < len(p) <= MAX_PASSAGE_CHARS for p in result)
        assert covered(text, result)


# -- cleaning ---------------------------------------------------------------

def test_urls_lose_credentials_query_and_fragment():
    text = "See https://user:pw" + "@files.example/a/b?sig=abc123&x=1#frag and [doc](http://wiki.example/p?t=9)."
    assert clean(text) == "See https://files.example/a/b and [doc](http://wiki.example/p)."


def test_a_plain_url_is_kept():
    assert clean("Go to https://wiki.example/guide/setup now.") == "Go to https://wiki.example/guide/setup now."


def test_images_keep_their_alt_text_and_inline_data_is_dropped():
    text = "![Rack photo](/api/attachments/1?key=k) and <img src=\"data:image/png;base64,iVBORw0KGgo=\">"
    assert clean(text) == "Rack photo and <img src=\"\">"


@pytest.mark.parametrize("uri", [
    "data:text/plain,plain-canary",
    "data:text/plain;charset=UTF-8,percent%20canary%2C%29",
    "data:,default-media-type-canary",
    "data:;charset=UTF-8,default-type-with-parameter-canary",
    "data:;base64,QUJDRA==",
    "DATA:application/octet-stream;BASE64,QUJDRA==",
    "data:text/plain,plain(canary)tail",
])
def test_inline_data_uris_go_from_titles_and_bodies(uri):
    sample = doc(title=f"Memo {uri} continues", text=f'Before <a href="{uri}">link</a> and ![alt]({uri}) after.')
    prepared = prepare(sample)
    assert prepared.passages == ['Memo continues\n\nBefore <a href="">link</a> and alt after.']
    assert prepared.title == "Memo continues"


def test_data_uri_cleaning_keeps_prose_and_respects_inline_delimiters():
    assert clean("Data: field labels, metadata:spec, https://files.example/data:text/plain,example") == (
        "Data: field labels, metadata:spec, https://files.example/data:text/plain,example"
    )
    assert clean("Read [it](data:text/plain,one%20two) then continue.") == "Read [it]() then continue."


# -- Markdown images: one line, leftmost first, linear work ------------------

# The rule the image scan keeps: the single-line pattern this module used to apply.
IMAGE_RULE = re.compile(r"!\[([^\]\n]*)\]\([^)\n]*\)")


def by_rule(text):
    return IMAGE_RULE.sub(r"\1", text)


class Counted(str):
    """A str that counts the characters its find() calls pass over before an answer."""

    calls: int
    scanned: int

    def find(self, sub, start=0, end=None):
        found = super().find(sub, start, end)
        self.calls += 1
        self.scanned += (found if found >= 0 else len(self) if end is None else end) - start
        return found

    def __new__(cls, value):
        text = super().__new__(cls, value)
        text.calls = text.scanned = 0
        return text


def test_the_image_scan_matches_the_rule_on_every_short_text():
    texts = ("".join(p) for n in range(7) for p in itertools.product("![]()\nx", repeat=n))
    assert [t for t in texts if passages._strip_images(t) != by_rule(t)] == []


def test_the_image_scan_matches_the_rule_on_longer_mixed_text():
    rng = random.Random(476)
    pieces = ["!", "[", "]", "(", ")", "\n", "x", " ", "\u00e9", "![", "](", "![a](b)", "![a]", "]("]
    texts = ["".join(rng.choice(pieces) for _ in range(rng.randrange(48))) for _ in range(3000)]
    assert [t for t in texts if passages._strip_images(t) != by_rule(t)] == []


@pytest.mark.parametrize(("unit", "tail", "expected"), [
    pytest.param("![", "", lambda text: text, id="openers-without-bracket"),
    pytest.param("![a](", "", lambda text: text, id="targets-without-close"),
    pytest.param("![a]", "", lambda text: text, id="alts-without-target"),
    pytest.param("![a](x", "", lambda text: text, id="unterminated-targets"),
    pytest.param("![\n", "", lambda text: text, id="openers-on-many-lines"),
    pytest.param("![", "](x)", lambda text: text[2:-4], id="one-image-of-openers"),
    pytest.param("![a](x)", "", lambda text: "a" * (len(text) // 7), id="adjacent-images"),
])
def test_the_image_scan_passes_over_each_character_a_bounded_number_of_times(unit, tail, expected):
    for repeat in (1024, 4096):
        text = Counted(unit * repeat + tail)
        assert passages._strip_images(text) == expected(str(text))
        assert text.calls > 0  # the scan searched this very text, so the count is its work
        assert text.scanned <= 4 * len(text)


def test_clean_strips_images_with_the_bounded_scan(monkeypatch):
    scan, work = passages._strip_images, []

    def counted(text):
        text = Counted(text)
        out = scan(text)
        work.append((text.calls, text.scanned, len(text)))
        return out
    monkeypatch.setattr(passages, "_strip_images", counted)
    assert clean("![a](x) " + "![" * 2048) == "a " + "![" * 2048
    (calls, scanned, size), = work
    assert calls > 0 and scanned <= 4 * size


@pytest.mark.parametrize(("text", "cleaned"), [
    ("![Rack](/a.png)![Shelf](/b.png)", "RackShelf"),
    ("![a](x) and ![b](y)", "a and b"),
    ("![](/a.png) caption", "caption"),
    ("![![inner](a)](b)", "![inner](b)"),  # leftmost match; its output is not scanned again
    ("!![a](b)", "!a"),
    ("![alt](/a.png", "![alt](/a.png"),
    ("![alt]/a.png)", "![alt]/a.png)"),
    ("![alt] (/a.png)", "![alt] (/a.png)"),
    ("![alt\n](/a.png)", "![alt\n](/a.png)"),
    ("![alt](/a\n.png)", "![alt](/a\n.png)"),
    ("![a](https://user:pw@files.example/p?sig=1) [b](https://wiki.example/q?t=2)", "a [b](https://wiki.example/q)"),
    ("![x](data:image/png;base64,iVBORw0KGgo=) after", "x after"),
])
def test_images_become_their_alt_text_only_when_complete_on_one_line(text, cleaned):
    assert clean(text) == cleaned


def test_images_in_title_and_body_are_cleaned_alike():
    prepared = prepare(doc(title="![Logo](/l.png) Manual", text="![a](/x.png)![b](/y.png) text"))
    assert (prepared.title, prepared.passages) == ("Logo Manual", ["Logo Manual\n\nab text"])


def test_control_characters_go_and_unicode_is_composed():
    assert clean("Cafe\u0301\x00\x07 ok\t\n") == "Caf\u00e9 ok"


# -- what is excluded -------------------------------------------------------

# Synthetic credential shapes, assembled at run time so that no secret
# scanner reading this file mistakes a fixture for a leak.
@pytest.mark.parametrize("text", [
    "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----",
    "key " + "AKIA" + "ABCDEFGHIJKLMNOP" + " here",
    "token " + "gh" + "p_" + "a1" * 18,
    "github" + "_pat_" + "A1_" * 22,
    "bot 1234567890:" + "A" * 35,
    "header " + ".".join(["ey" + "JhbGciOiJIUzI1NiJ9", "ey" + "JzdWIiOiIxMjM0NTY3ODkwIn0", "abcdefghijklmnop"]),
    "OPENROUTER_API_KEY=" + "sk-or-v1-" + "0a" * 20,
    "password" + ": " + "Tr0ub4dor&3xyz",
    "db_password" + " = '" + "hunter2hunter2X'",
    "\u043f\u0430\u0440\u043e\u043b\u044c: " + "Qwerty12345678",
    "AGE-SECRET-KEY-1" + "Q" * 58,
    "xox" + "b-1234567890-abcdefghij",
])
def test_records_holding_common_secrets_are_excluded(text):
    result = prepare(doc(text=f"Intro.\n\n{text}\n\nOutro."))
    assert (result.reason, result.passages) == ("secret", [])


@pytest.mark.parametrize("title", ["Passwords", "  recovery codes ", "API keys", "\u041f\u0430\u0440\u043e\u043b\u0438"])
def test_records_titled_as_secret_stores_are_excluded(title):
    assert prepare(doc(title=title)).reason == "secret"


@pytest.mark.parametrize(("title", "text"), [
    ("Secrets management with SOPS", "Secrets are encrypted before commit; the password is in the vault."),
    ("Login", "Reset your password: open the settings page."),
    ("API", "The API key is created in the admin panel, never shared."),
    ("Links", "Download https://files.example/f.zip?X-Amz-Signature=abcdef0123456789abcdef0123456789"),
    ("Build", "Version 1.2.3 of sk-learn and commit 0123456789abcdef0123456789abcdef01234567."),
])
def test_ordinary_text_about_secrets_is_not_excluded(title, text):
    result = prepare(doc(title=title, text=text))
    assert result.reason is None and result.passages


def test_a_signed_link_is_indexed_without_its_signature():
    result = prepare(doc(text="Get https://files.example/f.zip?X-Amz-Signature=abc0123456789"))
    assert result.passages == ["Synthetic note\n\nGet https://files.example/f.zip"]


@pytest.mark.parametrize(("raw", "title"), [
    ("\u0344" * 140 + " https://files.example/test?hint=title-canary",
     "\u0308\u0301" * (passages.MAX_TITLE_CHARS // 2)),
    # On normalization the userinfo straddles the limit. A premature cut loses its terminating @.
    ("\u0344" * 110 + " https://" + "user-info-canary-" * 3 + "@files.example/test?hint=title-canary",
     "\u0308\u0301" * 110 + " https://files.example/test"),
])
def test_normalization_that_expands_a_title_still_gives_one_bounded_title(raw, title):
    sample = doc(title=raw)
    check_document(sample, "outline")
    (passage,) = prepare(sample).passages
    assert passage == f"{title}\n\nBody text."
    stored = store.prepare("outline", {**sample, "chunks": [passage]})
    assert stored is not None and stored.title == stored.row[1] == title
    assert stored.row[-1] == store.fingerprint(sample)


def test_title_exclusion_still_checks_beyond_the_display_bound():
    sample = doc(title="\u0344" * 140 + " password: " + "Synthetic12345")
    assert prepare(sample).reason == "secret"


def test_an_empty_record_is_reported_as_empty():
    assert prepare(doc(text="\n# Heading only\n")).reason == "empty"


def test_a_record_cut_into_too_many_passages_is_excluded():
    text = "".join(f"# H{i}\n\nline {i}\n\n" for i in range(passages.MAX_PASSAGES_PER_DOCUMENT + 1))
    assert prepare(doc(text=text)) == passages.Prepared([], "too_many_passages")


def test_prepare_is_chunk_of_the_cleaned_text():
    sample = doc(title="Gu\u0131de", text="# A\n\nSee https://x.example/p?q=1 now.")
    assert prepare(sample) == passages.Prepared(chunk(sample["title"], clean(sample["text"])), None, sample["title"])
