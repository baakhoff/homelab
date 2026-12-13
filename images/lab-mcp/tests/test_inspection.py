"""files_inspect against small files made here: checksums, comparison and ZIP checks.

Run from images/lab-mcp:  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. uv run --no-project --python 3.13 --with-requirements requirements.txt --with pytest --with reportlab pytest -q -p no:cacheprovider tests/test_inspection.py
"""

import asyncio
import errno
import hashlib
import io
import json
import os
import struct
import threading
import warnings
import zipfile
import zlib

import pytest

from lab_mcp import core, inspection
from lab_mcp.core import ToolError


@pytest.fixture(autouse=True)
def workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "WORK", tmp_path)
    return tmp_path


def inspect(name, **kwargs):
    return asyncio.run(inspection.files_inspect(name, **kwargs))


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_an_ordinary_file_gets_its_size_and_sha256(workspace):
    data = b"plain text, not an archive\n" * 1000
    (workspace / "notes.txt").write_bytes(data)
    answer = inspect("notes.txt")
    assert f"notes.txt: {len(data)} bytes" in answer
    assert f"SHA-256 (calculated): {sha(data)}" in answer
    assert "no expected SHA-256 was given" in answer
    assert "not a ZIP archive" in answer and "contents were not verified" in answer


def test_a_matching_expected_sha256_is_reported_as_a_match(workspace):
    data = b"exact bytes"
    (workspace / "part.bin").write_bytes(data)
    answer = inspect("part.bin", sha256=f"  {sha(data).upper()}\n")
    assert "Comparison: matches the expected SHA-256" in answer
    assert "no expected SHA-256" not in answer


def test_a_different_expected_sha256_is_a_failure_with_both_values(workspace):
    data = b"downloaded, but cut short"
    (workspace / "part.bin").write_bytes(data)
    wrong = sha(b"the complete file")
    with pytest.raises(ToolError) as caught:
        inspect("part.bin", sha256=wrong)
    message = str(caught.value)
    assert "MISMATCH" in message
    assert f"Calculated: {sha(data)}" in message and f"Expected: {wrong}" in message


@pytest.mark.parametrize("given", ["", "   ", "abc", "g" * 64, "0" * 63, "0" * 65, "sha256:" + "0" * 64, "0" * 32 + " " + "0" * 32])
def test_an_empty_or_malformed_expected_sha256_is_refused_before_reading(workspace, given):
    with pytest.raises(ToolError) as caught:
        inspect("never-created.bin", sha256=given)
    message = str(caught.value)
    assert "sha256" in message and "64 hexadecimal" in message
    assert "no file" not in message


@pytest.mark.parametrize("given", ["../notes.txt", "sub/notes.txt", ".notes.txt", "notes?.txt", "notes.txt ", "n" * 151])
def test_a_name_that_is_not_an_exact_workspace_name_is_refused(workspace, given):
    for name in ("notes.txt", "notes_.txt", "n" * 150):
        (workspace / name).write_bytes(b"x")
    with pytest.raises(ToolError) as caught:
        inspect(given)
    assert "exact name" in str(caught.value)


@pytest.mark.parametrize("given", ["", "   ", "..", "/"])
def test_an_empty_or_unusable_name_is_refused(given):
    with pytest.raises(ToolError):
        inspect(given)


def test_a_missing_file_is_named_in_the_error(workspace):
    (workspace / "notes.txt").write_bytes(b"x")
    for given in ("other.txt", "NOTES.txt"):
        with pytest.raises(ToolError) as caught:
            inspect(given)
        assert f"no file named {given!r}" in str(caught.value)


def test_a_symbolic_link_is_not_followed(workspace, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "secret.txt"
    outside.write_bytes(b"not for reading")
    (workspace / "inside.txt").write_bytes(b"x")
    (workspace / "link.txt").symlink_to(outside)
    (workspace / "inner-link.txt").symlink_to(workspace / "inside.txt")
    for given in ("link.txt", "inner-link.txt"):
        with pytest.raises(ToolError) as caught:
            inspect(given)
        assert "symbolic link" in str(caught.value)
        assert sha(b"not for reading") not in str(caught.value)


def test_a_directory_or_pipe_is_refused_without_reading(workspace):
    (workspace / "folder.zip").mkdir()
    os.mkfifo(workspace / "pipe.bin")
    for given in ("folder.zip", "pipe.bin"):
        with pytest.raises(ToolError) as caught:
            inspect(given)
        assert "not a regular file" in str(caught.value)


def make_zip(members, compression=zipfile.ZIP_DEFLATED, **open_kwargs) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=compression) as archive:
        for name, data in members:
            if open_kwargs:
                with archive.open(name, "w", **open_kwargs) as member:
                    member.write(data)
            else:
                archive.writestr(name, data)
    return out.getvalue()


MODEL = [
    ("[Content_Types].xml", b"<Types/>"),
    ("3D/", b""),
    ("3D/3dmodel.model", b"<model>" + b"<vertex x='1'/>" * 4000 + b"</model>"),
    ("Metadata/thumbnails/plate 1.png", bytes(range(256)) * 40),
]


def member_lines(answer: str) -> list[str]:
    return [line for line in answer.splitlines() if line[:1].isdigit() and ". \"" in line]


@pytest.mark.parametrize("name", ["model.3mf", "bundle.zip", "bundle.ZIP", "download.bin"])
def test_an_archive_lists_every_member_with_size_and_sha256(workspace, name):
    data = make_zip(MODEL)
    (workspace / name).write_bytes(data)
    before = sorted((p.name, p.stat().st_mtime_ns) for p in workspace.iterdir())
    answer = inspect(name)
    assert f"{name}: {len(data)} bytes" in answer
    assert f"SHA-256 (calculated): {sha(data)}" in answer
    assert "ZIP check: passed" in answer and "4 members" in answer and "CRC-32" in answer
    assert "Nothing was extracted" in answer
    assert member_lines(answer) == [
        f"{index}. {json.dumps(member)} {len(content)} bytes {sha(content)}"
        for index, (member, content) in enumerate(MODEL, 1)
    ]
    assert sorted((p.name, p.stat().st_mtime_ns) for p in workspace.iterdir()) == before
    assert ("3MF" in answer) == name.endswith(".3mf")


def test_an_archive_and_an_expected_sha256_are_both_reported(workspace):
    data = make_zip(MODEL, compression=zipfile.ZIP_STORED)
    (workspace / "model.3mf").write_bytes(data)
    answer = inspect("model.3mf", sha256=sha(data))
    assert "Comparison: matches the expected SHA-256" in answer
    assert "ZIP check: passed" in answer


def test_an_empty_archive_passes_with_no_members(workspace):
    (workspace / "empty.zip").write_bytes(make_zip([]))
    answer = inspect("empty.zip")
    assert "ZIP check: passed" in answer and "0 members" in answer
    assert member_lines(answer) == []


def test_zip64_records_are_read(workspace):
    (workspace / "big-format.zip").write_bytes(make_zip([("a.txt", b"small"), ("b/c.txt", b"")], force_zip64=True))
    answer = inspect("big-format.zip")
    assert "ZIP check: passed" in answer
    assert member_lines(answer) == [f'1. "a.txt" 5 bytes {sha(b"small")}', f'2. "b/c.txt" 0 bytes {sha(b"")}']


def member_data_offset(data: bytes, name: str) -> tuple[int, int]:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        info = archive.getinfo(name)
    start = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
    return start, info.compress_size


def flip(data: bytes, at: int) -> bytes:
    return data[:at] + bytes([data[at] ^ 0x55]) + data[at + 1 :]


def assert_failed(name: str, data: bytes, *words: str, **kwargs) -> str:
    with pytest.raises(ToolError) as caught:
        inspect(name, **kwargs)
    message = str(caught.value)
    assert "ZIP check FAILED" in message
    assert f"SHA-256 (calculated from all {len(data)} bytes): {sha(data)}" in message
    assert "passed" not in message
    for word in words:
        assert word in message
    return message


@pytest.mark.parametrize("name", ["broken.zip", "broken.3mf", "BROKEN.3MF"])
@pytest.mark.parametrize("data", [b"", b"just text that is not an archive", b"PK\x03\x04 and then nothing"])
def test_a_zip_or_3mf_that_is_not_an_archive_fails(workspace, name, data):
    (workspace / name).write_bytes(data)
    assert_failed(name, data)


def test_a_file_that_starts_like_a_zip_but_is_broken_fails(workspace):
    data = make_zip(MODEL)[:-30]
    (workspace / "download.bin").write_bytes(data)
    assert_failed("download.bin", data)


def test_a_stored_member_with_changed_bytes_fails_its_crc(workspace):
    data = make_zip([("a.txt", b"hello world"), ("b.txt", b"fine")], compression=zipfile.ZIP_STORED)
    data = data.replace(b"hello world", b"hellO world")
    (workspace / "bundle.zip").write_bytes(data)
    assert_failed("bundle.zip", data, "CRC", "a.txt")


def test_a_damaged_deflate_member_fails(workspace):
    content = b"".join(b"line %d of the model\n" % n for n in range(5000))
    good = make_zip([("3D/3dmodel.model", content)])
    start, length = member_data_offset(good, "3D/3dmodel.model")
    data = flip(good, start + length // 2)
    (workspace / "model.3mf").write_bytes(data)
    assert_failed("model.3mf", data)


@pytest.mark.parametrize("keep", [0.5, 0.9])
def test_a_truncated_archive_fails(workspace, keep):
    good = make_zip(MODEL)
    data = good[: int(len(good) * keep)]
    (workspace / "model.3mf").write_bytes(data)
    assert_failed("model.3mf", data)


def test_a_failure_still_says_whether_the_expected_sha256_matched(workspace):
    data = make_zip([("a.txt", b"hello world")], compression=zipfile.ZIP_STORED).replace(b"hello", b"jello")
    (workspace / "bundle.zip").write_bytes(data)
    assert_failed("bundle.zip", data, "matches the expected SHA-256", sha256=sha(data))


def assert_unverified(name: str, data: bytes, *words: str) -> str:
    with pytest.raises(ToolError) as caught:
        inspect(name)
    message = str(caught.value)
    assert "ZIP check UNVERIFIED" in message and "not verified" in message
    assert f"SHA-256 (calculated from all {len(data)} bytes): {sha(data)}" in message
    assert "passed" not in message and "FAILED" not in message
    for word in words:
        assert word in message
    return message


def with_flag(data: bytes, bit: int) -> bytes:
    out = bytearray(data)
    for signature, at in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        start = out.find(signature)
        while start >= 0:
            out[start + at] |= bit
            start = out.find(signature, start + 4)
    return bytes(out)


@pytest.mark.parametrize("bit", [0x01, 0x40])
def test_an_encrypted_member_is_unverified(workspace, bit):
    data = with_flag(make_zip([("a.txt", b"secret")], compression=zipfile.ZIP_STORED), bit)
    (workspace / "locked.zip").write_bytes(data)
    assert_unverified("locked.zip", data, "encrypted", "member 1")


@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_a_member_in_another_compression_method_is_unverified(workspace, method):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("plain.txt", b"fine", compress_type=zipfile.ZIP_DEFLATED)
        archive.writestr("odd.bin", b"x" * 1000, compress_type=method)
    data = out.getvalue()
    (workspace / "mixed.3mf").write_bytes(data)
    assert_unverified("mixed.3mf", data, "member 2", f"method {method}", "stored and deflate")


@pytest.mark.parametrize("bad", [
    "../evil.txt", "a/../b.txt", "./a.txt", "a//b.txt", "/etc/passwd", "C:/x.txt", "c:x.txt", "a\\b.txt",
    "a\x1b[31mred.txt", "line\nbreak.txt", "tab\there.txt", "a\u202etxt.exe", "a\u200bb.txt", "a\u2028b.txt",
    "\x7f.txt", "n" * 1025,
])
def test_a_member_with_an_unsafe_name_fails(workspace, bad):
    data = make_zip([("fine.txt", b"ok"), (bad, b"payload")])
    (workspace / "names.zip").write_bytes(data)
    message = assert_failed("names.zip", data, "unsafe name", "member 2")
    assert not any(char in message for char in "\x1b\n\t\u202e\u200b\u2028\x7f")
    assert len(message) < 1200


def test_a_nul_byte_in_a_member_name_fails(workspace):
    data = make_zip([("aXb.txt", b"payload")]).replace(b"aXb.txt", b"a\x00b.txt")
    (workspace / "names.zip").write_bytes(data)
    message = assert_failed("names.zip", data, "unsafe name", "member 1")
    assert "\x00" not in message


def test_an_unsafe_unicode_path_field_fails(workspace):
    real = "../evil.txt".encode()
    extra = struct.pack("<HHB", 0x7075, 5 + len(real), 1) + struct.pack("<L", zlib.crc32(b"safe.txt")) + real
    info = zipfile.ZipInfo("safe.txt")
    info.extra = extra
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr(info, b"payload")
    data = out.getvalue()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.infolist()[0].filename == "../evil.txt"
    (workspace / "names.zip").write_bytes(data)
    assert_failed("names.zip", data, "unsafe name", "member 1")


@pytest.mark.parametrize("first, second", [
    ("model.txt", "model.txt"), ("Model.txt", "model.txt"), ("3D", "3D/"), ("caf\u00e9.txt", "cafe\u0301.txt"),
])
def test_members_whose_names_are_ambiguous_fail(workspace, first, second):
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        data = make_zip([(first, b"one"), ("other.txt", b"x"), (second, b"two")])
    (workspace / "dupes.3mf").write_bytes(data)
    assert_failed("dupes.3mf", data, "members 1 and 3", "same name")


def test_names_with_spaces_unicode_and_quotes_are_listed_unambiguously(workspace):
    members = [("plate 1.png", b"a"), ("\u043c\u043e\u0434\u0435\u043b\u044c.stl", b"b"), ('say "hi".txt', b"c")]
    (workspace / "names.zip").write_bytes(make_zip(members))
    assert member_lines(inspect("names.zip")) == [
        f'1. "plate 1.png" 1 bytes {sha(b"a")}',
        f'2. "\u043c\u043e\u0434\u0435\u043b\u044c.stl" 1 bytes {sha(b"b")}',
        f'3. "say \\"hi\\".txt" 1 bytes {sha(b"c")}',
    ]


def with_directory_field(data: bytes, index: int, at: int, value: int) -> bytes:
    """Overwrite a 4-byte field of the index-th central directory record."""
    out = bytearray(data)
    start = -1
    for _ in range(index):
        start = out.find(b"PK\x01\x02", start + 1)
    struct.pack_into("<L", out, start + at, value)
    return bytes(out)


def test_a_file_over_the_input_limit_is_not_read(workspace, monkeypatch):
    monkeypatch.setattr(inspection, "MAX_INPUT_BYTES", 100)
    (workspace / "fits.bin").write_bytes(b"x" * 100)
    assert "fits.bin: 100 bytes" in inspect("fits.bin")
    for name in ("big.bin", "big.zip"):
        (workspace / name).write_bytes(b"x" * 101)
        with pytest.raises(ToolError) as caught:
            inspect(name)
        message = str(caught.value)
        assert "101 bytes" in message and "limit of 100 bytes" in message and "nothing was checked" in message
        assert sha(b"x" * 101) not in message


def test_an_archive_with_too_many_members_is_unverified(workspace, monkeypatch):
    monkeypatch.setattr(inspection, "MAX_MEMBERS", 3)
    (workspace / "three.zip").write_bytes(make_zip([(f"{n}.txt", b"x") for n in range(3)]))
    assert "ZIP check: passed" in inspect("three.zip")
    data = make_zip([(f"{n}.txt", b"x") for n in range(4)])
    (workspace / "four.zip").write_bytes(data)
    assert_unverified("four.zip", data, "4 members", "limit is 3")


def test_an_archive_that_unpacks_to_too_much_is_unverified_before_reading(workspace, monkeypatch):
    monkeypatch.setattr(inspection, "MAX_UNPACKED_BYTES", 1000)
    (workspace / "fits.zip").write_bytes(make_zip([("a", b"\0" * 600), ("b", b"\0" * 400)]))
    assert "ZIP check: passed" in inspect("fits.zip")
    data = make_zip([("a", b"\0" * 600), ("b", b"\0" * 401)])
    (workspace / "bomb.zip").write_bytes(data)
    opened = []
    monkeypatch.setattr(zipfile.ZipFile, "open", lambda *args, **kwargs: opened.append(args) or pytest.fail("read"))
    assert_unverified("bomb.zip", data, "1001 bytes", "limit is 1000")
    assert opened == []


def test_a_large_central_directory_is_not_loaded(workspace, monkeypatch):
    monkeypatch.setattr(inspection, "MAX_DIRECTORY_BYTES", 300)
    data = make_zip([(f"member-{n:03}.txt", b"x") for n in range(20)])
    (workspace / "wide.zip").write_bytes(data)
    assert_unverified("wide.zip", data, "central directory", "300 bytes")


def test_a_member_that_claims_more_bytes_than_it_holds_fails(workspace):
    content = b"".join(b"row %d\n" % n for n in range(2000))
    good = make_zip([("3D/3dmodel.model", content)])
    data = with_directory_field(good, 1, 24, len(content) + 10)
    (workspace / "model.3mf").write_bytes(data)
    assert_failed("model.3mf", data, "member 1", f"{len(content)} bytes", f"recorded {len(content) + 10}")


def test_members_that_claim_more_compressed_data_than_the_archive_holds_fail(workspace):
    good = make_zip([("a.txt", b"a" * 100), ("b.txt", b"b" * 100)], compression=zipfile.ZIP_STORED)
    data = with_directory_field(good, 1, 20, len(good) * 4)
    (workspace / "liar.zip").write_bytes(data)
    assert_failed("liar.zip", data, "more compressed data than the archive holds")


SEVEN = [(f"part-{n}.stl", bytes([n]) * (n + 1)) for n in range(1, 8)]


def listed(rows, first=1):
    return [f"{index}. {json.dumps(name)} {len(data)} bytes {sha(data)}" for index, (name, data) in enumerate(rows, first)]


def test_members_are_listed_in_pages_with_a_continuation(workspace):
    (workspace / "parts.zip").write_bytes(make_zip(SEVEN))
    first = inspect("parts.zip", limit=3)
    assert "Members 1-3 of 7" in first and member_lines(first) == listed(SEVEN[:3])
    assert "call again with start=3" in first
    second = inspect("parts.zip", start=3, limit=3)
    assert "Members 4-6 of 7" in second and member_lines(second) == listed(SEVEN[3:6], 4)
    assert "call again with start=6" in second
    last = inspect("parts.zip", start=6, limit=3)
    assert "Members 7-7 of 7" in last and member_lines(last) == listed(SEVEN[6:], 7)
    assert "call again" not in last
    for answer in (first, second, last):
        assert "ZIP check: passed; all 7 members were read in full" in answer


def test_the_whole_archive_is_checked_whatever_page_is_listed(workspace):
    data = make_zip(SEVEN[:6] + [("part-7.stl", b"original")], compression=zipfile.ZIP_STORED)
    data = data.replace(b"original", b"0riginal")
    (workspace / "parts.zip").write_bytes(data)
    with pytest.raises(ToolError) as caught:
        inspect("parts.zip", start=0, limit=2)
    assert "ZIP check FAILED" in str(caught.value) and "part-7.stl" in str(caught.value)


def test_a_start_past_the_last_member_says_so(workspace):
    (workspace / "parts.zip").write_bytes(make_zip(SEVEN))
    answer = inspect("parts.zip", start=7)
    assert "ZIP check: passed; all 7 members were read in full" in answer
    assert "start=7 is past the last member" in answer and "start=0" in answer
    assert member_lines(answer) == []


def test_a_page_stops_at_its_character_budget(workspace):
    rows = [(f"dir/{'n' * 900}-{index:02}.txt", b"%d" % index) for index in range(30)]
    (workspace / "long.zip").write_bytes(make_zip(rows))
    answer = inspect("long.zip", limit=200)
    shown = member_lines(answer)
    assert 0 < len(shown) < 30 and shown == listed(rows[: len(shown)])
    assert len(answer) < inspection.PAGE_CHARS + 2000
    assert f"call again with start={len(shown)}" in answer
    after = inspect("long.zip", start=len(shown), limit=1)
    assert member_lines(after) == listed(rows[len(shown) : len(shown) + 1], len(shown) + 1)


@pytest.mark.parametrize("paging, word", [
    ({"start": -1}, "start"), ({"start": 1.5}, "start"), ({"start": "2"}, "start"), ({"start": True}, "start"),
    ({"limit": 0}, "limit"), ({"limit": 201}, "limit"), ({"limit": False}, "limit"), ({"limit": None}, "limit"),
])
def test_bad_paging_values_are_refused_before_reading(paging, word):
    with pytest.raises(ToolError) as caught:
        inspect("never-created.zip", **paging)
    assert word in str(caught.value) and "no file" not in str(caught.value)


def test_one_inspection_runs_at_a_time_off_the_event_loop(workspace, monkeypatch):
    (workspace / "a.bin").write_bytes(b"a")
    (workspace / "b.bin").write_bytes(b"b")
    started, release = threading.Event(), threading.Event()
    real_hash = inspection._hash

    def slow_hash(handle):
        started.set()
        assert release.wait(5)
        return real_hash(handle)

    monkeypatch.setattr(inspection, "_hash", slow_hash)

    async def scenario():
        first = asyncio.create_task(inspection.files_inspect("a.bin"))
        while not started.is_set():
            await asyncio.sleep(0.01)
        with pytest.raises(ToolError) as caught:
            await inspection.files_inspect("b.bin")
        assert "busy" in str(caught.value) and "try again" in str(caught.value)
        release.set()
        assert "a.bin: 1 bytes" in await first
        monkeypatch.setattr(inspection, "_hash", real_hash)
        assert "b.bin: 1 bytes" in await inspection.files_inspect("b.bin")

    asyncio.run(scenario())


def test_an_error_frees_the_inspector(workspace):
    (workspace / "bad.zip").write_bytes(b"not a zip")
    (workspace / "good.txt").write_bytes(b"x")
    with pytest.raises(ToolError):
        inspect("bad.zip")
    assert "good.txt: 1 bytes" in inspect("good.txt")


@pytest.mark.parametrize("name, data", [("growing.bin", b"x" * 1000), ("growing.zip", make_zip(MODEL))])
@pytest.mark.parametrize("stage", ["_hash", "_members"])
def test_a_file_that_changes_while_it_is_read_gets_no_result(workspace, monkeypatch, name, data, stage):
    path = workspace / name
    path.write_bytes(data)
    real = getattr(inspection, stage)

    def then_grow(*args):
        result = real(*args)
        with open(path, "ab") as more:
            more.write(b"more bytes arriving")
        return result

    monkeypatch.setattr(inspection, stage, then_grow)
    if stage == "_members" and not name.endswith(".zip"):
        assert "not a ZIP archive" in inspect(name)
        return
    with pytest.raises(ToolError) as caught:
        inspect(name)
    message = str(caught.value)
    assert "changed while it was being checked" in message and "try again" in message
    assert sha(data) not in message and "passed" not in message


@pytest.mark.parametrize("name, where", [("plain.bin", "_hash"), ("bundle.zip", "_hash"), ("bundle.zip", "open")])
def test_a_disk_read_error_is_not_reported_as_a_damaged_archive(workspace, monkeypatch, name, where):
    (workspace / name).write_bytes(make_zip(MODEL))
    real_open, real_hash = zipfile.ZipFile.open, inspection._hash

    def broken(*args, **kwargs):
        raise OSError(errno.EIO, "Input/output error")

    if where == "open":
        monkeypatch.setattr(zipfile.ZipFile, "open", broken)
    else:
        monkeypatch.setattr(inspection, "_hash", broken)
    with pytest.raises(ToolError) as caught:
        inspect(name)
    message = str(caught.value)
    assert f"could not read {name}" in message and "Input/output error" in message and "nothing is reported" in message
    assert "FAILED" not in message and "passed" not in message
    monkeypatch.setattr(zipfile.ZipFile, "open", real_open)
    monkeypatch.setattr(inspection, "_hash", real_hash)
    assert "ZIP check: passed" in inspect(name)
