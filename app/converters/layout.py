"""One page's layout boxes from a DoclingDocument, for the Inspect layout overlay.

Boxes are fractions of the page, top-left origin ``[left, top, right, bottom]`` —
the same convention as the image tags (image_ids.py), so the frontend draws both
the same way. Table cells carry boxes only when TableFormer ran (dbank's
``table_structure``); without it a table is its outline alone.
"""

from __future__ import annotations

from typing import Any, Optional

#: docling label -> the overlay's kind (its colour). Anything else is "text".
_KINDS = {
    "title": "heading", "section_header": "heading",
    "page_header": "furniture", "page_footer": "furniture",
    "picture": "picture", "chart": "picture",
    "caption": "caption", "footnote": "caption",
    "list_item": "list",
    "formula": "formula", "code": "formula",
}


def _box(bbox: Any, width: float, height: float) -> Optional[list[float]]:
    if bbox is None or not width or not height:
        return None
    tl = bbox.to_top_left_origin(page_height=height)
    return [round(max(0.0, min(1.0, v)), 4)
            for v in (tl.l / width, tl.t / height, tl.r / width, tl.b / height)]


def page_boxes(doc: Any, page_no: int) -> dict:
    """``{"blocks": [{kind, label, bbox}], "tables": [{bbox, rows, cols, cells}]}`` for
    page ``page_no`` (1-based). Tables are not repeated in ``blocks``."""
    page = (getattr(doc, "pages", None) or {}).get(page_no)
    size = getattr(page, "size", None)
    if doc is None or size is None:
        return {"blocks": [], "tables": []}
    w, h = size.width, size.height
    blocks: list[dict] = []
    tables: list[dict] = []
    for item, _level in doc.iterate_items(page_no=page_no):
        prov = next((p for p in (getattr(item, "prov", None) or []) if p.page_no == page_no), None)
        if prov is None:
            continue
        label = str(getattr(getattr(item, "label", None), "value", getattr(item, "label", "")))
        box = _box(prov.bbox, w, h)
        if box is None:
            continue
        if label == "table":
            data = item.data
            tables.append({
                "bbox": box, "rows": data.num_rows, "cols": data.num_cols,
                "cells": [{"row": c.start_row_offset_idx, "col": c.start_col_offset_idx,
                           "row_span": c.row_span, "col_span": c.col_span,
                           "header": bool(c.column_header or c.row_header),
                           "bbox": _box(c.bbox, w, h)}
                          for c in data.table_cells if c.bbox is not None],
            })
        else:
            blocks.append({"kind": _KINDS.get(label, "text"), "label": label, "bbox": box})
    return {"blocks": blocks, "tables": tables}
