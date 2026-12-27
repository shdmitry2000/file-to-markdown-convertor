"""
Dbank path — the validated pipeline for Hebrew banking-regulation PDFs.

Encodes, per page, the routing we benchmarked on 368_8.pdf and validated on the
critical 224-page Bank Hapoalim report (duah_hapoalim.pdf):

1. EVERY PAGE WITH TEXT IS KEPT, whatever its language. Only pages with an empty
   text layer and (almost) no ink are skipped (logged); a page with no text layer
   but drawn content (a cover whose title is vector shapes) goes to the VLM. A page
   whose text layer is unreadable (broken font encoding: mostly control characters)
   goes to the VLM.
   There used to be a Hebrew-ratio prefilter here; it emptied English PDFs and
   dropped Hebrew pages heavy with English terms (46-48% Hebrew).
2. TABLE DETECTION via docling's layout model. A single cheap docling pass
   (``do_table_structure=False``, ~0.7s/page on 1-CPU) already reports table
   regions in ``document.tables`` — TableFormer (2–4s/page) is NOT needed just
   to detect. This retires the unreliable fitz ``find_tables`` (found 2/217 on
   the finance doc) and the crude digit-ratio heuristic.
3. TABLE / IMAGE / SCANNED pages -> VLM. docling reverses Hebrew word order
   inside table cells and can't read figures, so these go to the VLM, which
   keeps correct RTL structure. VLM calls are network-bound, so they are run
   CONCURRENTLY (LLM_MAX_CONCURRENCY at once) — the difference between ~16 min
   serial and ~2 min on this doc.
4. PROSE pages -> docling (complete + correct Hebrew reading order), with a
   COMPLETENESS GUARD: if docling captured < ``completeness_min`` of the page's
   text-layer Hebrew words, fall back to the VLM. This is the check that caught
   kreuzberg silently dropping ~60% of text on most pages.
   A PRECISION GUARD covers the opposite failure: on pages mixing Hebrew and
   Latin script docling can scramble words (reversed Latin words such as
   "edocinU", Hebrew split apart at its vowel marks). If fewer than
   ``precision_min`` of docling's words, per script, exist on the page's text
   layer, the page goes to the VLM.
5. NUMBER CHECK on VLM pages that have a text layer: every number >= 1000 the
   VLM writes must be on the page (see number_check.py). A page that fails is
   transcribed once more by the same model (a stronger escalation model was removed in
   1.4.8.5); if the better attempt has one misread number whose cell is certain, the
   page's own number is put there (table_check.corrected); otherwise it is kept, logged,
   and tagged with an HTML comment listing the numbers, so the flag travels with
   the page into chunks. The same pass runs the TABLE CHECK (table_check.py):
   each number in a markdown table must sit in its row and column on the page,
   which catches a right number in the wrong cell — invisible to the number check.
   Numbers of the page missing from the answer (a table column left out) are looked
   for too: such a page is asked up to twice more, then tagged the same way.
   A page with a large picture gets the number check only, outside the VLM's
   description of the figure, and only when a number of the page is missing from
   the answer: a chart's or letterhead's numbers are often not in the text layer.
6. EMPTY VLM ANSWER: Vertex can block a harmless page outright (finish reason
   content_filter, promptFeedback SAFETY, not switchable via safety_settings).
   The page is asked once more; if it is still empty, a page docling already
   converted keeps docling's text rather than vanishing.

The docling converter and one VLM client are built once per conversion and
reused across pages.
"""
from __future__ import annotations

import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Optional

# pymupdf is imported where a PDF is opened, not here: the import takes ~100 MB, and
# the API process loads this module only to list the converters.

from app.registry import register_converter
from .base import PDFConverter
from .image_ids import IMAGE_TAG
from .number_check import lost_digit, lost_numbers, not_on_page, not_verbatim, numbers, numeric_runs
from .table_check import corrected, misplaced

logger = logging.getLogger(__name__)

_HEB = re.compile(r"[֐-׿]+")
_COMPLETENESS_MIN = 0.85  # docling must capture >= this fraction of text-layer words
# Of docling's words (per script), at least this fraction must exist on the text layer.
# Measured on 73 sample pages: scrambled pages 0.00 and 0.77, every clean page >= 0.94.
_PRECISION_MIN = 0.85
_PRECISION_MIN_WORDS = 10  # a script with fewer words in docling's output is not judged
_LAT_WORD = re.compile(r"[A-Za-z]{3,}")
_DOCLING_PLACEHOLDER = re.compile(r"<!--.*?-->", re.S)  # e.g. <!-- formula-not-decoded -->
_VISUAL = re.compile(r"!\[.*?\]\([^)]*\)", re.S)  # the VLM's description of a figure
_SCANNED_MAX_CHARS = 50   # avg text-layer chars/page below this => treat doc as scanned
_IMAGE_MIN_AREA_FRAC = 0.10  # a page image covering >= this fraction routes to VLM
# Text layers from a broken font encoding are mostly C0 control characters (measured
# 0.82-0.95 on such pages, <= 0.04 on every readable page of the sample set).
_UNREADABLE_CTRL_RATIO = 0.20
# docling-parse 7.25+ (docling 2.154) turns digits and punctuation of some Hebrew fonts
# into U+FFFD while the text layer has them (nabats 360: "10" -> "1\ufffd", "6" ->
# "\ufffd", and the answer said 5 days). More than this many extra on a page -> VLM.
_LOST_CHARS_MAX = 2

# A page without a text layer is blank (skipped) below this share of non-white pixels
# at 24 dpi; above it the VLM reads it. Measured: empty pages 0.0, a cover drawn as
# vector shapes 0.039.
_BLANK_INK_MAX = 0.005


def _ink(page) -> float:
    """Share of non-white pixels on the page, from a tiny grayscale render."""
    import pymupdf as fitz
    pix = page.get_pixmap(dpi=24, colorspace=fitz.csGRAY)
    samples = pix.samples
    return sum(1 for v in samples if v < 230) / len(samples) if len(samples) else 0.0

_PAGE_SEP = "\n\n---\n\n"
# Each kept page starts with its ORIGINAL 1-based page number. Skipped (blank)
# pages leave gaps, so counting separators cannot recover page numbers; templates use
# the marker for citations and to align the text with an outline built from the PDF.
_PAGE_MARK = "<!-- page {} -->"


def _env_on(name: str) -> bool:
    """An on-by-default switch: only "0" / "false" / "off" turn it off."""
    return os.getenv(name, "").strip().lower() not in ("0", "false", "off")


def _env_opt_in(name: str) -> bool:
    """An off-by-default switch: only "1" / "true" / "on" turn it on."""
    return os.getenv(name, "").strip().lower() in ("1", "true", "on")


def _heb_word_count(text: str) -> int:
    return sum(1 for t in _HEB.findall(text) if len(t) >= 2)


def _word_precision(md: str, text: str) -> float:
    """Lowest share, over Hebrew and Latin, of docling's words found on the text layer.

    Scrambled output (reversed or split words) is made of words the page does not
    contain. Docling's own placeholder comments are not page words, so they are
    removed first.
    """
    md = _DOCLING_PLACEHOLDER.sub(" ", md)
    worst = 1.0
    for words in (
        lambda t: [w for w in _HEB.findall(t) if len(w) >= 2],
        _LAT_WORD.findall,
    ):
        out = words(md)
        if len(out) >= _PRECISION_MIN_WORDS:
            ref = set(words(text))
            worst = min(worst, sum(w in ref for w in out) / len(out))
    return worst


def _control_ratio(text: str) -> float:
    chars = [c for c in text if not c.isspace()]
    if not chars:
        return 0.0
    return sum(ord(c) < 32 for c in chars) / len(chars)


def _heb_ratio(text: str) -> float:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return 0.0
    return sum(0x590 <= ord(c) <= 0x5FF for c in letters) / len(letters)


@register_converter(
    name="dbank",
    label="Dbank (Hebrew pipeline)",
    description=(
        "Hebrew banking-doc pipeline: "
        "docling for prose + docling-detected table/image pages to a parallel VLM "
        "(gemini), with a per-page completeness guard that falls back to the VLM "
        "when docling drops text."
    ),
)
class DbankConverter(PDFConverter):
    def __init__(
        self,
        completeness_min: float = _COMPLETENESS_MIN,
        precision_min: float = _PRECISION_MIN,
        scanned_max_chars: int = _SCANNED_MAX_CHARS,
        vlm_concurrency: Optional[int] = None,
        tables_first: Optional[bool] = None,
        prose_number_check: Optional[bool] = None,
        vlm_only: bool = False,
        vlm=None,
        on_progress=None,
        table_structure: Optional[bool] = None,
        docling=None,
    ) -> None:
        # tables_first: a page with a table is first tried WITHOUT the VLM — TableFormer's
        # structure, each cell re-read from the PDF (table_rebuild.py) — and kept only if
        # every number is the page's own, digit for digit, and in its own row/column;
        # otherwise the VLM transcribes it. Hebrew bench: 0 wrong numbers, ~65% of table
        # pages without a model call. OFF by default, DBANK_TABLES_FIRST=1 turns it on: sized
        # like the pod (3.6 GB, 1.4 CPU) TableFormer on the CPU cost more than the saved VLM
        # calls (Tempo annual 1062 s vs 477 s) and the 224-page bank report hit the memory
        # guard over 40-page batches (2026-12-03).
        self._tables_first = _env_opt_in("DBANK_TABLES_FIRST") if tables_first is None else tables_first
        # table_structure: run TableFormer (cell boxes) without changing the routing — the
        # Inspect layout overlay needs table cells whatever tables_first says. Table
        # DETECTION is the same with it on or off. Default: what tables_first needs.
        self._table_structure = self._tables_first if table_structure is None else table_structure
        # prose_number_check: a docling prose page whose numbers are not the page's own
        # (the text layer stores Hebrew-page digit groups reversed: '4 201' for 2014) goes
        # to the VLM. ON by default (=0 turns it off): measured alone, pod-sized, it costs
        # nothing (bank 224 pp 613 s vs 709 s, Tempo annual 437 s vs 477 s, 2026-12-03).
        self._prose_number_check = (_env_on("DBANK_PROSE_NUMBER_CHECK")
                                    if prose_number_check is None else prose_number_check)
        # vlm_only: every page to the VLM (the `vlm` converter, docling's unreadable-PDF
        # fallback), with the same parallel calls and number / table checks.
        self._vlm_only = vlm_only
        # on_progress(done, total) after each VLM page: a heartbeat for the stall watch,
        # and how a cancellation arrives (it raises InterruptedError).
        self._on_progress = on_progress
        self._completeness_min = completeness_min
        self._precision_min = precision_min
        self._scanned_max_chars = scanned_max_chars
        # None = LLM_MAX_CONCURRENCY: every page call takes one of its slots anyway.
        self._vlm_concurrency = vlm_concurrency
        self._docling = docling  # a loaded docling converter to reuse; None: built on first use
        # docling converts DOCLING_BATCH_PAGES pages per call (page_range) and the
        # pages are served from that batch: per-call setup was ~0.2-0.3 s per page on one
        # CPU (60 pages: 57 s one by one, 47 s in 20s, 40 s at once), while a batch keeps
        # memory bounded where a whole 224-page document would not.
        from .docling_run import batch_pages
        self._batch_pages = batch_pages()
        self._batch = None     # (pdf path, first page, last page) of _last_doc
        self._last_doc = None  # the DoclingDocument of the current batch
        self._vlm = vlm  # a VLMConverter (its prompt); None: built on first use

    # -- lazily-built, reused engines --------------------------------------

    def _docling_convert(self, pdf_path: str, page: int | None = None) -> tuple[str, int]:
        """One page of ``pdf_path`` (1-based; None = 1) through docling, and how many
        table regions docling found on it: ``(markdown, n_tables)``.

        docling converts the batch of pages around it once (page_range) and later pages
        come from that batch. With tables_first, TableFormer (FAST) structures the batch's
        tables and every cell is re-read from the PDF as the batch loads; without it the
        layout model still detects tables and those pages go to the VLM.
        """
        import pymupdf as fitz
        page = page or 1
        # The file's size and mtime with its path: on the pvc backend a re-upload under
        # the same name keeps the path, and its old batch must not answer for it.
        st = os.stat(pdf_path)
        source = (pdf_path, st.st_mtime_ns, st.st_size)
        if self._batch is None or self._batch[0] != source or not self._batch[1] <= page <= self._batch[2]:
            if self._docling is None:
                from .docling_options import pdf_converter
                # Threads follow the container's CPU limit (DOCLING_CPU_THREADS overrides).
                self._docling = pdf_converter(do_ocr=False, do_table_structure=self._table_structure)
            with fitz.open(pdf_path) as pdf:
                last = min(page + self._batch_pages - 1, pdf.page_count)
                self._last_doc = None  # the previous batch goes before the next one loads
                doc = self._docling.convert(pdf_path, page_range=(page, last)).document
                from .layout_repair import repair
                repair(doc, pdf)
                if self._tables_first and doc.tables:
                    from .table_rebuild import rebuild
                    rebuild(doc, pdf)
            self._batch, self._last_doc = (source, page, last), doc
        doc = self._last_doc
        from .image_ids import annotate_images
        md = annotate_images(doc.export_to_markdown(page_no=page), doc, page=page)
        return md, sum(1 for t in getattr(doc, "tables", []) or [] if t.prov and t.prov[0].page_no == page)

    def _ensure_vlm(self) -> None:
        if self._vlm is None:
            from .vlm import VLMConverter
            # Generation settings are the shared layer's (LLM_TEMPERATURE 1.0): an A/B
            # on Hebrew bank-report table pages found Gemini 3's default as exact on
            # digits as 0.0 (recall 0.998-1.0, no invented numbers) and faster.
            self._vlm = VLMConverter()  # the job's lane (vlm_lane)

    @staticmethod
    def _render(page) -> str:
        from .vlm import VLMConverter
        return VLMConverter._render_page_as_b64(page)

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def _has_significant_image(page) -> bool:
        """True if the page carries a real figure/diagram (docling won't read it,
        the VLM can). Ignores tiny header/footer logos via an area threshold."""
        try:
            page_area = abs(page.rect.width * page.rect.height)
            if page_area <= 0:
                return False
            for info in page.get_image_info():
                bbox = info.get("bbox")
                if not bbox:
                    continue
                x0, y0, x1, y1 = bbox
                if abs((x1 - x0) * (y1 - y0)) / page_area >= _IMAGE_MIN_AREA_FRAC:
                    return True
        except Exception:
            return False
        return False

    def _transcribe_checked(self, img_b64: str, runs, page_index: int, picture: bool = False) -> str:
        """Transcribe a page; if it has numbers the page does not, numbers that lost a
        digit, or numbers in the wrong table cell, try once more; if it lacks numbers of
        the page (a lost table column), up to twice. ``runs``: the page's numeric_runs;
        ``picture``: the page has a large picture, which may hold numbers the text layer
        does not."""
        md = self._vlm.transcribe_page(img_b64)
        if not md.strip():
            md = self._vlm.transcribe_page(img_b64)  # a provider block is intermittent
        if runs is None:
            return md
        ref = numbers("\n".join(text for text, _x, _y in runs))

        def check(text):
            if picture:
                # A letterhead image has numbers of its own (an auditor's phone list), so
                # an extra number counts only when one of the page's numbers is missing.
                own = _VISUAL.sub("", text)
                bad, short, cells = not_on_page(own, ref) if ref - numbers(text) else [], lost_digit(own, runs), []
            else:
                bad, short, cells = not_on_page(text, ref), lost_digit(text, runs), misplaced(text, runs)[1]
            # Each misread number is also one the text lacks: only more than those are lost.
            lost = lost_numbers(text, runs)
            return bad, short, cells, lost if len(lost) > len(bad) + len(short) else []

        found = check(md)
        if not any(found):
            return md
        for _ in range(2):
            retry = self._vlm.transcribe_page(img_b64)
            retry_found = check(retry)
            if sum(map(len, retry_found)) < sum(map(len, found)):
                md, found = retry, retry_found
            bad, short, cells, lost = found
            if not any(found):
                logger.info("dbank: page %d number/table check passed on retry", page_index)
                return md
            if not lost:  # a second retry is only for a column or line left out
                break
        if not picture and not lost and (fixed := corrected(md, runs)):
            logger.warning("dbank: page %d number %s misread twice, taken from the page", page_index,
                           ", ".join(f"{v:,}" for v in bad))
            return fixed
        notes = []
        if bad:
            shown = ", ".join(f"{v:,}" for v in bad[:20])
            logger.warning("dbank: page %d has numbers not on the page after retry: %s",
                           page_index, shown)
            notes.append(f"<!-- dbank: numbers not on the page: {shown} -->")
        if short:
            shown = "; ".join(short[:20])
            logger.warning("dbank: page %d has numbers with a digit lost after retry: %s",
                           page_index, shown)
            notes.append(f"<!-- dbank: numbers with a digit lost: {shown} -->")
        if cells:
            shown = "; ".join(cells[:20])
            logger.warning("dbank: page %d has table cells off their place after retry: %s",
                           page_index, shown)
            notes.append(f"<!-- dbank: table cells not where the page has them: {shown} -->")
        if lost:
            shown = "; ".join(lost[:20])
            logger.warning("dbank: page %d lacks %d numbers of the page after retry: %s",
                           page_index, len(lost), shown)
            notes.append(f"<!-- dbank: numbers of the page missing here: {shown} -->")
        return md + "\n\n" + "\n".join(notes)

    def _tables_checked(self, page, page_index: int, text: str) -> Optional[str]:
        """The page from TableFormer with every cell re-read from the PDF, or None when
        any check fails (the caller then sends the page to the VLM): a number not on the
        page, a number off its row/column, no number anchored at all, or text dropped /
        scrambled as for a prose page."""
        from .image_ids import annotate_images
        doc = self._last_doc
        if doc is None:  # nothing structured to rebuild: the VLM transcribes the page
            return None
        # the batch's cells were re-read from the PDF as it loaded (_docling_convert)
        md = annotate_images(doc.export_to_markdown(page_no=page_index + 1), doc, page=page_index + 1)
        runs = numeric_runs(page)
        bad = not_on_page(md, numbers("\n".join(t for t, _x, _y in runs)))
        checked, cells = misplaced(md, runs)
        broken = not_verbatim(md, runs)
        ref_words = _heb_word_count(text)
        ok = (not bad and not cells and not broken and checked > 0
              and (not ref_words or _heb_word_count(md) >= self._completeness_min * ref_words)
              and _word_precision(md, text) >= self._precision_min)
        logger.info("dbank: page %d tables %s (numbers checked %d, not on page %d, off place %d, "
                    "not verbatim %d)", page_index, "kept without VLM" if ok else "-> VLM", checked,
                    len(bad), len(cells), len(broken))
        return md if ok else None

    # -- PDFConverter interface --------------------------------------------

    def convert(self, pdf_path: Path) -> str:
        import pymupdf as fitz
        self.validate_path(pdf_path)

        # Each kept page becomes ["md", text, page] (final) or
        # ["vlm", None, runs, page, docling_md] while its VLM call runs (runs: the page's
        # numbers to check the transcription against, None when there is nothing to
        # check; docling_md: kept if the VLM answers empty, None for pages docling never
        # saw). Order is preserved for the final join.
        slots: list[list] = []
        blank: list[int] = []
        counts = {"docling": 0, "tables": 0}
        # Pages that need the VLM are sent the moment the CPU pass decides so, and the pass
        # goes on (docling, TableFormer, rendering) while they are on the network: a
        # document takes max(CPU, network) instead of their sum. fitz and docling stay on
        # this thread; the pool threads only make the calls. A slot holds no image: the
        # image lives as long as its call.
        pool: dict = {"ex": None, "workers": 0}
        futs: dict = {}

        def add_vlm(img_b64, runs, page_i, docling_md, page=None, why=""):
            # The page's pictures, named from the PDF's own images (the VLM answers
            # text only). Read here, on this thread: fitz is not thread-safe.
            from .image_ids import page_image_tags
            tags = page_image_tags(page, page_i + 1) if page is not None else []
            if pool["ex"] is None:
                self._ensure_vlm()
                from shared.llm_factory.core.resilience import max_concurrency
                pool["workers"] = self._vlm_concurrency or max_concurrency()
                pool["ex"] = ThreadPoolExecutor(max_workers=pool["workers"])
            slots.append(["vlm", None, runs, page_i, docling_md, tags])
            futs[pool["ex"].submit(self._transcribe_checked, img_b64, runs, page_i,
                                     why == "picture")] = len(slots) - 1

        with fitz.open(str(pdf_path)) as doc:
            total = doc.page_count
            try:
                self._route_pages(doc, pdf_path, slots, blank, counts, add_vlm, futs)
                self._collect(futs, slots)
            except BaseException:
                # A failed page, a cancel or a docling error fails the document: drop the
                # queued calls rather than let each wait out a busy model first.
                if pool["ex"] is not None:
                    pool["ex"].shutdown(wait=False, cancel_futures=True)
                raise
            if pool["ex"] is not None:
                pool["ex"].shutdown(wait=True)

        logger.info(
            "dbank %s: %d pages -> %d docling, %d tables without VLM, %d vlm (x%d), %d blank skipped%s",
            pdf_path.name, total, counts["docling"], counts["tables"], len(futs), pool["workers"],
            len(blank), f" {blank[:30]}" if blank else "",
        )
        return _PAGE_SEP.join(f"{_PAGE_MARK.format(s[2] + 1)}\n\n{s[1]}" for s in slots)

    def _route_pages(self, doc, pdf_path, slots, blank, counts, add_vlm, futs) -> None:
        """The CPU pass, page by page on this thread: docling prose, a checked table page,
        or the VLM (``add_vlm`` sends the call at once)."""
        total = doc.page_count
        # Scanned-doc guard: routing and the completeness guard both read the text layer,
        # so a scanned PDF (no text layer) would have every page skipped as blank. Detect
        # a near-empty text layer up-front and route every page to the VLM.
        avg_text = self._avg_text_chars(doc)
        scanned = avg_text < self._scanned_max_chars
        if scanned:
            logger.warning(
                "dbank %s: near-empty text layer (avg %.0f chars/page) — treating as "
                "scanned, routing all %d pages to VLM", pdf_path.name, avg_text, total,
            )

        for i in range(total):
            # A page call that already failed fails the document now, not after the pass.
            if (bad := next((f for f in futs if f.done() and not f.cancelled() and f.exception()), None)):
                bad.result()
            self._route_page(doc, pdf_path, i, scanned, slots, blank, counts, add_vlm)

    @staticmethod
    def _avg_text_chars(doc) -> float:
        total = doc.page_count
        return (sum(len(doc[i].get_text().strip()) for i in range(total)) / total) if total else 0.0

    def _route_page(self, doc, pdf_path, i, scanned, slots, blank, counts, add_vlm) -> None:
        """One page: docling prose, a checked table page, blank, or the VLM — ``add_vlm``
        is told ``why`` (the Inspect layout overlay shows it)."""
        page = doc[i]
        text = page.get_text()

        picture = not scanned and self._has_significant_image(page)
        unreadable = _control_ratio(text) >= _UNREADABLE_CTRL_RATIO
        if scanned or picture or unreadable:
            # No check on a scanned page (no text layer) or an unreadable text layer (no
            # trustworthy numbers). A picture page is checked outside its figures.
            why = "scanned" if scanned else "picture" if picture else "unreadable text layer"
            runs = numeric_runs(page) if picture and not unreadable else None
            add_vlm(self._render(page), runs, i, None, page, why=why)
            return

        if self._vlm_only:
            add_vlm(self._render(page), numeric_runs(page) if text.strip() else None, i, None, page,
                    why="vlm only")
            return

        if not text.strip():
            # No text layer is not an empty page: a cover whose title is drawn as vector
            # shapes has none (tempo Q1/Q2 page 1 — company name and report date were
            # dropped). Only a page with (almost) no ink is skipped.
            if _ink(page) < _BLANK_INK_MAX:
                blank.append(i)
            else:
                add_vlm(self._render(page), None, i, None, page, why="no text layer")
            return

        md, n_tables = self._docling_convert(str(pdf_path), page=i + 1)

        if n_tables > 0 and self._tables_first and (tf := self._tables_checked(page, i, text)):
            slots.append(["md", tf, i])
            counts["tables"] += 1
            return
        if n_tables > 0:
            add_vlm(self._render(page), numeric_runs(page), i, md, page, why="table")
            return

        ref_words = _heb_word_count(text)
        if ref_words and _heb_word_count(md) < self._completeness_min * ref_words:
            logger.warning(
                "dbank: docling dropped text on page %d (%d/%d Hebrew words) "
                "— VLM fallback", i, _heb_word_count(md), ref_words,
            )
            add_vlm(self._render(page), numeric_runs(page), i, md, page, why="docling dropped text")
        elif (lost := md.count("\ufffd") - text.count("\ufffd")) > _LOST_CHARS_MAX:
            logger.warning(
                "dbank: docling lost %d characters on page %d (U+FFFD where the "
                "text layer has them) — VLM fallback", lost, i,
            )
            add_vlm(self._render(page), numeric_runs(page), i, md, page, why="docling lost characters")
        elif self._prose_number_check and (broken := not_verbatim(md, numeric_runs(page))):
            logger.warning(
                "dbank: docling wrote numbers the page does not have on page %d (%s) "
                "— VLM fallback", i, ", ".join(broken[:10]),
            )
            add_vlm(self._render(page), numeric_runs(page), i, md, page, why="numbers not on the page")
        elif (precision := _word_precision(md, text)) < self._precision_min:
            logger.warning(
                "dbank: docling scrambled words on page %d (%.0f%% found on the "
                "page) — VLM fallback", i, precision * 100,
            )
            add_vlm(self._render(page), numeric_runs(page), i, md, page, why="docling scrambled words")
        else:
            slots.append(["md", md, i])
            counts["docling"] += 1

    def page_layout(self, pdf_path: Path, page_no: int) -> dict:
        """What dbank does with one page (1-based) and what docling sees on it, for the
        Inspect layout overlay. The route comes from the conversion's own decision code
        with the VLM left out (nothing is sent); the boxes are docling's layout."""
        import pymupdf as fitz
        from .layout import page_boxes

        # One page per docling call: the overlay asks for one page, and a 40-page
        # TableFormer batch per request held a worker ahead of every queued conversion.
        self._batch_pages = 1
        route: dict = {}

        def record(img_b64, runs, page_i, docling_md, page=None, why=""):
            route.update(lane="vlm", why=why)

        counts = {"docling": 0, "tables": 0}
        blank: list = []
        with fitz.open(str(pdf_path)) as doc:
            if not 1 <= page_no <= doc.page_count:
                raise ValueError(f"page {page_no} is not in this document ({doc.page_count} pages)")
            pages = doc.page_count
            self._route_page(doc, pdf_path, page_no - 1, self._avg_text_chars(doc) < self._scanned_max_chars, [], blank, counts, record)
        if blank:
            route.update(lane="blank", why="no text on the page")
        elif counts["tables"]:
            route.update(lane="tables", why="table kept without the VLM (numbers checked)")
        elif counts["docling"]:
            route.update(lane="docling", why="")
        # Pages routed before docling ran (scanned, picture, blank) still get its boxes.
        self._docling_convert(str(pdf_path), page=page_no)
        return {"page": page_no, "pages": pages, "route": route, **page_boxes(self._last_doc, page_no)}

    def _collect(self, futs, slots) -> None:
        """Wait for the page calls, in the order they finish, and fill their slots."""
        for done, fut in enumerate(as_completed(futs), 1):
            k = futs[fut]
            md = fut.result()
            if self._on_progress:
                self._on_progress(done, len(futs))
            runs, page_i, docling_md, tags = slots[k][2], slots[k][3], slots[k][4], slots[k][5]
            if not md.strip():
                logger.warning(
                    "dbank: VLM returned nothing for page %d — %s", page_i,
                    "keeping docling's text" if docling_md else "page left empty",
                )
                md = docling_md or ""
                if md and runs and (broken := not_verbatim(md, runs)):
                    # Kept (an empty page loses more), but marked and logged: these
                    # numbers are not the page's own.
                    shown = ", ".join(broken[:20])
                    logger.warning("dbank: page %d docling text has numbers not on the page: %s",
                                   page_i, shown)
                    md += f"\n\n<!-- dbank: numbers not verified against the page: {shown} -->"
            if tags and not IMAGE_TAG.search(md):
                md = (md.rstrip() + "\n\n" if md.strip() else "") + "\n".join(tags)
            slots[k] = ["md", md, page_i]
