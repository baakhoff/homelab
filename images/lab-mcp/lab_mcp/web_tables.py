"""HTML tables as Markdown tables, for web_read.

The reader view (trafilatura) keeps the text of a page's main content. Its
tables come out in three ways that lose rows and columns: a caption printed as
a row, no header line under a table without header cells, and, on short pages,
one cell per line with no table at all. A table outside the part it takes for
the content is left out entirely.

`with_tables` reads the tables from the page's own HTML and puts each one, as
a Markdown table, where the reader view printed it. A table it left out is
added after the text, unless it sits in the site's menus, header, footer,
sidebars, comments or related links. A table is never shown twice. Every
size is capped: see the MAX_ values.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

LEFT_OUT = "[Tables from the page's HTML that the reader view left out:]"
MAX_TABLES = 50  # tables read from one page
MAX_ROWS = 1000  # rows shown from one table
MAX_COLUMNS = 50  # columns shown from one table
MAX_SPAN = 20  # the most rows or columns one cell is taken to cover
MAX_CELL_CHARS = 2000  # characters shown from one cell
MAX_FLAT_CHARS = 20_000  # the longest table text looked for in the reader view's text as plain lines

_BLOCK = re.compile(r"(?:^[ \t]*\|.*\|[ \t]*(?:\n|\Z))+", re.M)
_SEPARATOR = re.compile(r"[\s|:-]*")
_PIPE = re.compile(r"(?<!\\)\|")
_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_HIDDEN = ("script", "style", "noscript", "template")
_BREAKS = ("br", "p", "div", "li", "ul", "ol", "pre", "blockquote", "dt", "dd", "hr",
           "h1", "h2", "h3", "h4", "h5", "h6")
_LAYOUT_ROLES = ("presentation", "none")
_FURNITURE_TAGS = ("nav", "header", "footer", "aside")
_FURNITURE_ROLES = ("navigation", "banner", "contentinfo", "complementary", "search")
_FURNITURE_WORDS = re.compile(
    r"(?<![a-z0-9])(?:nav|navbar|navigation|menu|sidebar|footer|related|comments?|share|social|breadcrumbs?|"
    r"cookies?|banner|widgets?|ads?|advert\w*)(?![a-z0-9])", re.I)
_EMPTY = ("", "")


@dataclass
class Table:
    rows: list[list[str]]  # each cell's text
    cells: list[list[str]]  # the same, with links as Markdown links
    header: bool  # the first row is header cells
    caption: str = ""
    furniture: bool = False  # in the site's menus, header, footer, sidebars, comments or related links
    cut: str = ""  # what was not shown, when the table is larger than the caps

    def words(self) -> set[str]:
        return {_squeeze(cell) for row in self.rows for cell in row} - {""}

    def plain(self) -> str:
        """The cell texts in reading order, without any whitespace."""
        return "".join(_squeeze(cell) for row in self.rows for cell in row)

    def markdown(self) -> str:
        width = max(len(row) for row in self.cells)
        grid = [[_escape(cell) for cell in row] + [""] * (width - len(row)) for row in self.cells]
        head, body = (grid[0], grid[1:]) if self.header else ([""] * width, grid)
        lines = [_line(head), "|" + "---|" * width] + [_line(row) for row in body]
        if self.cut:
            lines.append(f"[Table cut short: {self.cut} not shown.]")
        return (self.caption + "\n\n" if self.caption else "") + "\n".join(lines)


def _line(cells: list[str]) -> str:
    return "| " + " | ".join(cells) + " |"


def _escape(text: str) -> str:
    """A pipe inside a cell, escaped so that it does not end the cell. A backslash before it is doubled."""
    return re.sub(r"(\\*)\|", lambda match: match.group(1) * 2 + "\\|", text)


def _squeeze(text: str) -> str:
    return "".join(text.split())


def _short(text: str) -> str:
    return text if len(text) <= MAX_CELL_CHARS else text[: MAX_CELL_CHARS - 1] + "…"


def _cell(cell: Any) -> tuple[str, str]:
    """A cell's text on one line, and the same with its links as Markdown links."""
    for hidden in list(cell.iter(*_HIDDEN)):
        hidden.drop_tree()
    for element in cell.iter(*_BREAKS):
        element.text, element.tail = " " + (element.text or ""), " " + (element.tail or "")
    text = " ".join(cell.text_content().split())
    for link in list(cell.iter("a")):
        href = " ".join((link.get("href") or "").split())
        words = " ".join(link.text_content().split())
        if href and words and not href.lower().startswith("javascript:"):
            for child in list(link):
                link.remove(child)
            link.text = f"[{words}]({href})"
    return _short(text), _short(" ".join(cell.text_content().split()))


def page_tables(source: str) -> tuple[list[Table], int]:
    """The page's data tables, at most MAX_TABLES, and how many more tables it has."""
    import lxml.etree
    import lxml.html

    try:
        document = lxml.html.fromstring(source.encode("utf-8", "replace"),
                                        parser=lxml.html.HTMLParser(encoding="utf-8"))
    except (ValueError, TypeError, lxml.etree.ParserError):
        return [], 0
    found = list(document.iter("table"))
    layout = {id(ancestor) for element in found for ancestor in element.iterancestors("table")}
    tables: list[Table] = []
    more = 0
    for element in found:
        if id(element) in layout or (element.get("role") or "").lower() in _LAYOUT_ROLES:
            continue  # a layout table: any table inside it is read on its own
        if len(tables) >= MAX_TABLES:
            more += 1
            continue
        table = _read(element)
        if table:
            tables.append(table)
    return tables, more


def _read(element: Any) -> Table | None:
    rows: list[list[str]] = []
    cells: list[list[str]] = []
    header = wide = False
    pending: dict[int, int] = {}  # column: rows a cell above still covers
    found = element.xpath("./tr|./thead/tr|./tbody/tr|./tfoot/tr")
    more_rows = 0
    for index, row in enumerate(found):
        if len(rows) >= MAX_ROWS:
            more_rows = len(found) - index
            break
        row_cells = row.xpath("./td|./th")
        placed, cut = _place(row_cells, pending)
        wide = wide or cut
        if not any(text for text, _ in placed):
            continue
        if not rows:
            header = all(cell.tag == "th" for cell in row_cells)
        rows.append([text for text, _ in placed])
        cells.append([markdown for _, markdown in placed])
    filled_columns = len({column for row in rows for column, text in enumerate(row) if text})
    if len(rows) < 2 or filled_columns < 2:
        return None
    caption = element.find("caption")
    notes = ([f"{more_rows} more rows"] if more_rows else []) + ([f"columns after the first {MAX_COLUMNS}"] if wide else [])
    return Table(rows, cells, header,
                 caption=_cell(caption)[0] if caption is not None else "",
                 furniture=_furniture(element), cut=" and ".join(notes))


def _span(cell: Any, name: str) -> int:
    try:
        return max(1, min(int(cell.get(name) or 1), MAX_SPAN))
    except ValueError:
        return 1


def _place(row_cells: list[Any], pending: dict[int, int]) -> tuple[list[tuple[str, str]], bool]:
    """One row's cells by column, and whether some were past MAX_COLUMNS.

    A cell that covers several places is shown once, with empty cells in the
    other places it covers, so that every other cell stays in its column.
    """
    placed: list[tuple[str, str]] = []
    wide = False

    def covered() -> None:
        while len(placed) < MAX_COLUMNS and pending.get(len(placed), 0) > 0:
            pending[len(placed)] -= 1
            placed.append(_EMPTY)

    for cell in row_cells:
        covered()
        across = min(_span(cell, "colspan"), MAX_COLUMNS - len(placed))
        if across <= 0:
            wide = True
            break
        down = _span(cell, "rowspan")
        content = _cell(cell)
        for offset in range(across):
            if down > 1:
                pending[len(placed)] = down - 1
            placed.append(content if offset == 0 else _EMPTY)
    last = max((column for column, left in pending.items() if left > 0), default=-1)
    while len(placed) <= last and len(placed) < MAX_COLUMNS:
        if pending.get(len(placed), 0) > 0:
            pending[len(placed)] -= 1
        placed.append(_EMPTY)
    return placed, wide


def _furniture(element: Any) -> bool:
    """Whether the table sits in the site's menus, header, footer, sidebars, comments or related links."""
    for ancestor in element.iterancestors():
        if ancestor.tag in _FURNITURE_TAGS or (ancestor.get("role") or "").lower() in _FURNITURE_ROLES:
            return True
        if _FURNITURE_WORDS.search(f"{ancestor.get('class') or ''} {ancestor.get('id') or ''}"):
            return True
    return False


def with_tables(main: str, source: str) -> str:
    """`main`, the reader view's text of the HTML page `source`, with the page's tables as Markdown tables."""
    if "<table" not in source.lower():
        return main
    tables, more = page_tables(source)
    blocks = [(match.start(), match.start() + len(match.group().rstrip("\n")), _block_words(match.group()))
              for match in _BLOCK.finditer(main)]
    used: set[int] = set()
    edits: list[tuple[int, int, str]] = []
    done: set[str] = set()
    left_out: list[str] = []
    squeezed = _Squeezed()
    for table in tables:
        markdown = table.markdown()
        span = _matching_block(blocks, used, table.words())
        if span is None and not table.cut:
            span = _flattened(main, squeezed, table)
        if span is not None:
            if not table.cut and not any(start < span[1] and span[0] < end for start, end, _ in edits):
                edits.append((*_with_caption_line(main, span, table.caption), markdown))
        elif markdown not in done and not table.furniture:
            left_out.append(markdown)
        done.add(markdown)
    for start, end, markdown in sorted(edits, reverse=True):
        before, after = main[:start].rstrip("\n"), main[end:].lstrip("\n")
        main = before + ("\n\n" if before else "") + markdown + ("\n\n" if after else "") + after
    if left_out:
        main = main.rstrip("\n") + "\n\n" + LEFT_OUT + "\n\n" + "\n\n".join(left_out)
    if more:
        main = main.rstrip("\n") + f"\n\n[The page has {more} more tables; only the first {MAX_TABLES} were read.]"
    return main


def _block_words(block: str) -> set[str]:
    """The cell texts of a Markdown table the reader view printed, without links' targets or whitespace."""
    words = set()
    for line in block.splitlines():
        line = line.strip()
        if _SEPARATOR.fullmatch(line):
            continue
        for cell in _PIPE.split(line[1:-1]):
            text = _squeeze(_LINK.sub(r"\1", cell).replace("\\|", "|"))
            if text:
                words.add(text)
    return words


def _matching_block(blocks: list[tuple[int, int, set[str]]], used: set[int], words: set[str]) -> tuple[int, int] | None:
    """The first printed table not yet matched that shares at least half its cells with `words`, both ways."""
    for index, (start, end, block) in enumerate(blocks):
        common = len(block & words)
        if index not in used and common and common * 2 >= len(words) and common * 2 >= len(block):
            used.add(index)
            return start, end
    return None


def _flattened(main: str, squeezed: _Squeezed, table: Table) -> tuple[int, int] | None:
    """Where `main` holds the table's text as whole lines with no table markup.

    The reader view does this only on short pages, so longer texts and tables
    are not searched, and only the first few places the text is found are tried.
    """
    wanted = table.plain()
    if not wanted or len(wanted) > MAX_FLAT_CHARS or len(main) > MAX_FLAT_CHARS * 10:
        return None
    text, positions = squeezed.get(main)
    found = text.find(wanted)
    for _ in range(20):
        if found < 0:
            break
        start, end = positions[found], positions[found + len(wanted) - 1] + 1
        line_end = main.find("\n", end)
        if not main[main.rfind("\n", 0, start) + 1 : start].strip() and not main[end : None if line_end < 0 else line_end].strip():
            return start, end
        found = text.find(wanted, found + 1)
    return None


class _Squeezed:
    """`main` without whitespace, and where each of its characters is in `main`; worked out once, when first needed."""

    def __init__(self) -> None:
        self.value: tuple[str, list[int]] | None = None

    def get(self, main: str) -> tuple[str, list[int]]:
        if self.value is None:
            positions = [index for index, char in enumerate(main) if not char.isspace()]
            self.value = ("".join(main[index] for index in positions), positions)
        return self.value


def _with_caption_line(main: str, span: tuple[int, int], caption: str) -> tuple[int, int]:
    """`span`, widened to the line before it when that line is the table's caption."""
    start, end = span
    if caption:
        before = main[:start].rstrip()
        line_start = before.rfind("\n") + 1
        if _squeeze(before[line_start:]) == _squeeze(caption):
            return line_start, end
    return start, end
