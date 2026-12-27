"""One docling conversion, the way every docling path runs it (worker, warm worker,
DoclingConverter).

A PDF is converted DOCLING_BATCH_PAGES pages at a time (page_range): TableFormer over a
whole 224-page report peaked at 5.8 GB, above the 5.3 GB pod, while a batch is released
before the next one loads. Each batch's tables are re-read from the PDF (table_rebuild),
its pictures identified (image_ids), and every number docling wrote that the page does
not have, digit for digit, is listed in a comment, as are numbers it lost or put in the
wrong table cell — docling has no VLM to fall back on, so a number it cannot vouch for is
marked instead of passing as checked.

Other formats (Word, PowerPoint …) are converted whole. A Word file's page headers,
footers and notes follow its text, under their own heading.
"""
from __future__ import annotations

import os

import pymupdf
from docling_core.types.doc import ContentLayer

from .image_ids import PLACEHOLDER, annotate_images
from .layout_repair import repair
from .number_check import not_verbatim, numbers, numeric_runs
from .table_check import misplaced
from .table_compact import compact_tables
from .table_rebuild import docling_markdown
from .word_prepare import prepared


WORD_EXTRA_HEADING = "## Page headers, footers and notes"


def batch_pages() -> int:
    """Pages per docling call: DOCLING_BATCH_PAGES, default 40 (60 pages on one CPU: 57 s
    one by one, 47 s in 20s, 40 s at once; a batch keeps memory bounded)."""
    return max(1, int(os.getenv("DOCLING_BATCH_PAGES", "40") or 40))


def _unverified(doc, pdf) -> str:
    """Comments naming, per page, the numbers to check; "" when none. First the numbers the
    page does not have. Then the page's numbers the text lost, and table numbers in another
    row or column than on the page: a row boundary drawn in the wrong place does both, and
    leaves only real numbers behind."""
    found, tables = [], []
    for page_no in sorted(getattr(doc, "pages", {}) or {}):
        md, runs = doc.export_to_markdown(page_no=page_no), numeric_runs(pdf[page_no - 1])
        if broken := not_verbatim(md, runs):
            found.append(f"p{page_no}: {', '.join(broken[:10])}")
        lost = sorted((numbers("\n".join(r[0] for r in runs)) - numbers(md)).elements())
        wrong = [f"{n:,} missing" for n in lost[:10]] + misplaced(md, runs)[1][:10]
        if wrong:
            tables.append(f"p{page_no}: {', '.join(wrong)}")
    return "\n\n".join(f"<!-- docling: {what}: {'; '.join(pages)} -->" for what, pages in (
        ("numbers not verified against the page", found),
        ("numbers missing or in the wrong table cell", tables)) if pages)


def _word_extra(doc) -> str:
    """A Word file's page headers, footers and foot/endnotes, which docling reads into its
    furniture layer and leaves out of the export; "" when none. Once each: sections often
    repeat the same header. Their pictures (logos) are dropped."""
    text = doc.export_to_markdown(included_content_layers={ContentLayer.FURNITURE})
    blocks = text.replace(PLACEHOLDER, "").split("\n\n")
    kept = dict.fromkeys(b.strip() for b in blocks if b.strip())
    return "\n\n".join([WORD_EXTRA_HEADING, *kept]) if kept else ""


def convert(converter, source) -> tuple[str, int, str, str]:
    """``(markdown, pages, doc name, doc origin)`` for ``source``."""
    path = str(source)
    if not path.lower().endswith(".pdf"):
        if path.lower().endswith(".docx"):
            with prepared(path) as source:
                doc = converter.convert(source).document
        else:
            doc = converter.convert(path).document
        md = annotate_images(doc.export_to_markdown(), doc)
        # Not for an empty body: the worker fails such a file ("no text"), header or not.
        if md.strip() and path.lower().endswith(".docx"):
            md = "\n\n".join(p for p in (md, _word_extra(doc)) if p)
        return compact_tables(md), doc.num_pages(), repr(doc.name), repr(doc.origin)
    parts, ident = [], None
    with pymupdf.open(path) as pdf:
        total, size = pdf.page_count, batch_pages()
        for start in range(1, total + 1, size):
            doc = converter.convert(path, page_range=(start, min(start + size - 1, total))).document
            ident = ident or (repr(doc.name), repr(doc.origin))
            repair(doc, pdf)
            md = compact_tables(annotate_images(docling_markdown(doc, path), doc))
            parts.append("\n\n".join(p for p in (md, _unverified(doc, pdf)) if p))
            del doc  # the batch goes before the next one loads
    return "\n\n".join(p for p in parts if p), max(1, total), *(ident or ("''", "''"))
