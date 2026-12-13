"""web_read keeps a page's HTML tables as Markdown tables.

Every page here is made up and served by an httpx mock: nothing leaves the
process. The extractor (trafilatura 2.3.1) runs for real.

Run from images/lab-mcp:  PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=. uv run --no-project --python 3.13 --with-requirements requirements.txt --with pytest --with reportlab pytest -q -p no:cacheprovider
"""

import asyncio

import httpx
import pytest

from lab_mcp import core, tools, web_tables

LEFT_OUT = "[Tables recovered from the page's HTML (best effort; may overlap the reader view):]"

PROSE = "<p>" + "The council published the budget for the coming year after a long debate. " * 4 + "</p>"
HEADER = "<tr><th>Name</th><th>Value</th><th>Flag</th></tr>"
SEEN: list[httpx.Request] = []


def rows(count: int) -> str:
    return "".join(f"<tr><td>Name {i}</td><td>{i * 10}</td><td>{'yes' if i % 2 else 'no'}</td></tr>" for i in range(count))


def markdown_rows(count: int) -> str:
    return "\n".join(f"| Name {i} | {i * 10} | {'yes' if i % 2 else 'no'} |" for i in range(count))


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    SEEN.clear()

    async def everything_is_public(url):
        return httpx.URL(url)

    monkeypatch.setattr(core, "require_public", everything_is_public)
    yield
    core.set_client(None)


def read(page: str, **kwargs) -> str:
    def site(request: httpx.Request) -> httpx.Response:
        SEEN.append(request)
        return httpx.Response(200, html=page)

    core.set_client(httpx.AsyncClient(transport=httpx.MockTransport(site)))
    return asyncio.run(tools.web_read("https://site.example/rates", **kwargs))


def test_small_table_page_keeps_rows_and_cells():
    # Short pages go through the extractor's rescue, which prints one cell per line.
    page = (f"<html><head><title>Rates</title></head><body><nav><a href='/'>Home</a></nav>"
            f"<table>{HEADER}{rows(2)}</table></body></html>")
    text = read(page)
    table = "| Name | Value | Flag |\n|---|---|---|\n" + markdown_rows(2)
    assert text.startswith("# Rates\n\n")
    assert text.count(table) == 1
    assert "\nName 0\n" not in text and "\nValue\n" not in text
    assert [request.url.path for request in SEEN] == ["/rates"]


def test_table_outside_the_article_is_added_after_the_text():
    page = (f"<html><head><title>Prices</title></head><body><article><h1>Prices</h1>{PROSE}{PROSE}</article>"
            f"<div class='data'><table>{HEADER}{rows(3)}</table></div></body></html>")
    text = read(page)
    table = "| Name | Value | Flag |\n|---|---|---|\n" + markdown_rows(3)
    article, _, added = text.partition("\n\n" + LEFT_OUT + "\n\n")
    assert "The council published the budget" in article and "Name 0" not in article
    assert added == table


def test_table_the_reader_view_kept_is_not_repeated():
    page = (f"<html><head><title>Budget</title></head><body><article><h1>Budget</h1>{PROSE}"
            f"<table>{HEADER}{rows(3)}</table>{PROSE}</article></body></html>")
    text = read(page)
    assert LEFT_OUT not in text
    assert text.count("Name 2") == 1 and text.count("|---|---|---|") == 1
    assert text.count("The council published the budget") == 8


def test_omitted_table_cannot_take_the_kept_tables_place():
    kept = "<table><tr><th>Item</th><th>Count</th></tr><tr><td>Bridge</td><td>20</td></tr><tr><td>Road</td><td>12</td></tr></table>"
    omitted = "<table><tr><th>Item</th><th>Count</th></tr><tr><td>Road</td><td>20</td></tr><tr><td>Bridge</td><td>12</td></tr></table>"
    page = f"<html><body><div>{omitted}</div><article>{PROSE}{PROSE}{kept}{PROSE}</article></body></html>"
    article, marker, fallback = read(page).partition(LEFT_OUT)
    assert marker
    assert "| Bridge | 20 |" in article and "| Road | 12 |" in article
    assert "| Road | 20 |" not in article and "| Bridge | 12 |" not in article
    assert "| Road | 20 |" in fallback and "| Bridge | 12 |" in fallback


def test_literal_pipe_example_is_not_replaced_by_a_table():
    literal = "| Item | Count |\n| Bridge | 20 |\n| Road | 12 |"
    omitted = "<table><tr><th>Item</th><th>Count</th></tr><tr><td>Bridge</td><td>80</td></tr><tr><td>Rail</td><td>90</td></tr></table>"
    page = f"<html><body><article>{PROSE}<pre>{literal}</pre>{PROSE}</article><div>{omitted}</div></body></html>"
    article, marker, fallback = read(page).partition(LEFT_OUT)
    assert literal in article and "| Bridge | 80 |" not in article
    assert marker and "| Bridge | 80 |" in fallback


def test_flattened_prose_is_not_reformatted_as_a_sidebar_table():
    page = ("<html><body><article><p>Bridge Count</p><p>Road 20</p></article><aside>"
            "<table><tr><th>Bridge</th><th>Count</th></tr><tr><td>Road</td><td>20</td></tr></table>"
            "</aside></body></html>")
    assert read(page) == "Bridge Count\nRoad 20"


def test_matching_caption_does_not_consume_the_preceding_paragraph():
    page = (f"<html><body><article>{PROSE}<p>Largest cities</p>"
            f"<table><caption>Largest cities</caption>{HEADER}{rows(2)}</table>{PROSE}</article></body></html>")
    text = read(page)
    assert text.count("Largest cities") == 2
    assert LEFT_OUT not in text


def test_same_text_with_other_link_targets_is_not_the_same_table():
    def linked_table(href):
        return (f"<table><tr><th>Item</th><th>Source</th></tr>"
                f"<tr><td>Bridge</td><td><a href='{href}'>Details</a></td></tr></table>")

    kept, omitted = linked_table("/article"), linked_table("/other")
    page = f"<html><body><div>{omitted}</div><article>{PROSE}{PROSE}{kept}{PROSE}</article></body></html>"
    article, marker, fallback = read(page).partition(LEFT_OUT)
    assert "[Details](/article)" in article and "[Details](/other)" not in article
    assert marker and "[Details](/other)" in fallback


def test_link_targets_are_matched_before_lossy_text_serialization():
    row = "<table><tr><th>Item</th><th>Source</th></tr><tr><td>Bridge</td><td><a href='/path?x={0}'>Details</a></td></tr></table>"
    kept, omitted = row.format("&amp;lt;"), row.format("&lt;")
    page = f"<html><body><div>{omitted}</div><article>{PROSE}{PROSE}{kept}{PROSE}</article></body></html>"
    article, marker, fallback = read(page).partition(LEFT_OUT)
    assert "[Details](/path?x=&lt;)" in article
    assert marker and "[Details](/path?x=<)" in fallback


def test_ambiguous_source_grid_does_not_add_another_copy_of_kept_data():
    kept = "<table><tr><th>Name</th><th>Value</th></tr><tr><td>Bridge</td><td>20</td></tr></table>"
    omitted = kept.replace("<th>Value", "<th colspan='2'>Value")
    page = f"<html><body><div>{omitted}</div><article>{PROSE}{PROSE}{kept}{PROSE}</article></body></html>"
    assert read(page).count("Bridge") == 1


def test_flattened_table_cannot_consume_visible_text_outside_its_grid():
    page = ("<html><body><nav>Home</nav><table>Read these as estimates."
            f"{HEADER}{rows(2)}</table></body></html>")
    text = read(page)
    assert "Read these as estimates." in text
    assert "| Name 1 | 10 | yes |" in text


def test_identical_tables_are_added_once():
    copy = f"<table>{HEADER}{rows(3)}</table>"
    page = (f"<html><head><title>Prices</title></head><body><article>{PROSE}{PROSE}</article>"
            f"<div class='wide'>{copy}</div><div class='narrow'>{copy}</div></body></html>")
    text = read(page)
    assert text.endswith(LEFT_OUT + "\n\n| Name | Value | Flag |\n|---|---|---|\n" + markdown_rows(3))
    assert text.count("Name 2") == 1


def left_out_tables(table_html: str) -> str:
    """What web_read adds for tables the reader view did not print, from a page where it prints none."""
    page = (f"<html><head><title>Data</title></head><body><article>{PROSE}{PROSE}</article>"
            f"<div class='data'>{table_html}</div></body></html>")
    text = read(page, max_chars=100_000)
    article, marker, added = text.partition("\n\n" + LEFT_OUT + "\n\n")
    assert marker and "The council published the budget" in article
    return added


def test_cells_keep_their_boundaries():
    added = left_out_tables(
        "<table><thead><tr><th>Item</th><th>Note</th><th>Link</th><th>Code</th></tr></thead><tbody>"
        "<tr><td>Bridge</td><td>a | b</td><td><a href='https://ex.example/bridge'>Bridge page</a></td>"
        "<td><code>x|y</code></td></tr>"
        "<tr><td>Road</td><td>line one<br>line two</td><td></td><td><pre>first\n  second</pre></td></tr>"
        "<tr><td>Park</td><td><p>Open daily.</p><p>Free.</p></td><td><a href='/park?a=1|2'>Park | info</a></td>"
        "<td>C:\\|</td></tr>"
        "</tbody></table>"
    )
    assert added == (
        "| Item | Note | Link | Code |\n"
        "|---|---|---|---|\n"
        "| Bridge | a \\| b | [Bridge page](https://ex.example/bridge) | x\\|y |\n"
        "| Road | line one line two |  | first second |\n"
        "| Park | Open daily. Free. | [Park \\| info](/park?a=1\\|2) | C:\\\\\\| |"
    )


def test_spanned_cells_keep_the_other_cells_in_their_columns():
    added = left_out_tables(
        "<table><tr><th>Rank</th><th>City</th><th colspan='2'>Population</th></tr>"
        "<tr><td>1</td><td rowspan='2'>Beta</td><td>900</td><td>2021</td></tr>"
        "<tr><td>2</td><td>800</td><td>2022</td></tr>"
        "<tr><td colspan='2'>Total</td><td>1700</td><td>-</td></tr></table>"
    )
    assert added == (
        "| Rank | City | Population |  |\n"
        "|---|---|---|---|\n"
        "| 1 | Beta | 900 | 2021 |\n"
        "| 2 |  | 800 | 2022 |\n"
        "| Total |  | 1700 | - |"
    )


DATA = f"<table>{HEADER}{rows(3)}</table>"


@pytest.mark.parametrize("furniture", [
    f"<nav>{DATA}</nav>", f"<header>{DATA}</header>", f"<footer>{DATA}</footer>", f"<aside>{DATA}</aside>",
    f"<div class='site-sidebar'><div>{DATA}</div></div>", f"<div id='related-posts'>{DATA}</div>",
    f"<section class='comments'>{DATA}</section>", f"<div role='navigation'>{DATA}</div>",
    f"<div role='complementary'><div>{DATA}</div></div>",
    "<table role='presentation'><tr><td>Logo</td><td>Search</td></tr><tr><td>Left</td><td>Right</td></tr></table>",
    "<table><tr><th>Only</th><th>Header</th></tr></table>",
    "<table><tr><td>Just</td></tr><tr><td>One</td></tr><tr><td>Column</td></tr></table>",
    "<table><tr><td>Half</td><td></td></tr><tr><td>Empty</td><td></td></tr></table>",
])
def test_site_furniture_and_layout_tables_are_not_added(furniture):
    page = (f"<html><head><title>Data</title></head><body><article>{PROSE}{PROSE}</article>"
            f"{furniture}</body></html>")
    assert LEFT_OUT not in read(page)


def test_layout_table_gives_way_to_the_data_table_inside_it():
    added = left_out_tables(f"<table><tr><td>Logo</td><td>{DATA}</td></tr><tr><td>Left</td><td>Right</td></tr></table>")
    assert added == "| Name | Value | Flag |\n|---|---|---|\n" + markdown_rows(3)


def test_scripts_and_styles_in_cells_are_not_text():
    added = left_out_tables(
        "<table><caption>Totals<script>track('caption')</script></caption><tr><th>A</th><th>B</th></tr>"
        "<tr><td>1<script>track('cell')</script></td><td>2<style>.x{color:red}</style><noscript>enable js</noscript></td></tr>"
        "<tr><td>3</td><td>4</td></tr></table>"
    )
    assert added == "Totals\n\n| A | B |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |"


def test_table_inside_the_article_is_rendered_from_the_html_in_its_place():
    # The reader view keeps this table but turns the caption into a row and shifts the spanned cells.
    page = (f"<html><head><title>Cities</title></head><body><article><h1>Cities</h1>{PROSE}"
            "<table class='wikitable'><caption>Largest cities</caption>"
            "<tr><th>Rank</th><th>City</th><th colspan='2'>Population</th></tr>"
            "<tr><td>1</td><td rowspan='2'>Beta</td><td>900</td><td>2021</td></tr>"
            "<tr><td>2</td><td>800</td><td>2022</td></tr></table>"
            "<p>After the table comes more text about the cities and their growth over the decade.</p>"
            f"{PROSE}</article></body></html>")
    text = read(page)
    table = ("Largest cities\n\n"
             "| Rank | City | Population |  |\n|---|---|---|---|\n| 1 | Beta | 900 | 2021 |\n| 2 |  | 800 | 2022 |")
    before, found, after = text.partition("\n\n" + table + "\n\n")
    assert found, text
    assert before.endswith("The council published the budget for the coming year after a long debate.")
    assert after.startswith("After the table comes more text")
    assert text.count("Largest cities") == 1 and text.count("Beta") == 1 and LEFT_OUT not in text


def test_table_without_header_cells_gets_an_empty_header_row():
    text = read("<html><body><table><tr><td>a</td><td>b</td></tr><tr><td>c</td><td>d</td></tr></table></body></html>")
    assert text == "|  |  |\n|---|---|\n| a | b |\n| c | d |"


def test_page_without_tables_is_the_reader_view_unchanged():
    import trafilatura

    page = f"<html><head><title>News</title></head><body><article><h1>News</h1>{PROSE}<ul><li>a | b</li></ul>{PROSE}</article></body></html>"
    reader_view = trafilatura.extract(page, include_links=True, include_tables=True, favor_recall=True)
    assert read(page) == "# News\n\n" + reader_view


def test_long_table_is_cut_and_says_so():
    added = left_out_tables(f"<table>{HEADER}{rows(web_tables.MAX_ROWS + 5)}</table>")
    lines = added.splitlines()
    assert lines[0] == "| Name | Value | Flag |" and len(lines) == 2 + (web_tables.MAX_ROWS - 1) + 1
    assert lines[-2] == f"| Name {web_tables.MAX_ROWS - 2} | {(web_tables.MAX_ROWS - 2) * 10} | no |"
    assert lines[-1] == "[Table cut short: 6 more rows not shown.]"


def test_wide_table_and_large_spans_are_capped():
    width = web_tables.MAX_COLUMNS + 10
    head = "".join(f"<th>C{i}</th>" for i in range(width))
    body = "".join(f"<td>{i}</td>" for i in range(width))
    added = left_out_tables(f"<table><tr>{head}</tr><tr>{body}</tr>"
                            "<tr><td colspan='100000' rowspan='100000'>everywhere</td></tr><tr><td>x</td><td>y</td></tr></table>")
    lines = added.splitlines()
    assert {line.count(" | ") + 1 for line in lines[:1] + lines[2:-1]} == {web_tables.MAX_COLUMNS}
    assert lines[3].startswith("| everywhere |  |") and len(lines) == 2 + 3 + 1
    assert lines[-1] == f"[Table cut short: columns after the first {web_tables.MAX_COLUMNS} not shown.]"
    # The big cell covers MAX_SPAN columns of the rows under it, so the next row starts after them.
    spanned = [""] * web_tables.MAX_SPAN + ["x", "y"] + [""] * (web_tables.MAX_COLUMNS - web_tables.MAX_SPAN - 2)
    assert lines[4] == "| " + " | ".join(spanned) + " |"


def test_long_cell_is_cut():
    added = left_out_tables(f"<table><tr><th>A</th><th>B</th></tr><tr><td>{'w' * 5000}</td><td>1</td></tr><tr><td>2</td><td>3</td></tr></table>")
    assert "| " + "w" * (web_tables.MAX_CELL_CHARS - 1) + "… | 1 |" in added


def test_many_tables_are_capped():
    tables = "".join(f"<table><tr><th>Table</th><th>Row</th></tr><tr><td>T{i}</td><td>R{i}</td></tr></table>"
                     for i in range(web_tables.MAX_TABLES + 3))
    added = left_out_tables(tables)
    assert added.count("|---|---|") == web_tables.MAX_TABLES and f"T{web_tables.MAX_TABLES - 1} " in added
    assert f"T{web_tables.MAX_TABLES} " not in added
    assert added.endswith(f"[The page has 3 more tables; only the first {web_tables.MAX_TABLES} were read.]")


def test_table_too_large_to_show_whole_is_left_as_the_reader_view_printed_it():
    page = f"<html><head><title>Big</title></head><body><article>{PROSE}<table>{HEADER}{rows(web_tables.MAX_ROWS + 5)}</table>{PROSE}</article></body></html>"
    text = read(page, max_chars=100_000)
    assert text.count(f"| Name {web_tables.MAX_ROWS + 4} |") == 1
    assert "Table cut short" not in text and LEFT_OUT not in text


def test_long_output_pages_through_the_added_tables():
    page = (f"<html><head><title>Prices</title></head><body><article>{PROSE}{PROSE}</article>"
            f"<div class='data'><table>{HEADER}{rows(40)}</table></div></body></html>")
    whole = read(page, max_chars=100_000)
    parts, start = [], 0
    while True:
        part = read(page, max_chars=300, start=start)
        text, _, hint = part.rpartition("\n\n[")
        if not hint.endswith("]") or "call again with start=" not in hint:
            parts.append(part)
            break
        parts.append(text)
        start = int(hint.rsplit("start=", 1)[1].rstrip("]"))
    assert "".join(parts) == whole and whole.endswith("| Name 39 | 390 | yes |") and len(parts) > 3


def test_crafted_text_does_not_make_the_table_search_slow():
    import time

    cells = "".join("<tr>" + "<td>a</td>" * 20 + "</tr>" for _ in range(50)) + "<tr><td>b</td><td>c</td></tr>"
    started = time.perf_counter()
    web_tables.with_tables("a\n" * 1_000_000, f"<html><body><table>{cells}</table></body></html>")
    assert time.perf_counter() - started < 3
