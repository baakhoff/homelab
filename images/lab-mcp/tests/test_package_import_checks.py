"""The offline checks behind importing an existing STL or 3MF as a package
(lab_mcp/package_import.py): the provenance a caller gives, the model file's
bytes, the preview, and the provenance record a package keeps.

Nothing here touches a network. Every file is made up and built in memory.

Run from images/lab-mcp:  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. uv run --offline --no-project --python 3.13 --with-requirements requirements.txt --with pytest --with reportlab python -B -m pytest -q -p no:cacheprovider -rs tests/test_package_import_checks.py
"""

import hashlib
import io
import json
import struct
import zipfile

import pytest
from PIL import Image, ImageDraw

from lab_mcp import core, package_import

URL = "https://published.example.test/designs/wall-bracket"
GIVEN = {"original_url": URL, "author": "A. Maker (synthetic)", "license": "CC-BY-4.0", "original_sha256": "0" * 64}

# --- synthetic model files -------------------------------------------------------------

STL = b"synthetic binary stl".ljust(80, b" ") + (1).to_bytes(4, "little") + bytes(50)
ASCII_STL = (
    b"solid synthetic\n"
    b"  facet normal 0 0 1\n"
    b"    outer loop\n"
    b"      vertex 0 0 0\n"
    b"      vertex 40 0 0\n"
    b"      vertex 0 20 0\n"
    b"    endloop\n"
    b"  endfacet\n"
    b"endsolid synthetic\n"
)
TYPES_XML = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    b'<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
    b'<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>'
)
REL = b'<Relationship Target="/3D/3dmodel.model" Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'


def rels(*relations: bytes) -> bytes:
    return (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + b"".join(relations) + b"</Relationships>"
    )


MODEL_XML = (
    b'<?xml version="1.0" encoding="UTF-8"?>\n'
    b'<model unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
    b'<resources><object id="1" type="model"><mesh><vertices>'
    b'<vertex x="0" y="0" z="0"/><vertex x="40" y="0" z="0"/><vertex x="0" y="20" z="0"/><vertex x="0" y="0" z="3"/>'
    b'</vertices><triangles><triangle v1="0" v2="2" v3="1"/><triangle v1="0" v2="1" v3="3"/>'
    b'<triangle v1="1" v2="2" v3="3"/><triangle v1="2" v2="0" v3="3"/></triangles></mesh></object></resources>'
    b'<build><item objectid="1"/></build></model>'
)
PARTS = [("[Content_Types].xml", TYPES_XML), ("_rels/.rels", rels(REL)), ("3D/3dmodel.model", MODEL_XML)]


def three_mf(parts=None, method=zipfile.ZIP_DEFLATED) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        for name, data in PARTS if parts is None else parts:
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = method
            archive.writestr(info, data)
    return out.getvalue()


THREE_MF = three_mf()


def central_entry(data: bytes, name: str) -> int:
    """Offset of the central directory record for `name`."""
    at = data.find(b"PK\x01\x02")
    while at >= 0:
        size = struct.unpack_from("<H", data, at + 28)[0]
        if data[at + 46 : at + 46 + size] == name.encode():
            return at
        at = data.find(b"PK\x01\x02", at + 4)
    raise AssertionError(name)


def patched(data: bytes, name: str, offset: int, fmt: str, value: int) -> bytes:
    out = bytearray(data)
    struct.pack_into(fmt, out, central_entry(data, name) + offset, value)
    return bytes(out)


def flipped(data: bytes, marker: bytes) -> bytes:
    out = bytearray(data)
    out[data.index(marker)] ^= 0x20
    return bytes(out)


def end_patched(data: bytes, offset: int, fmt: str, value: int) -> bytes:
    """The archive with one field of its end-of-central-directory record changed."""
    out = bytearray(data)
    struct.pack_into(fmt, out, data.rindex(b"PK\x05\x06") + offset, value)
    return bytes(out)


def zip64(data: bytes, extensible: bytes = b"", change=None) -> bytes:
    """The same archive closed with ZIP64 end records (as some 3MF writers do) and a saturated classic end record."""
    at = data.rindex(b"PK\x05\x06")
    entries, size, offset = struct.unpack_from("<HII", data, at + 10)
    fields = {"entries": entries, "size": size, "offset": offset}
    fields.update(change or {})
    record = struct.pack(
        "<4sQHHIIQQQQ", b"PK\x06\x06", 44 + len(extensible), 45, 45, 0, 0,
        fields["entries"], fields["entries"], fields["size"], fields["offset"],
    ) + extensible
    locator = struct.pack("<4sIQI", b"PK\x06\x07", 0, at, 1)
    end = struct.pack("<4sHHHHIIH", b"PK\x05\x06", 0, 0, 0xFFFF, 0xFFFF, 0xFFFFFFFF, 0xFFFFFFFF, 0)
    return data[:at] + record + locator + end


# The 3D model part's content type and its required <resources> and <build> (3MF Core, appendix C and 4.1).
MODEL_TYPE = b"application/vnd.ms-package.3dmanufacturing-3dmodel+xml"
MODEL_DEFAULT = b'<Default Extension="model" ContentType="' + MODEL_TYPE + b'"/>'
OVERRIDE = b'<Override PartName="/3D/3dmodel.model" ContentType="' + MODEL_TYPE + b'"/>'
OTHER_NS = b'xmlns:x="urn:example:synthetic"'
MODEL_HEAD = MODEL_XML[: MODEL_XML.index(b"<resources>")]
RESOURCES = MODEL_XML[MODEL_XML.index(b"<resources>") : MODEL_XML.index(b"<build>")]
BUILD = MODEL_XML[MODEL_XML.index(b"<build>") : MODEL_XML.index(b"</model>")]


def model_of(*children: bytes) -> bytes:
    return MODEL_HEAD + b"".join(children) + b"</model>"


def with_model(model: bytes) -> bytes:
    return three_mf(PARTS[:2] + [("3D/3dmodel.model", model)])


def with_types(types: bytes) -> bytes:
    return three_mf([("[Content_Types].xml", types)] + PARTS[1:])


def more_types(*declarations: bytes) -> bytes:
    return with_types(TYPES_XML.replace(b"</Types>", b"".join(declarations) + b"</Types>"))


ROOT_ONLY_3MF = with_model(MODEL_HEAD[:-1] + b"/>")
UNTYPED_3MF = with_types(TYPES_XML.replace(MODEL_DEFAULT, b""))
INCH_3MF = with_model(MODEL_XML.replace(b'unit="millimeter"', b'unit="inch"'))
assert MODEL_DEFAULT in TYPES_XML and model_of(RESOURCES, BUILD) == MODEL_XML and INCH_3MF != THREE_MF


# --- the provenance a caller gives ---------------------------------------------------------


def test_a_complete_provenance_is_taken_as_given_with_the_digest_in_lower_case():
    got = package_import.check_provenance({**GIVEN, "original_sha256": "AB" * 32, "author": "  A. Maker  "})
    assert got == {"original_url": URL, "author": "A. Maker", "license": "CC-BY-4.0", "original_sha256": "ab" * 32}


@pytest.mark.parametrize("value", [None, "https://published.example.test/x", ["a"], 3])
def test_provenance_must_be_an_object(value):
    with pytest.raises(core.ToolError, match="provenance must be a JSON object"):
        package_import.check_provenance(value)


def test_missing_and_unknown_fields_are_named_without_echoing_unknown_ones():
    given = {key: value for key, value in GIVEN.items() if key != "license"} | {"session_token": "hidden-value"}
    with pytest.raises(core.ToolError) as caught:
        package_import.check_provenance(given)
    message = str(caught.value)
    assert "exactly the fields" in message and "missing: license" in message and "1 other field" in message
    assert "session_token" not in message and "hidden-value" not in message


GOOD_URLS = [
    URL,
    "http://published.example.test:8080/thing:1234",
    "https://published.example.test/@maker/models/12%20ab",
    "HTTPS://Published.Example.test/Designs/Wall-Bracket",
]


@pytest.mark.parametrize("url", GOOD_URLS)
def test_a_plain_web_address_is_kept_exactly(url):
    assert package_import.check_url(url) == url


BAD_URLS = {
    "query": "https://published.example.test/d/1?token=hidden-value",
    "empty-query": "https://published.example.test/d/1?",
    "fragment": "https://published.example.test/d/1#access_token=hidden-value",
    "userinfo": "https://maker:hidden-value@published.example.test/d/1",
    "user-only": "https://hidden-value@published.example.test/d/1",
    "ftp": "ftp://published.example.test/d/1",
    "file": "file:///etc/hidden-value",
    "script": "javascript:alert(1)",
    "no-host": "https:///d/1",
    "relative": "/designs/hidden-value",
    "space": "https://published.example.test/a hidden-value",
    "quote": 'https://published.example.test/"hidden-value"',
    "backslash": "https://published.example.test\\hidden-value",
    "non-ascii": "https://published.example.test/caf\u00e9-hidden-value",
    "bad-percent": "https://published.example.test/%zzhidden-value",
    "bad-port": "https://published.example.test:99999/hidden-value",
    "bad-host": "https://published_example.test/hidden-value",
    "newline": "https://published.example.test/d/1\nhidden-value",
    "too-long": "https://published.example.test/" + "hidden-value" * 200,
    "blank": "",
    "not-text": 42,
}


@pytest.mark.parametrize("case", BAD_URLS, ids=list(BAD_URLS))
def test_an_address_that_could_carry_secrets_or_is_not_plain_is_refused_without_echoing_it(case):
    with pytest.raises(core.ToolError) as caught:
        package_import.check_url(BAD_URLS[case])
    message = str(caught.value)
    assert "original_url" in message and "nothing was saved" in message
    assert "hidden-value" not in message


@pytest.mark.parametrize("value", ["A. Maker", "\u00dcn\u00efc\u00f8d\u00e9 Maker", "CC-BY-NC-SA-4.0", "x" * 200])
def test_author_and_license_take_one_line_of_text(value):
    assert package_import.check_text(value, "author") == value


@pytest.mark.parametrize("value", ["", "   ", "a\nb", "a\tb", "a\u202eb", "a\u200bb", "x" * 201, 5, None])
def test_author_and_license_refuse_blank_long_multi_line_or_hidden_characters(value):
    with pytest.raises(core.ToolError, match="provenance license must be one line"):
        package_import.check_text(value, "license")


@pytest.mark.parametrize("value", ["", "xyz", "0" * 63, "g" * 64, None, 7])
def test_the_original_digest_must_be_a_sha256(value):
    with pytest.raises(core.ToolError, match="original_sha256 must be a sha256"):
        package_import.check_provenance({**GIVEN, "original_sha256": value})


# --- the model file ------------------------------------------------------------------------


@pytest.mark.parametrize("ext,data,expected", [
    ("stl", STL, "binary STL, 1 triangle"),
    ("stl", b"solid but binary".ljust(80, b" ") + (2).to_bytes(4, "little") + bytes(100), "binary STL, 2 triangles"),
    ("stl", ASCII_STL, "ASCII STL, 1 facet"),
    ("stl", ASCII_STL.replace(b"\n", b"\r\n").upper(), "ASCII STL, 1 facet"),
    ("3mf", THREE_MF, "3MF, 3 parts"),
    ("3mf", three_mf(method=zipfile.ZIP_STORED), "3MF, 3 parts"),
])
def test_complete_files_pass_and_are_described(ext, data, expected):
    assert package_import.check_model(ext, data).startswith(expected)


def test_a_vertex_in_the_solid_name_does_not_count():
    named = ASCII_STL.replace(b"solid synthetic\n", b"solid vertex test\n", 1)
    assert package_import.check_model("stl", named).startswith("ASCII STL, 1 facet")


STL_CASES = {
    "no-triangles": (STL[:80] + (0).to_bytes(4, "little"), "without triangles"),
    "cut-off": (STL[:-1], "not a complete STL"),
    "one-byte-more": (STL + b"\0", "not a complete STL"),
    "solid-header-wrong-size": (b"solid x".ljust(80, b" ") + (1).to_bytes(4, "little") + bytes(49), "not a complete STL"),
    "ascii-no-end": (ASCII_STL.replace(b"endsolid synthetic\n", b""), "not a complete STL"),
    "ascii-two-vertices": (ASCII_STL.replace(b"      vertex 0 20 0\n", b""), "not a complete STL"),
    "ascii-no-facet": (b"solid synthetic\nendsolid synthetic\n", "not a complete STL"),
    "ascii-non-ascii": (ASCII_STL.replace(b"synthetic", "synth\u00e9tic".encode(), 1), "not a complete STL"),
    "ascii-nul": (ASCII_STL.replace(b"outer loop", b"outer\0loop"), "not a complete STL"),
    "text": (b"not a model at all\n", "not a complete STL"),
    "empty": (b"", "not a complete STL"),
}


@pytest.mark.parametrize("case", STL_CASES, ids=list(STL_CASES))
def test_incomplete_or_damaged_stl_is_refused(case):
    data, expected = STL_CASES[case]
    with pytest.raises(core.ToolError, match=expected):
        package_import.check_model("stl", data)


THREE_MF_CASES = {
    "not-a-zip": (b"not a zip at all", "not a zip"),
    "bytes-before": (b"junk" + THREE_MF, "not a zip"),
    "bytes-after": (THREE_MF + b"trailing", "bytes after"),
    "cut-off": (THREE_MF[:-10], "bytes after"),
    "damaged-part": (flipped(three_mf(method=zipfile.ZIP_STORED), b"<resources>"), "damaged"),
    "plain-zip": (three_mf([("readme.txt", b"synthetic\n")]), "content types"),
    "no-relationships": (three_mf(PARTS[:1] + PARTS[2:]), "relationships"),
    "no-3d-relation": (three_mf([PARTS[0], ("_rels/.rels", rels()), PARTS[2]]), "one 3D model"),
    "two-3d-relations": (three_mf([PARTS[0], ("_rels/.rels", rels(REL, REL.replace(b"rel0", b"rel1"))), PARTS[2]]), "one 3D model"),
    "target-missing": (three_mf(PARTS[:2]), "not in the archive"),
    "target-outside": (three_mf([PARTS[0], ("_rels/.rels", rels(REL.replace(b"/3D/3dmodel.model", b"../3dmodel.model"))), PARTS[2]]), "target"),
    "wrong-root": (three_mf(PARTS[:2] + [("3D/3dmodel.model", b"<?xml version='1.0'?><scene/>")]), "3MF model"),
    "wrong-types-root": (three_mf([("[Content_Types].xml", b"<Other/>")] + PARTS[1:]), "content types"),
    "dtd-in-model": (three_mf(PARTS[:2] + [("3D/3dmodel.model", b'<!DOCTYPE model [<!ENTITY a "x">]>' + MODEL_XML.split(b"\n", 1)[1])]), "DTD"),
    "dtd-in-rels": (three_mf([PARTS[0], ("_rels/.rels", b"<!DOCTYPE r>" + rels(REL)), PARTS[2]]), "DTD"),
    "not-xml": (three_mf(PARTS[:2] + [("3D/3dmodel.model", b"<model <<")]), "XML"),
    "unclosed-model": (three_mf(PARTS[:2] + [("3D/3dmodel.model", MODEL_XML.replace(b"</model>", b""))]), "XML"),
    "same-part-twice": (three_mf(PARTS + [("3d/3DModel.model", MODEL_XML)]), "twice"),
    "encrypted": (patched(THREE_MF, "3D/3dmodel.model", 8, "<H", 1), "encrypted"),
    "other-compression": (three_mf(method=zipfile.ZIP_BZIP2), "compression"),
    "size-claimed-larger": (patched(THREE_MF, "3D/3dmodel.model", 24, "<I", len(MODEL_XML) + 1000), "damaged"),
    "size-claimed-smaller": (patched(THREE_MF, "3D/3dmodel.model", 24, "<I", 10), "damaged"),
    # The 3D model part needs <resources> and then <build> directly inside <model> (3MF Core 4.1).
    "model-root-only": (ROOT_ONLY_3MF, "one <resources> and then one <build>"),
    "no-build": (with_model(model_of(RESOURCES)), "one <resources> and then one <build>"),
    "no-resources": (with_model(model_of(BUILD)), "one <resources> and then one <build>"),
    "build-first": (with_model(model_of(BUILD, RESOURCES)), "one <resources> and then one <build>"),
    "two-builds": (with_model(model_of(RESOURCES, BUILD, BUILD)), "one <resources> and then one <build>"),
    "two-resources": (with_model(model_of(RESOURCES, RESOURCES, BUILD)), "one <resources> and then one <build>"),
    "children-nested": (with_model(model_of(b"<x:group " + OTHER_NS + b">" + RESOURCES + BUILD + b"</x:group>")), "one <resources> and then one <build>"),
    "build-of-other-namespace": (with_model(model_of(RESOURCES, b"<x:build " + OTHER_NS + b"/>")), "one <resources> and then one <build>"),
    # Its content type, by Override for the part or else by Default for its extension (OPC; 3MF Core appendix C).
    "no-model-type": (UNTYPED_3MF, "3D model content type"),
    "other-model-type": (with_types(TYPES_XML.replace(MODEL_TYPE, b"application/xml")), "3D model content type"),
    "override-of-other-type": (more_types(OVERRIDE.replace(MODEL_TYPE, b"application/xml")), "3D model content type"),
    "type-with-lookalike-letter": (with_types(TYPES_XML.replace(b"package.3dm", "pac\u212aage.3dm".encode())), "3D model content type"),
    "two-model-overrides": (more_types(OVERRIDE, OVERRIDE.replace(b"/3D/", b"/3d/")), "more than once"),
    "two-model-defaults": (more_types(MODEL_DEFAULT.replace(b'"model"', b'"MODEL"')), "more than once"),
    # The central directory is walked as it is, within its limits, before the zip is opened.
    "directory-offset-moved": (end_patched(THREE_MF, 16, "<I", THREE_MF.index(b"PK\x01\x02") - 1), "damaged"),
    "directory-size-short": (end_patched(THREE_MF, 12, "<I", THREE_MF.rindex(b"PK\x05\x06") - THREE_MF.index(b"PK\x01\x02") - 1), "damaged"),
    "entries-overstated": (end_patched(end_patched(THREE_MF, 8, "<H", 4), 10, "<H", 4), "damaged"),
    "entries-understated": (end_patched(end_patched(THREE_MF, 8, "<H", 2), 10, "<H", 2), "damaged"),
    "record-overruns-directory": (patched(THREE_MF, "3D/3dmodel.model", 30, "<H", 64), "damaged"),
    "second-disk": (end_patched(THREE_MF, 4, "<H", 1), "damaged"),
    "zip64-offset-wrong": (zip64(THREE_MF, change={"offset": THREE_MF.index(b"PK\x01\x02") + 1}), "damaged"),
    "zip64-entries-wrong": (zip64(THREE_MF, change={"entries": 4}), "damaged"),
}


@pytest.mark.parametrize("case", THREE_MF_CASES, ids=list(THREE_MF_CASES))
def test_anything_but_a_complete_3mf_is_refused(case):
    data, expected = THREE_MF_CASES[case]
    with pytest.raises(core.ToolError) as caught:
        package_import.check_model("3mf", data)
    assert "not a complete 3MF" in str(caught.value) and expected in str(caught.value)


def test_a_3mf_with_too_many_parts_is_refused_before_reading_them(monkeypatch):
    monkeypatch.setattr(package_import, "MAX_3MF_PARTS", 2)
    with pytest.raises(core.ToolError, match="more than 2 parts"):
        package_import.check_model("3mf", THREE_MF)


VALID_3MF = {
    "override-only": with_types(TYPES_XML.replace(MODEL_DEFAULT, OVERRIDE.replace(b"/3D/3dmodel", b"/3d/3DModel"))),
    "override-and-default": more_types(OVERRIDE.replace(b"/3D/", b"/3d/")),
    "override-beats-default": with_types(TYPES_XML.replace(MODEL_TYPE, b"application/xml").replace(b"</Types>", OVERRIDE + b"</Types>")),
    "type-in-capitals": with_types(TYPES_XML.replace(MODEL_TYPE, MODEL_TYPE.upper())),
    "extension-in-capitals": with_types(TYPES_XML.replace(b'Extension="model"', b'Extension="MODEL"')),
    "metadata-empty-build-and-extension": with_model(model_of(
        b'<metadata name="Title">Synthetic bracket</metadata>', RESOURCES, b"<build/>",
        b"<x:note " + OTHER_NS + b"><x:build/></x:note>",
    )),
    "deeper-build-ignored": with_model(model_of(
        RESOURCES.replace(b"</resources>", b"<x:group " + OTHER_NS + b"><build/></x:group></resources>"), BUILD,
    )),
    "inch": INCH_3MF,
    "no-declaration": with_model(MODEL_XML.split(b"\n", 1)[1]),
    "zip64-end-records": zip64(THREE_MF),
    "zip64-with-extensible-data": zip64(THREE_MF, extensible=b"\x01\x00\x04\x00synt"),
    "archive-comment": end_patched(THREE_MF + b"synthetic comment", 20, "<H", len(b"synthetic comment")),
}


@pytest.mark.parametrize("case", VALID_3MF, ids=list(VALID_3MF))
def test_complete_3mf_variants_pass(case):
    data = VALID_3MF[case]
    with zipfile.ZipFile(io.BytesIO(data)) as archive:  # the standard library reads it too
        assert archive.testzip() is None
    assert package_import.check_model("3mf", data).startswith("3MF, 3 parts, 3D model part ")


def test_the_central_directory_is_walked_within_its_limits_before_the_zip_is_opened(monkeypatch):
    many = three_mf(PARTS + [(f"parts/part-{i}.txt", b"synthetic") for i in range(12)])
    understated = end_patched(end_patched(many, 8, "<H", 3), 10, "<H", 3)  # the end record lies about the count
    opened, made = [], []
    real_info = zipfile.ZipInfo.__init__

    def counted_info(self, *args, **kwargs):
        made.append(1)
        real_info(self, *args, **kwargs)

    monkeypatch.setattr(package_import, "MAX_3MF_PARTS", 8)
    monkeypatch.setattr(zipfile.ZipFile, "__init__", lambda self, *a, **k: opened.append(1) or pytest.fail("opened"))
    monkeypatch.setattr(zipfile.ZipInfo, "__init__", counted_info)
    for data in (many, understated, zip64(many), zip64(many, change={"entries": 3})):
        with pytest.raises(core.ToolError, match="more than 8 parts"):
            package_import.check_model("3mf", data)
    monkeypatch.setattr(package_import, "MAX_3MF_PARTS", 1024)
    monkeypatch.setattr(package_import, "MAX_3MF_DIRECTORY", 100)
    with pytest.raises(core.ToolError, match="central directory is larger than 100 bytes"):
        package_import.check_model("3mf", THREE_MF)
    assert opened == [] and made == []


def test_a_3mf_that_unpacks_beyond_the_limit_is_refused_before_reading_it(monkeypatch):
    monkeypatch.setattr(package_import, "MAX_3MF_UNPACKED", len(MODEL_XML))
    with pytest.raises(core.ToolError, match="unpacks to more than"):
        package_import.check_model("3mf", THREE_MF)
    big = patched(THREE_MF, "3D/3dmodel.model", 24, "<I", 0xFFFFFFFE)
    monkeypatch.setattr(package_import, "MAX_3MF_UNPACKED", 1 << 30)
    with pytest.raises(core.ToolError, match="unpacks to more than"):
        package_import.check_model("3mf", big)


def test_a_root_element_beyond_the_first_part_of_the_model_is_refused(monkeypatch):
    monkeypatch.setattr(package_import, "MAX_XML_HEAD", 64)
    padded = MODEL_XML.replace(b"\n", b"\n<!--" + b"x" * 100 + b"-->\n", 1)
    with pytest.raises(core.ToolError, match="root element"):
        package_import.check_model("3mf", three_mf(PARTS[:2] + [("3D/3dmodel.model", padded)]))


def test_the_whole_model_part_is_parsed_not_only_its_head(monkeypatch):
    monkeypatch.setattr(package_import, "MAX_XML_HEAD", 400)
    broken = MODEL_XML.replace(b"</mesh>", b"</mess>")
    assert MODEL_XML.index(b"</mesh>") > 400
    with pytest.raises(core.ToolError, match="not well-formed XML"):
        package_import.check_model("3mf", three_mf(PARTS[:2] + [("3D/3dmodel.model", broken)]))


@pytest.mark.parametrize("ext", ["step", "obj", "zip", "glb"])
def test_only_stl_and_3mf_are_imported(ext):
    with pytest.raises(core.ToolError, match=".stl or .3mf"):
        package_import.check_model(ext, STL)


# --- the preview ---------------------------------------------------------------------------


def picture(width=96, height=64, mode="RGB", flat=False, alpha=None) -> bytes:
    image = Image.new(mode, (width, height), (40, 90, 160, 255)[: len(mode)] if mode != "L" else 90)
    if not flat:
        ImageDraw.Draw(image).rectangle((width // 4, height // 4, width // 2, height // 2), fill=(200, 200, 40, 255)[: len(mode)] if mode != "L" else 200)
    if alpha is not None:
        image.putalpha(alpha)
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


@pytest.mark.parametrize("data", [picture(), picture(64, 64), picture(mode="L"), picture(mode="RGBA")])
def test_a_real_picture_passes_as_a_preview(data):
    assert package_import.check_preview(data) is None


@pytest.mark.parametrize("data,expected", [
    (picture(flat=True), "one flat colour"),
    (picture(mode="L", flat=True), "one flat colour"),
    (picture(63, 64), "at least 64 px"),
    (picture(96, 8), "at least 64 px"),
    (picture(alpha=0), "fully transparent"),
])
def test_a_placeholder_preview_is_refused(data, expected):
    with pytest.raises(core.ToolError, match=expected):
        package_import.check_preview(data)


# --- the record a package keeps ------------------------------------------------------------

EXPORT = {"role": "export", "name": "wall-bracket.p20261216T090000Z-0a1b2c3d.bracket.stl", "bytes": len(STL),
          "sha256": hashlib.sha256(STL).hexdigest()}


def kept(**changes) -> dict:
    found = {
        "format": "lab-mcp.provenance/1", "original_url": URL, "author": "A. Maker (synthetic)", "license": "CC-BY-4.0",
        "original_sha256": EXPORT["sha256"], "original_bytes": len(STL), "export": EXPORT["name"], "checked": ["original_sha256"],
    }
    found.update(changes)
    return found


def canonical(value) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode()


def test_the_record_is_canonical_json_naming_the_export_and_only_the_digest_as_checked():
    given = package_import.check_provenance({**GIVEN, "original_sha256": EXPORT["sha256"]})
    data = package_import.record(given, EXPORT["name"], STL)
    assert data == canonical(kept())
    assert package_import.parse_record(data, EXPORT) == (kept(), "")


def test_the_record_escapes_text_to_ascii():
    given = package_import.check_provenance({**GIVEN, "author": "M\u00e4ker \U0001F600", "original_sha256": EXPORT["sha256"]})
    data = package_import.record(given, EXPORT["name"], STL)
    assert data.isascii() and json.loads(data)["author"] == "M\u00e4ker \U0001F600"
    assert package_import.parse_record(data, EXPORT)[1] == ""


RECORD_CASES = {
    "other-digest": canonical(kept(original_sha256="1" * 64)),
    "other-size": canonical(kept(original_bytes=len(STL) + 1)),
    "bool-size": canonical(kept(original_bytes=True)),
    "other-export": canonical(kept(export="wall-bracket.p20261216T090000Z-0a1b2c3d.other.stl")),
    "claims-license-checked": canonical(kept(checked=["original_sha256", "license"])),
    "claims-nothing-checked": canonical(kept(checked=[])),
    "other-format": canonical(kept(format="lab-mcp.provenance/2")),
    "extra-field": canonical(kept(note="x")),
    "missing-field": canonical({k: v for k, v in kept().items() if k != "license"}),
    "secret-url": canonical(kept(original_url=URL + "?token=x")),
    "blank-author": canonical(kept(author=" ")),
    "spaced": (json.dumps(kept(), indent=1) + "\n").encode(),
    "not-json": b"not json\n",
    "list": b"[]\n",
}


@pytest.mark.parametrize("case", RECORD_CASES, ids=list(RECORD_CASES))
def test_a_record_outside_its_format_or_not_tied_to_the_export_is_refused(case):
    found, problem = package_import.parse_record(RECORD_CASES[case], EXPORT)
    assert found is None and problem


def test_the_summary_says_what_was_checked_and_what_was_not():
    line = package_import.summary(kept())
    assert "recorded as given" in line and repr(URL) in line and "never fetched" in line
    assert "'A. Maker (synthetic)'" in line and "'CC-BY-4.0'" in line
    assert f"original_sha256 {EXPORT['sha256']}" in line and EXPORT["name"] in line
    assert "Not checked: the author, the license, the address" in line and "whether the preview shows this model" in line
