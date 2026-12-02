"""Docling speed knobs for dbank's docling pass (no OCR, no TableFormer), on CPU, 1 thread.

    python bench/docling_speed_exp.py

Per setting: s/page, Hebrew word precision/recall and reading order vs the text layer,
and tables detected (dbank routes table pages on docling's detection).
"""
from __future__ import annotations

import json
import sys
import time
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(HERE), str(HERE / "bench")]
from hebrew_lanes_bench import OUT, score  # noqa: E402

KINDS = {"table", "finance", "prose", "bank"}


def build(backend: str, layout: str):
    from docling.backend.docling_parse_v4_backend import DoclingParseV4DocumentBackend
    from docling.backend.pypdfium2_backend import PyPdfiumDocumentBackend
    from docling.datamodel import layout_model_specs as specs
    from docling.datamodel.accelerator_options import AcceleratorDevice, AcceleratorOptions
    from docling.datamodel.base_models import InputFormat
    from docling.document_converter import DocumentConverter, PdfFormatOption
    from app.converters.docling_options import pdf_pipeline_options
    opts = pdf_pipeline_options(do_ocr=False, do_table_structure=False)
    opts.accelerator_options = AcceleratorOptions(num_threads=1, device=AcceleratorDevice.CPU)
    if layout != "default":
        from docling.datamodel.pipeline_options import LayoutOptions
        opts.layout_options = LayoutOptions(model_spec=getattr(specs, layout))
    be = {"parse_v4": DoclingParseV4DocumentBackend, "pypdfium2": PyPdfiumDocumentBackend}[backend]
    return DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts, backend=be)})


def main() -> None:
    items = {k: v for k, v in json.loads((OUT / "corpus.json").read_text()).items() if v["kind"] in KINDS}
    settings = [tuple(a.split(":")) for a in sys.argv[1:]] or [
        ("parse_v4", "default"), ("pypdfium2", "default"), ("parse_v4", "DOCLING_LAYOUT_EGRET_MEDIUM"),
        ("parse_v4", "DOCLING_LAYOUT_V2"), ("pypdfium2", "DOCLING_LAYOUT_EGRET_MEDIUM")]
    rows = []
    for backend, layout in settings:
        try:
            conv = build(backend, layout)
            conv.convert(next(iter(items.values()))["pdf"])  # load models before timing
        except Exception as exc:
            print(f"{backend} {layout}: cannot build: {exc}")
            continue
        tot, secs, tables = Counter(), 0.0, 0
        for item in items.values():
            t = time.time()
            doc = conv.convert(item["pdf"]).document
            secs += time.time() - t
            tables += len(doc.tables)
            tot.update(score(doc.export_to_markdown(), item))
        pages = sum(i["pages"] for i in items.values())
        row = {"backend": backend, "layout": layout, "pages": pages, "s_per_page": secs / pages, "tables": tables,
               "word_precision": tot["words_hit"] / max(1, tot["words_out"]),
               "word_recall": tot["words_hit"] / max(1, tot["words_gold"]),
               "order": tot["pairs_hit"] / max(1, tot["pairs_out"]),
               "invented": tot["num_invented"]}
        rows.append(row)
        print(json.dumps(row), flush=True)
    with open(OUT / "docling_speed.jsonl", "a") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)


if __name__ == "__main__":
    main()
