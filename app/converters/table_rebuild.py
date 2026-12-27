"""Docling TableFormer tables with each cell's text re-read from the PDF.

TableFormer gets the STRUCTURE of a Hebrew table right (rows, columns, spans, cell
boxes), but docling fills the cells with Hebrew words in mirrored order and numbers
whose digit groups the text layer stores right-to-left. So the structure is kept and
every cell's text is re-read inside its box:

- words: the text layer's own (logical) order, clipped to the cell;
- numbers: rebuilt from glyph boxes, digits left to right (number_check.numeric_runs),
  mirrored accounting parentheses turned back: ')28,227(' -> '(28,227)'.

No model call: deterministic, and a number can only be one printed in that cell.
"""
from __future__ import annotations

import re

import pymupdf

from .number_check import numeric_runs

# Inside a number: a date (12/95), a time (18:30), a phone or reference number (03-6374354).
_JOINERS = "/:-"
_DIGITS = re.compile(r"[\d,.()]*\d(?:[\d,.()]|[/:-](?=[\d,.()]*\d))*")
_GLUED = re.compile(r"(?<=[א-ת])(?=\d)|(?<=\d)(?=[א-ת])")


def _unmirror(run: str) -> str:
    return f"({run[1:-1]})" if run.startswith(")") and run.endswith("(") else run


_GLYPH_W = 3.6  # pt: a digit's width at the body sizes of these reports


def _overlap(rect, run) -> float:
    """How much of the run's estimated body lies inside the cell, horizontally (0..1);
    0 when its line is outside the cell. A cell boundary may cut a number: '53,720'
    centred just outside the cell that holds most of it."""
    text, x, y = run
    if not rect.y0 <= y <= rect.y1:
        return 0.0
    half = len(text) * _GLYPH_W / 2
    return max(0.0, min(rect.x1, x + half) - max(rect.x0, x - half)) / (2 * half)


def cell_text(page, rect, runs) -> str:
    """The cell's text from the PDF: words in the text layer's order, the numbers
    replaced by the glyph-rebuilt runs that lie mostly inside the cell, in their place.
    When the text layer already has exactly those numbers, its text is kept: each number
    stays where it stands in the sentence."""
    text = " ".join(page.get_text("text", clip=rect).split())
    inside = [_unmirror(r[0]) for r in runs if _overlap(rect, r) > 0.5]
    if not inside:
        return text
    if sorted(_DIGITS.findall(text)) == sorted(inside):
        return _GLUED.sub(" ", text).strip(" ,")
    words = _DIGITS.sub("\0", text)
    if "\0" not in words:
        return " ".join([text, *inside]).strip()
    head, _, tail = words.partition("\0")
    tail = tail.replace("\0", "")
    return " ".join(p for p in (head.strip(" ,"), " ".join(inside), tail.strip(" ,")) if p)


def rebuild(doc, pdf) -> None:
    """Re-read every table cell of a DoclingDocument from ``pdf`` (pymupdf, same file)."""
    from docling_core.types.doc import CoordOrigin
    runs: dict[int, list] = {}
    for table in doc.tables:
        if not table.prov:
            continue
        page_no = table.prov[0].page_no
        page = pdf[page_no - 1]
        height = doc.pages[page_no].size.height
        if page_no not in runs:
            runs[page_no] = numeric_runs(page, _JOINERS)
        for cell in table.data.table_cells:
            if cell.bbox is None:
                continue
            b = cell.bbox if cell.bbox.coord_origin == CoordOrigin.TOPLEFT else cell.bbox.to_top_left_origin(height)
            cell.text = cell_text(page, pymupdf.Rect(b.l, b.t, b.r, b.b) + (-1, -1, 1, 1), runs[page_no])


def as_json(doc) -> list[list[dict]]:
    """Each table as its cells: row, col, spans, header flag, text."""
    return [[{"row": c.start_row_offset_idx, "col": c.start_col_offset_idx, "row_span": c.row_span,
              "col_span": c.col_span, "header": c.column_header, "text": c.text}
             for c in t.data.table_cells] for t in doc.tables]


def docling_pages(document, source) -> dict[int, str]:
    """``{page number: markdown}``, every table cell of a PDF re-read from the PDF first.
    What goes on over a page break is on the page it starts on.
    docling's own Hebrew cell text has mirrored words and reversed digit groups: on the
    bench 319 wrong numbers on 20 table pages, 6 after the rebuild. A table whose rows
    docling drew wrong is laid out again from the page (table_rows). Cells docling did not
    structure (TableFormer off) carry no boxes and are left as they are."""
    if getattr(document, "tables", None) and str(source).lower().endswith(".pdf"):
        from .table_rows import repair
        with pymupdf.open(str(source)) as pdf:
            rebuild(document, pdf)
            for table in document.tables:
                if table.prov:
                    page_no = table.prov[0].page_no
                    repair(table, pdf[page_no - 1], document.pages[page_no].size.height)
    return {n: document.export_to_markdown(page_no=n) for n in sorted(document.pages)}
