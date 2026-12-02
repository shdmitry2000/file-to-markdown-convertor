"""Hebrew PDF -> markdown lanes under evaluation (bench only, not in the service yet).

    vlm_plain       page image (scale 4) + short Hebrew prompt; no text layer, no schema
    page_verified   page image + text layer, structured PageExtraction, verify_page,
                    one retry on the pro model, then a VERIFICATION_WARNING comment
    page_glyph      page_verified, but numbers grounded on glyph-rebuilt page numbers
                    (the text layer stores Hebrew-page digit groups right-to-left)
    table_crop      docling layout for prose; each detected table cropped at high DPI
                    and transcribed alone; glyph number check + one pro retry
    chunk_json      300 DPI, 1-3 pages per request, structured output, table math check,
                    one pro retry per chunk

Every model call goes through the factory (vlm_lane.client). NOTE: the structured lanes
(page_verified, page_glyph, chunk_json) passed a JSON schema through vision_sync's
`response_schema`, which was dropped from the factory when the bench ended (2026-12-01):
re-add it to run them again. Results: ~/.claude/plans/hebrew-converter-lanes-bench.md. Pages are rendered on the
calling thread (pdfium is not thread-safe); only the network calls run in parallel.
"""
from __future__ import annotations

import base64
import io
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import pypdfium2 as pdfium
from pydantic import ValidationError

from app.converters import vlm_lane
from .models import ChunkExtraction, PageExtraction
from .verifier import grounding_errors, groups, verify_page  # noqa: F401

logger = logging.getLogger(__name__)
# pdfium and MuPDF are not thread-safe: every render / text read takes this lock, so
# several documents can convert at once while only the model calls overlap.
_PDF_LOCK = threading.Lock()

HEBREW_FINANCE_PROMPT = (
    "חלץ את תוכן העמוד בדיוק מירבי ל-Markdown. "
    "כלל קריטי: אל תעגל, אל תנחש ואל תשנה אף ספרה. "
    "שמור על עמודות טבלה מימין לשמאל (RTL), על סימני מינוס וסוגריים (1,234), "
    "ועל נוסחאות מדעיות בפורמט LaTeX ($...$ / $$...$$). "
    "החזר Markdown בלבד, ללא הקדמה."
)

PAGE_PROMPT = """You transcribe one page of a Hebrew document (financial report, legal text or technical manual) into markdown.
אתה מתמלל עמוד ממסמך בעברית (דוח כספי, מסמך משפטי או מדריך טכני) ל-Markdown.

Rules / כללים:
1. Keep the exact right-to-left logical reading order of Hebrew prose, legal clauses and their numbering, and mixed Hebrew/English terms. שמור על סדר הקריאה הלוגי מימין לשמאל.
2. Financial tables: keep the columns in the page's right-to-left order, the year headers, the units (אלפי ש"ח / מיליוני ש"ח) and accounting parentheses for negatives, e.g. (1,234).
3. Formulas in technical text: LaTeX, $...$ inline, $$...$$ display.
4. CRITICAL: copy every digit verbatim from the page image / text layer. Never round, guess or change a number. כלל קריטי: אל תעגל, אל תנחש ואל תשנה אף ספרה.
5. Transcribe only what is on the page: no summaries, no added words, no descriptions of logos.

Fill the JSON fields:
- markdown_content: the whole page as markdown, tables as markdown tables.
- tables: every numeric table, structured (rows in order, values parsed: (1,234) -> -1234; is_total for total / subtotal rows).
- extracted_numbers: every number written in markdown_content, exactly as written."""

TABLE_PROMPT = """This image is one table cropped from a Hebrew financial document page.
Transcribe it as one markdown table: keep the columns in the page's right-to-left order, the headers (years, units such as אלפי ש"ח) and accounting parentheses for negatives, e.g. (1,234).
CRITICAL: copy every digit verbatim. Never round, guess or change a number. אל תעגל, אל תנחש ואל תשנה אף ספרה.
Output the markdown table only."""

CHUNK_PROMPT = PAGE_PROMPT + """

This request has {n} page images, in order. Return one entry in `pages` per image, page_number 1..{n}."""


@dataclass
class LaneResult:
    markdown: str
    calls: int = 0
    escalations: int = 0
    warnings: int = 0
    audit: list[dict] = field(default_factory=list)


def _b64(bitmap) -> str:
    buf = io.BytesIO()
    bitmap.to_pil().save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


def _pages(pdf_path: Path, scale: float) -> list[tuple[str, str]]:
    """(PNG base64, text layer) per page."""
    with _PDF_LOCK:
        pdf = pdfium.PdfDocument(str(pdf_path))
        try:
            return [(_b64(pdf[i].render(scale=scale)), pdf[i].get_textpage().get_text_bounded())
                    for i in range(len(pdf))]
        finally:
            pdf.close()


def _glyph_references(pdf_path: Path) -> list[set[str]]:
    """Each page's numbers rebuilt from glyph boxes (digits read left to right)."""
    import pymupdf
    from app.converters.number_check import numeric_runs
    with _PDF_LOCK, pymupdf.open(str(pdf_path)) as doc:
        return [{d for text, _x, _y in numeric_runs(page) for d in groups(text)} for page in doc]


def _join(pages: list[str]) -> str:
    return "\n\n---\n\n".join(f"<!-- page {i} -->\n\n{md.strip()}" for i, md in enumerate(pages, 1))


def _map(fn, items, concurrency: int):
    with ThreadPoolExecutor(concurrency) as pool:
        return list(pool.map(fn, items))


def _structured(model: str, prompt: str, images: list[str], schema_cls, detail: str = "high"):
    """One structured call; (parsed or None, error text)."""
    raw = vlm_lane.client(model).vision_sync(prompt, images, temperature=0.0, detail=detail,
                                             response_schema=schema_cls.model_json_schema())
    try:
        return schema_cls.model_validate_json(raw), ""
    except (ValidationError, ValueError) as exc:
        return None, f"invalid JSON: {str(exc).splitlines()[0][:120]}"


# ----------------------------------------------------------------- lanes

def vlm_plain(pdf_path: Path, model: str, concurrency: int = 15, **_) -> LaneResult:
    pages = _pages(pdf_path, scale=4.0)
    out = _map(lambda p: vlm_lane.client(model).vision_sync(HEBREW_FINANCE_PROMPT, [p[0]], temperature=0.0,
                                                             detail="high"), pages, concurrency)
    return LaneResult(_join(out), calls=len(pages))


def page_verified(pdf_path: Path, model: str, pro_model: str, concurrency: int = 15,
                  glyph: bool = False, **_) -> LaneResult:
    pages = _pages(pdf_path, scale=4.0)
    refs = _glyph_references(pdf_path) if glyph else [None] * len(pages)
    result = LaneResult("")

    def one(i: int):
        img, raw = pages[i]
        prompt = PAGE_PROMPT + (f"\n\nThe page's embedded text layer (reading order may be wrong; "
                                f"use it to check spelling and digits):\n<<<\n{raw}\n>>>" if raw.strip() else "")
        ref = refs[i] if refs[i] else None
        tried, best = [], None
        for m in (model, pro_model):
            page, err = _structured(m, prompt, [img], PageExtraction)
            errors = [err] if page is None else verify_page(page, raw, ref)
            tried.append({"model": m, "errors": errors})
            best = page or best
            if page is not None and not errors:
                return page.markdown_content, tried
        md = best.markdown_content if best else ""
        return md + f"\n\n<!-- VERIFICATION_WARNING: {'; '.join(errors)[:500]} -->", tried

    out = _map(one, range(len(pages)), concurrency)
    for i, (_md, tried) in enumerate(out, 1):
        result.calls += len(tried)
        result.escalations += len(tried) > 1
        if tried[-1]["errors"]:
            result.warnings += 1
        result.audit.append({"page": i, "attempts": tried})
    result.markdown = _join([md for md, _ in out])
    return result


def page_glyph(pdf_path: Path, model: str, pro_model: str, concurrency: int = 15, **_) -> LaneResult:
    return page_verified(pdf_path, model, pro_model, concurrency, glyph=True)


_DOCLING = None


def _docling():
    global _DOCLING
    if _DOCLING is None:
        from docling.datamodel.base_models import InputFormat
        from docling.document_converter import DocumentConverter, PdfFormatOption
        from app.converters.docling_options import pdf_pipeline_options
        _DOCLING = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(
            pipeline_options=pdf_pipeline_options(do_ocr=False, do_table_structure=False))})
    return _DOCLING


def table_crop(pdf_path: Path, model: str, pro_model: str, concurrency: int = 15, scale: float = 5.0,
               **_) -> LaneResult:
    from docling_core.types.doc import ListItem, SectionHeaderItem, TableItem, TextItem, TitleItem
    doc = _docling().convert(str(pdf_path)).document
    refs = _glyph_references(pdf_path)
    pdf = pdfium.PdfDocument(str(pdf_path))
    blocks: dict[int, list] = {}
    crops = []
    tables = [(t.prov[0].page_no, t.prov[0].bbox) for t in doc.tables if t.prov]

    def in_table(prov) -> bool:  # docling also emits the text inside a table region
        return any(p == prov.page_no and prov.bbox.intersection_over_self(b) > 0.5 for p, b in tables)

    for item, _level in doc.iterate_items():
        if not item.prov:
            continue
        prov = item.prov[0]
        page_no = prov.page_no
        if not isinstance(item, TableItem) and in_table(prov):
            continue
        if isinstance(item, TableItem):
            page = pdf[page_no - 1]
            w, h = page.get_size()
            b = prov.bbox.to_top_left_origin(page_height=h)
            pad = 6
            crop = (max(0, b.l - pad), max(0, h - b.b - pad), max(0, w - b.r - pad), max(0, b.t - pad))
            crops.append((page_no, len(blocks.setdefault(page_no, [])), _b64(page.render(scale=scale, crop=crop))))
            blocks[page_no].append(None)  # filled by the table call
        elif isinstance(item, (TitleItem, SectionHeaderItem)):
            blocks.setdefault(page_no, []).append(f"## {item.text}")
        elif isinstance(item, ListItem):
            blocks.setdefault(page_no, []).append(f"- {item.text}")
        elif isinstance(item, TextItem):
            blocks.setdefault(page_no, []).append(item.text)
    n_pages = len(pdf)
    pdf.close()
    result = LaneResult("")

    def one(c):
        page_no, slot, img = c
        tried = []
        for m in (model, pro_model):
            md = vlm_lane.client(m).vision_sync(TABLE_PROMPT, [img], temperature=0.0, detail="high").strip()
            errors = grounding_errors([md], refs[page_no - 1]) if refs[page_no - 1] else []
            tried.append({"model": m, "errors": errors})
            if not errors:
                break
        if errors:
            md += f"\n\n<!-- VERIFICATION_WARNING: {'; '.join(errors)[:500]} -->"
        return page_no, slot, md, tried

    for page_no, slot, md, tried in _map(one, crops, concurrency):
        blocks[page_no][slot] = md
        result.calls += len(tried)
        result.escalations += len(tried) > 1
        result.warnings += bool(tried[-1]["errors"])
        result.audit.append({"page": page_no, "table": slot, "attempts": tried})
    result.markdown = _join(["\n\n".join(blocks.get(p, [])) for p in range(1, n_pages + 1)])
    return result


def chunk_json(pdf_path: Path, model: str, pro_model: str, concurrency: int = 15, chunk: int = 3,
               **_) -> LaneResult:
    pages = _pages(pdf_path, scale=300 / 72)
    chunks = [list(range(s, min(s + chunk, len(pages)))) for s in range(0, len(pages), chunk)]
    result = LaneResult("")

    def one(idx: list[int]):
        tried, best = [], None
        for m in (model, pro_model):
            got, err = _structured(m, CHUNK_PROMPT.format(n=len(idx)), [pages[i][0] for i in idx], ChunkExtraction)
            errors = [err] if got is None else (
                [f"{len(got.pages)} pages returned for {len(idx)}"] if len(got.pages) != len(idx) else
                [e for p in got.pages for e in verify_page(p, "", None)])  # table math only
            tried.append({"model": m, "errors": errors})
            best = got or best
            if got is not None and not errors:
                break
        mds = [p.markdown_content for p in sorted(best.pages, key=lambda p: p.page_number)] if best else []
        mds = (mds + [""] * len(idx))[: len(idx)]
        if errors:
            mds[-1] += f"\n\n<!-- VERIFICATION_WARNING: {'; '.join(errors)[:500]} -->"
        return mds, tried

    out = _map(one, chunks, concurrency)
    flat = []
    for c, (mds, tried) in zip(chunks, out):
        flat += mds
        result.calls += len(tried)
        result.escalations += len(tried) > 1
        result.warnings += bool(tried[-1]["errors"])
        result.audit.append({"pages": [i + 1 for i in c], "attempts": tried})
    result.markdown = _join(flat)
    return result


LANES = {"vlm_plain": vlm_plain, "page_verified": page_verified, "page_glyph": page_glyph,
         "table_crop": table_crop, "chunk_json": chunk_json}


def convert(lane: str, pdf_path: Path, model: str, pro_model: str = "gemini-3.1-pro-preview",
            concurrency: int = 15) -> LaneResult:
    return LANES[lane](Path(pdf_path), model=model, pro_model=pro_model, concurrency=concurrency)


def audit_json(result: LaneResult) -> str:
    return json.dumps(result.audit, ensure_ascii=False, indent=2)
