"""Two mistakes of docling's layout model in a PDF, repaired from the PDF itself.

- A short heading taken for a picture: docling keeps its text inside the picture and the
  export writes only an image placeholder. Where the page draws nothing in the picture's
  box, the picture is replaced by its text.
- A table box that ends inside the table's last row: the row is written as a line of text
  after the table. Where that line's words stand under the table's
  columns, it becomes the table's last row.

What does not match exactly is left as docling wrote it. Runs before the table cells are
re-read (table_rebuild), which fills in the new row's text.
"""
from __future__ import annotations

import pymupdf

_WORD_GAP = 6.0  # pt: words closer than this are one cell's text


def _rect(prov, doc) -> pymupdf.Rect:
    b = prov.bbox.to_top_left_origin(doc.pages[prov.page_no].size.height)
    return pymupdf.Rect(b.l, b.t, b.r, b.b)


def _draws_nothing(page, box) -> bool:
    """No image, line or shape of the page touches ``box``; a filled area around all of it
    is the page's background."""
    for kind, rect in page.get_bboxlog():
        r = pymupdf.Rect(rect)
        if "text" in kind or r.x1 < box.x0 or r.x0 > box.x1 or r.y1 < box.y0 or r.y0 > box.y1:
            continue
        if not (kind.startswith("fill-") and kind != "fill-image" and r.contains(box)):
            return False
    return True


def _text_pictures(doc, pdf) -> None:
    from docling_core.types.doc import TextItem
    for pic in list(doc.pictures):
        inside = [ref.resolve(doc) for ref in pic.children]
        if not pic.prov or not inside or not all(isinstance(i, TextItem) for i in inside):
            continue
        page = pdf[pic.prov[0].page_no - 1]
        if page.rotation or not _draws_nothing(page, _rect(pic.prov[0], doc)):
            continue
        parent = pic.parent.resolve(doc)
        at = next(i for i, ref in enumerate(parent.children) if ref.cref == pic.self_ref)
        parent.children[at + 1:at + 1] = pic.children
        for item in inside:
            item.parent = pic.parent
        pic.children = []
        doc.delete_items(node_items=[pic])


def _columns(table) -> dict[int, tuple[float, float]]:
    """Column -> left and right edge of its cells."""
    edges: dict[int, tuple[float, float]] = {}
    for c in table.data.table_cells:
        if c.bbox is not None and c.col_span == 1:
            l, r = edges.get(c.start_col_offset_idx, (c.bbox.l, c.bbox.r))
            edges[c.start_col_offset_idx] = (min(l, c.bbox.l), max(r, c.bbox.r))
    return edges


def _row_cells(page, box, columns) -> dict[int, pymupdf.Rect] | None:
    """The line in ``box`` as column -> box of its words; None when it is not one line with
    every group of words under a column of its own, two columns at least."""
    words = [pymupdf.Rect(w[:4]) for w in sorted(page.get_text("words"))
             if box.contains(pymupdf.Point((w[0] + w[2]) / 2, (w[1] + w[3]) / 2))]
    if not words or max(w.y0 for w in words) > min(w.y1 for w in words):
        return None
    groups = [words[0]]
    for w in words[1:]:
        if w.x0 - groups[-1].x1 < _WORD_GAP:
            groups[-1] |= w
        else:
            groups.append(w)
    cells: dict[int, pymupdf.Rect] = {}
    for g in groups:
        under = [c for c, (l, r) in columns.items() if min(r, g.x1) > max(l, g.x0)]
        if len(under) != 1 or under[0] in cells:
            return None
        cells[under[0]] = g
    return cells if len(cells) > 1 else None


def _cut_rows(doc, pdf) -> None:
    from docling_core.types.doc import BoundingBox, CoordOrigin, TableCell
    for table in doc.tables:
        columns = _columns(table) if table.prov else {}
        if not columns:
            continue
        page_no = table.prov[0].page_no
        page, box = pdf[page_no - 1], _rect(table.prov[0], doc)
        if page.rotation:
            continue
        for item in doc.texts:
            if not item.prov or item.prov[0].page_no != page_no:
                continue
            line = _rect(item.prov[0], doc)
            # The table's bottom edge runs through the line.
            if not line.y0 < box.y1 < line.y1 or line.x1 < box.x0 or line.x0 > box.x1:
                continue
            # Left alone when the table already has a cell on that line.
            last = max(c.bbox.b for c in table.data.table_cells if c.bbox is not None)
            cells = _row_cells(page, line, columns)
            if cells is None or last > (line.y0 + line.y1) / 2:
                continue
            row = table.data.num_rows
            table.data.table_cells += [
                TableCell(text="", start_row_offset_idx=row, end_row_offset_idx=row + 1,
                          start_col_offset_idx=c, end_col_offset_idx=c + 1,
                          bbox=BoundingBox(l=r.x0, t=r.y0, r=r.x1, b=r.y1, coord_origin=CoordOrigin.TOPLEFT))
                for c, r in sorted(cells.items())]
            table.data.num_rows = row + 1
            # The table's box takes the row in: table_rows lays a table out again from its box.
            old, height = table.prov[0].bbox, doc.pages[page_no].size.height
            grown = old.to_top_left_origin(height)
            grown.b = max(r.y1 for r in cells.values())
            table.prov[0].bbox = (grown if old.coord_origin == CoordOrigin.TOPLEFT
                                  else grown.to_bottom_left_origin(height))
            doc.delete_items(node_items=[item])
            break


def repair(doc, pdf) -> None:
    """Repair ``doc`` (a DoclingDocument) in place from ``pdf`` (pymupdf, same file)."""
    _text_pictures(doc, pdf)
    _cut_rows(doc, pdf)
