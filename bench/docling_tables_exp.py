"""Docling TableFormer tables on Hebrew pages — no model calls.

    python bench/docling_tables_exp.py <variant>      match | nomatch | rebuild | rebuild_fast

match / nomatch   docling's own table cells (TableFormer, cell matching on / off)
rebuild           TableFormer's structure (rows, columns, spans, cell boxes), each cell's text
                  re-read from the PDF inside the cell box: words in the text layer's
                  (logical) order, numbers rebuilt from glyph boxes (digits left to right)
rebuild_fast      the same with TableFormer's FAST mode

Writes runs/docling_tf_<variant>/ in the bench format (report picks it up) and
<item>.tables.json with each table as JSON cells.
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(HERE), str(HERE / "bench")]

import pymupdf  # noqa: E402
from hebrew_lanes_bench import OUT, score  # noqa: E402

VARIANT = sys.argv[1]
KINDS = {"table", "finance", "bank", "prose", "mixed"}


def converter():
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import TableFormerMode
    from docling.document_converter import DocumentConverter, PdfFormatOption
    from app.converters.docling_options import pdf_pipeline_options
    opts = pdf_pipeline_options(do_ocr=False, do_table_structure=True)
    opts.table_structure_options.do_cell_matching = VARIANT != "nomatch"
    opts.table_structure_options.mode = TableFormerMode.FAST if VARIANT == "rebuild_fast" else TableFormerMode.ACCURATE
    return DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)})


def main() -> None:
    items = {k: v for k, v in json.loads((OUT / "corpus.json").read_text()).items() if v["kind"] in KINDS}
    dest = OUT / "runs" / f"docling_tf_{VARIANT}"
    dest.mkdir(parents=True, exist_ok=True)
    conv = converter()
    for name, item in items.items():
        if (dest / f"{name}.json").exists():
            continue
        t = time.time()
        doc = conv.convert(item["pdf"]).document
        if VARIANT.startswith("rebuild"):
            from app.converters.table_rebuild import rebuild
            with pymupdf.open(item["pdf"]) as pdf:
                rebuild(doc, pdf)
        md = doc.export_to_markdown()
        secs = time.time() - t
        tables = [[{"row": c.start_row_offset_idx, "col": c.start_col_offset_idx,
                    "row_span": c.row_span, "col_span": c.col_span, "header": c.column_header, "text": c.text}
                   for c in tb.data.table_cells] for tb in doc.tables]
        (dest / f"{name}.md").write_text(md)
        (dest / f"{name}.tables.json").write_text(json.dumps(tables, ensure_ascii=False))
        rec = {"item": name, "kind": item["kind"], "pages": item["pages"], "secs": secs, "error": "",
               "tables": len(tables), **score(md, item)}
        (dest / f"{name}.json").write_text(json.dumps(rec, ensure_ascii=False))
        print(f"{VARIANT:12} {name:40} {secs:5.1f}s tables={len(tables)} inv={rec['num_invented']} "
              f"order={rec.get('pairs_hit', 0)}/{rec.get('pairs_out', 0)}", flush=True)


if __name__ == "__main__":
    main()
