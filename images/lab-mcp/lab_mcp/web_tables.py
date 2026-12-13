"""Best-effort HTML tables for web_read, without guessing from prose."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from itertools import islice
from typing import Any
from unicodedata import normalize
from uuid import uuid4

LEFT_OUT = "[Tables recovered from the page's HTML (best effort; may overlap the reader view):]"
MAX_TABLES = 50  # tables read from one page
MAX_ROWS = 1000  # rows shown from one table
MAX_COLUMNS = 50  # columns shown from one table
MAX_SPAN = 20  # the most rows or columns one cell is taken to cover
MAX_CELL_CHARS = 2000  # characters shown from one cell
MAX_FLAT_CHARS = 20_000  # the longest table text looked for in the reader view's text as plain lines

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
    element: Any  # original source node, for short pages with an exact text dump
    rows: list[list[str]]  # cell text, without Markdown links
    cells: list[list[str]]  # cell text with links as Markdown links
    header: bool  # the first row is header cells
    caption: str
    caption_text: str
    furniture: bool  # in the site's menus, header, footer, sidebars, comments or related links
    cut: str  # what was not shown, when the table is larger than the caps

    def can_replace(self) -> bool:
        # A slice, including a clipped cell, cannot replace more complete text.
        return not self.cut and not any(len(cell) == MAX_CELL_CHARS and cell.endswith("…")
                                        for row in ([self.caption], *self.cells) for cell in row)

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


def _text(text: str) -> str:
    return normalize("NFC", " ".join(text.split()))


def _short(text: str) -> str:
    return text if len(text) <= MAX_CELL_CHARS else text[: MAX_CELL_CHARS - 1] + "…"


def _cell(cell: Any, *, reader: bool = False) -> tuple[str, str]:
    """A cell's text on one line, and the same with its links as Markdown links."""
    cell = deepcopy(cell)  # keep the original DOM for the short-page provenance check
    if not reader:
        for hidden in list(cell.iter(*_HIDDEN)):
            hidden.drop_tree()
    breaks = (*_BREAKS, "lb", "list", "item", "quote", "head") if reader else _BREAKS
    for element in cell.iter(*breaks):
        element.text, element.tail = " " + (element.text or ""), " " + (element.tail or "")
    text = " ".join("".join(cell.itertext()).split())
    tag, target = ("ref", "target") if reader else ("a", "href")
    for link in list(cell.iter(tag)):
        href = " ".join((link.get(target) or "").split())
        words = " ".join("".join(link.itertext()).split())
        if href and words and not href.lower().startswith("javascript:"):
            for child in list(link):
                link.remove(child)
            link.text = f"[{words}]({href})"
    markdown = " ".join("".join(cell.itertext()).split())
    return (text, markdown) if reader else (_short(text), _short(markdown))


def _page_tables(source: str) -> tuple[Any, list[Table], int]:
    """The source DOM, its first MAX_TABLES data tables, and the count beyond that."""
    import lxml.etree
    import lxml.html

    try:
        document = lxml.html.document_fromstring(source.encode("utf-8", "replace"),
                                                parser=lxml.html.HTMLParser(encoding="utf-8"))
    except (ValueError, TypeError, lxml.etree.ParserError):
        return None, [], 0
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
    return document, tables, more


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
    caption_text, caption_markdown = _cell(caption) if caption is not None else _EMPTY
    notes = ([f"{more_rows} more rows"] if more_rows else []) + ([f"columns after the first {MAX_COLUMNS}"] if wide else [])
    return Table(element, rows, cells, header, caption=caption_markdown, caption_text=caption_text,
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


def extract(source: str) -> str | None:
    """Use the same reader view, retaining its table nodes before serialization."""
    import trafilatura

    if "<table" not in source.lower():
        return trafilatura.extract(source, include_links=True, include_tables=True, favor_recall=True)

    from trafilatura.core import determine_returnstring
    from trafilatura.settings import Extractor

    # Same options and serialization as trafilatura 2.3.1's extract(...).
    options = Extractor(output_format="txt", links=True, tables=True, recall=True)
    document = trafilatura.bare_extraction(source, options=options)
    if document is None or isinstance(document, dict):
        return None

    def render() -> str:
        return determine_returnstring(document, options)

    main = render()
    return with_tables(main, source, body=document.body, render=render) if main.strip() else main


def with_tables(main: str, source: str, *, body: Any = None, render: Callable[[], str] | None = None) -> str:
    """Reformat only proven tables. Append distinct, unmatched HTML tables as a labeled fallback."""
    document, tables, more = _page_tables(source)
    represented: set[str] = set()
    if tables and body is not None and render is not None:
        main, represented = _replace_reader_tables(main, body, render, tables)
        if len(tables) == 1 and not more and not represented:
            flat = _flattened_short_page(main, body, document, tables[0])
            if flat is not None:
                main = flat
                represented.add(tables[0].markdown())

    extra = dict.fromkeys(markdown for table in tables if not table.furniture
                          if (markdown := table.markdown()) not in represented)
    if extra:
        main = main.rstrip("\n") + "\n\n" + LEFT_OUT + "\n\n" + "\n\n".join(extra)
    if more:
        main = main.rstrip("\n") + f"\n\n[The page has {more} more tables; only the first {MAX_TABLES} were read.]"
    return main


Cell = tuple[str, str]
Row = tuple[Cell, ...]
Grid = tuple[Row, ...]


def _row(cells: list[Cell]) -> Row:
    # The extractor pads rows to the widest row; trailing blank padding need not agree.
    while cells and cells[-1] == _EMPTY:
        cells.pop()
    return tuple(cells)


def _reader_rows(node: Any) -> tuple[list[Row], list[bool], bool, bool] | None:
    """Get bounded rows from actual reader table nodes, not lines that look like a table."""
    rows, heads = [], []
    wide = False
    if node.text and node.text.strip():
        return None
    # An HTML caption can occupy a separate row in the reader tree.
    for row in islice(node, MAX_ROWS + 2):
        if row.tag != "row" or (row.text and row.text.strip()) or (row.tail and row.tail.strip()):
            return None
        if len(rows) == MAX_ROWS + 1:
            return rows, heads, wide, True
        cells = []
        for cell in islice(row, MAX_COLUMNS):
            if cell.tag != "cell" or (cell.tail and cell.tail.strip()):
                return None
            cells.append(_cell(cell, reader=True))
        if any(cell != _EMPTY for cell in cells):
            rows.append(_row(cells))
            heads.append(any(cell.get("role") == "head" for cell in islice(row, MAX_COLUMNS)))
        wide |= len(row) > MAX_COLUMNS
    return rows, heads, wide, len(node) > MAX_ROWS + 1


def _replace_reader_tables(main: str, body: Any, render: Callable[[], str],
                           tables: list[Table]) -> tuple[str, set[str]]:
    from lxml.etree import Element

    # Exact ordered grid, including cell boundaries, normalized whitespace, and link targets.
    # Keep distinct source renderings for a key: a collision must not choose one arbitrarily.
    candidates: dict[tuple[Cell, bool, Grid, bool], list[tuple[Table, str]]] = defaultdict(list)
    for table in tables:
        grid = tuple(_row(list(zip(text, linked))) for text, linked in zip(table.rows, table.cells))
        candidates[(table.caption_text, table.caption), table.header, grid, bool(table.cut)].append((table, table.markdown()))

    prefix = f"LABTABLE{uuid4().hex}X"
    replacements: dict[str, str] = {}
    represented: set[str] = set()
    for node in islice((node for node in body if node.tag == "table"), MAX_TABLES):
        if (result := _reader_rows(node)) is None:
            continue
        rows, headers, wide, more = result
        matches: list[tuple[Table, str]] = []
        clipped = False
        for skip in (0, 1):
            if len(rows) <= skip or (skip and (len(rows[0]) != 1 or not headers[0])):
                continue
            caption = rows[0][0] if skip else _EMPTY
            grid = tuple(rows[skip:skip + MAX_ROWS])
            cut = wide or more or len(rows) - skip > MAX_ROWS
            # A capped comparison can only suppress a duplicate fallback; it never licenses editing.
            limited = tuple(tuple((_short(text), _short(linked)) for text, linked in row) for row in grid)
            limited_caption = (_short(caption[0]), _short(caption[1]))
            hit = candidates.get((limited_caption, headers[skip], limited, cut), ())
            if hit:
                matches.extend(hit)
                clipped |= cut or limited != grid or limited_caption != caption
        if not matches:
            continue
        outputs = {markdown for _, markdown in matches}
        represented.update(outputs)
        if len(outputs) != 1:
            continue  # content is present, but the source shape is not unambiguous
        markdown = outputs.pop()
        if clipped or not all(table.can_replace() for table, _ in matches) or prefix in main:
            continue
        marker = f"{prefix}{len(replacements)}Z"
        paragraph = Element("p")
        paragraph.text, paragraph.tail = marker, node.tail
        body.replace(node, paragraph)
        replacements[marker] = markdown

    if not replacements:
        return main, represented
    marked = render()
    # The sentinels come from the known AST positions. Require each to survive as a single
    # line before splicing; if serialization changes, return the original reader text.
    spans = list(re.finditer(rf"(?m)^{prefix}[0-9]+Z$", marked))
    if [match[0] for match in spans] != list(replacements):
        return main, represented
    parts, start = [], 0
    for match in spans:
        parts.extend((marked[start:match.start()].strip("\n"), replacements[match[0]]))
        start = match.end()
    parts.append(marked[start:].strip("\n"))
    return "\n\n".join(filter(None, parts)), represented


def _flattened_short_page(main: str, reader_body: Any, document: Any, table: Table) -> str | None:
    """Only restore a flattened table when the whole reader text is an exact source-body dump."""
    if (len(main) > MAX_FLAT_CHARS * 10 or not table.can_replace() or table.furniture
            or len(reader_body) != 1 or reader_body[0].tag != "p" or len(reader_body[0])):
        return None
    body = document.find("body")
    if body is None:
        return None
    # Require all nonempty source text nodes to match the reader in order, not just a
    # subsequence of words that might also occur in a paragraph or a literal example.
    lines, owned = [], []
    for fragment in body.xpath(".//text()"):
        line = _text(fragment)
        if not line:
            continue
        parent = fragment.getparent()
        if fragment.is_tail:
            parent = parent.getparent()
        if parent is table.element or any(p is table.element for p in parent.iterancestors()):
            owned.append(len(lines))
        lines.append(line)
    if (not owned or owned != list(range(owned[0], owned[-1] + 1)) or main != "\n".join(lines)
            or sum(len(lines[i]) for i in owned) > MAX_FLAT_CHARS):
        return None
    grid_text = [_text(cell) for row in ([table.caption_text], *table.rows) for cell in row if cell]
    if lines[owned[0]:owned[-1] + 1] != grid_text:
        return None  # visible text inside the element is not necessarily part of its grid
    return "\n\n".join(filter(None, ("\n".join(lines[:owned[0]]), table.markdown(),
                                         "\n".join(lines[owned[-1] + 1:]))))
