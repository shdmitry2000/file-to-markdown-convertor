"""Routing tests for the dbank converter (engines mocked — no docling/VLM/IO)."""
from pathlib import Path
from unittest.mock import MagicMock, patch

import re

import pytest

from app.converters.dbank import (
    DbankConverter, _control_ratio, _heb_ratio, _heb_word_count, _word_precision,
)

HEB = "בנקאות פתוחה בישראל מאפשרת ללקוחות גישה למידע פיננסי"  # 8 Hebrew words
ENG = "Open banking in Israel grants third parties access to financial data"
# A text layer from a broken font encoding: glyph ids extracted as control characters.
# Long enough that a document of it plus one empty page stays above the scanned-doc
# threshold (avg 50 chars/page), so the empty page is judged on its own.
PROSE = " ".join([HEB] * 3)
GARBAGE = "\x01\x02\x03\x04\x05\x06\x07\x08 \x07 \x03 \x06 \x01\x02 $ \x01# \x02\x02\x02\x02"


def _page(text, image=False, rawdict=None):
    pg = MagicMock()
    # get_text() -> plain text; get_text("rawdict") -> glyph layout for the number check
    pg.get_text.side_effect = lambda *a, **k: (
        (rawdict or {"blocks": []}) if a and a[0] == "rawdict" else text)
    pg.rect.width = 595.0
    pg.rect.height = 842.0
    # big image (>10% of page) routes to VLM; empty list otherwise
    pg.get_image_info.return_value = [{"bbox": (0, 0, 500, 700)}] if image else []
    # rendered for the ink check of a page with no text: white, so an empty page is blank
    pg.get_pixmap.return_value.samples = bytes([255]) * 100
    return pg


def _fake_doc(pages):
    doc = MagicMock()
    doc.page_count = len(pages)
    doc.__getitem__.side_effect = lambda i: pages[i]
    doc.__enter__.return_value = doc
    doc.__exit__.return_value = False
    return doc


def _run(pages, docling_ret, vlm_outputs=None):
    """docling_ret is the (markdown, n_tables) tuple _docling_convert returns;
    vlm_outputs, when given, are the successive transcribe_page results."""
    conv = DbankConverter()
    vlm = MagicMock()
    vlm.transcribe_page.return_value = HEB
    if vlm_outputs:
        vlm.transcribe_page.side_effect = list(vlm_outputs)
    with patch("pymupdf.open", return_value=_fake_doc(pages)), \
         patch.object(DbankConverter, "validate_path", return_value=None), \
         patch.object(DbankConverter, "_render", return_value="IMG_B64"), \
         patch.object(conv, "_docling_convert", return_value=docling_ret) as dmock, \
         patch.object(conv, "_ensure_vlm", side_effect=lambda: setattr(conv, "_vlm", vlm)):
        out = conv.convert(Path("/tmp/whatever.pdf"))
    return out, dmock, vlm


def test_pure_helpers():
    assert _heb_word_count(HEB) == 8
    assert _heb_ratio(HEB) > 0.9
    assert _heb_ratio(ENG) == 0.0
    assert _control_ratio(HEB) == 0.0 and _control_ratio("") == 0.0
    assert _control_ratio(GARBAGE) > 0.8


def test_prose_page_uses_docling():
    # docling detects no table + captures the text -> docling output kept
    _, d, vlm = _run([_page(HEB)], (HEB, 0))
    assert d.called and not vlm.transcribe_page.called


def test_english_page_is_converted():
    # no language filter: an English page takes the docling route like any other
    out, d, vlm = _run([_page(ENG)], (ENG, 0))
    assert d.called and not vlm.transcribe_page.called
    assert ENG in out


def test_unreadable_text_layer_routes_to_vlm():
    # broken font encoding -> the text layer is garbage -> VLM reads the image instead
    out, d, vlm = _run([_page(PROSE), _page(GARBAGE)], (PROSE, 0))
    assert vlm.transcribe_page.call_count == 1
    assert "<!-- page 2 -->" in out


def test_blank_page_is_skipped():
    out, _, vlm = _run([_page(PROSE), _page("")], (PROSE, 0))
    assert not vlm.transcribe_page.called
    assert "<!-- page 1 -->" in out and "<!-- page 2 -->" not in out


def test_image_only_page_routes_to_vlm():
    # no text but a large figure, in a document that is not scanned
    out, _, vlm = _run([_page(PROSE), _page("", image=True)], (PROSE, 0))
    assert vlm.transcribe_page.call_count == 1
    assert "<!-- page 2 -->" in out


def test_table_page_routes_to_vlm():
    # docling's layout model reports a table region -> page goes to the VLM
    _, d, vlm = _run([_page(HEB)], (HEB, 1))
    assert d.called and vlm.transcribe_page.called


def test_completeness_guard_falls_back_to_vlm():
    # docling returns almost no Hebrew -> below 85% of the page's text-layer words
    _, d, vlm = _run([_page(HEB)], ("x", 0))
    assert d.called and vlm.transcribe_page.called


# A Hebrew page with English terms, and docling's rendering of it with the English
# words reversed (seen on E062_bidi_mixed_rtl_ltr.pdf: "Unicode" -> "edocinU").
MIXED = HEB + " the Unicode BiDi algorithm handles direction for mixed text in every paragraph"
MIXED_REVERSED = HEB + " eht edocinU iDiB mhtirogla seldnah noitcerid rof dexim txet yreve hpargarap"


def test_word_precision():
    assert _word_precision(MIXED, MIXED) == 1.0
    assert _word_precision(MIXED_REVERSED, MIXED) < 0.2
    # docling's placeholders are not page words
    assert _word_precision(MIXED + " <!-- formula-not-decoded -->" * 5, MIXED) == 1.0
    # too few words in a script to judge it
    assert _word_precision(HEB + " edocinU", HEB) == 1.0


def test_clean_mixed_page_stays_on_docling():
    _, d, vlm = _run([_page(MIXED)], (MIXED, 0))
    assert d.called and not vlm.transcribe_page.called


def test_scrambled_latin_routes_to_vlm():
    _, d, vlm = _run([_page(MIXED)], (MIXED_REVERSED, 0))
    assert d.called and vlm.transcribe_page.call_count == 1


def test_scrambled_hebrew_routes_to_vlm():
    # same Hebrew word count (completeness passes) but the words are not the page's
    scrambled = " ".join(w[::-1] for w in PROSE.split())
    _, d, vlm = _run([_page(PROSE)], (scrambled, 0))
    assert d.called and vlm.transcribe_page.call_count == 1


def test_lost_characters_route_to_vlm():
    # docling-parse 7.25+ (docling 2.154) turns digits and punctuation of some Hebrew
    # fonts into U+FFFD while the text layer has them (nabats 360: "10" -> "1�",
    # "6" -> "�"); the word checks pass, so the page needs its own check.
    page = PROSE + " לא תפחת מ-10 ימי עסקים רצופים, ולגבי שאר בעלי התפקידים לא תפחת מ-6 ימי עסקים"
    lost = PROSE + " לא תפחת מ � 1� ימי עסקים רצופים � ולגבי שאר בעלי התפקידים לא תפחת מ � � ימי עסקים"
    _, d, vlm = _run([_page(page, rawdict=_glyphs((page, 10)))], (lost, 0))
    assert d.called and vlm.transcribe_page.call_count == 1
    _, d, vlm = _run([_page(page, rawdict=_glyphs((page, 10)))], (page, 0))
    assert d.called and not vlm.transcribe_page.called


def test_empty_vlm_answer_is_retried_once():
    out, _, vlm = _run([_page(HEB)], (HEB, 1), vlm_outputs=["", "| VLM table |"])
    assert vlm.transcribe_page.call_count == 2 and "| VLM table |" in out


def test_empty_vlm_answer_keeps_docling_text():
    # e.g. Vertex blocks the page (content_filter) on both attempts
    out, _, vlm = _run([_page(MIXED)], (MIXED_REVERSED, 0), vlm_outputs=["", ""])
    assert vlm.transcribe_page.call_count == 2 and MIXED_REVERSED in out


def test_empty_vlm_answer_on_image_page_leaves_page_empty():
    # docling never saw an image page, so there is nothing to fall back to
    out, _, vlm = _run([_page(PROSE), _page("", image=True)], (PROSE, 0), vlm_outputs=["", ""])
    assert vlm.transcribe_page.call_count == 2 and "<!-- page 2 -->" in out


def test_image_page_routes_to_vlm():
    # Hebrew prose page carrying a large figure -> VLM before docling is even run
    _, d, vlm = _run([_page(HEB, image=True)], (HEB, 0))
    assert vlm.transcribe_page.called and not d.called


def test_scanned_doc_routes_all_pages_to_vlm():
    # near-empty text layer on every page -> scanned -> all VLM, no docling, no drops
    out, d, vlm = _run([_page(""), _page("   ")], (HEB, 0))
    assert vlm.transcribe_page.call_count == 2 and not d.called
    assert out != ""  # nothing dropped


def test_a_vlm_image_page_names_its_pictures():
    """The VLM transcribes a picture page as text; its pictures get ids and boxes from
    the PDF, so search sources can point at them and the gateway can cut them."""
    out, _, _ = _run([_page(PROSE), _page(HEB, image=True)], (PROSE, 0))
    page2 = out.split("<!-- page 2 -->")[1]
    assert "<!-- image page=2 n=1 id=p2-i1 bbox=0.00,0.00,0.84,0.83 -->" in page2
    assert "<!-- image page=" not in out.split("<!-- page 2 -->")[0]


# -- number check on VLM pages ---------------------------------------------------

def _glyphs(*runs):
    """rawdict with one span per (text, x0) run on one line; 4pt per glyph."""
    spans = []
    for text, x0 in runs:
        chars = [{"c": ch, "bbox": (x0 + 4 * n, 100, x0 + 4 * n + 4, 110)}
                 for n, ch in enumerate(text)]
        spans.append({"chars": chars})
    return {"blocks": [{"lines": [{"spans": spans}]}]}


# The page stores 91,394 as two RTL runs in reverse order: ',91' is drawn at x=212,
# '394' at x=200 -> plain extraction reads '394,91'; sorting glyphs by x gives 91,394.
# 1,536,691 is drawn normally.
TABLE = _glyphs((",394", 212), ("91", 204), ("1,536,691", 300))


def test_number_helpers():
    from app.converters.number_check import not_on_page, numbers, page_numbers
    assert numbers("2024 | 1,536,691 | 12 | 3038,3037 | 4.32") == {1536691: 1, 3038: 1, 3037: 1}
    assert page_numbers(_page(HEB, rawdict=TABLE)) == {91394: 1, 1536691: 1}
    assert not_on_page("| 91,394 | 1,536,991 |", page_numbers(_page(HEB, rawdict=TABLE))) == [1536991]


def test_vlm_numbers_match_page_no_retry():
    out, _, vlm = _run([_page(HEB, rawdict=TABLE)], (HEB, 1),
                       vlm_outputs=["| 91,394 | 1,536,691 |"])
    assert vlm.transcribe_page.call_count == 1 and "dbank:" not in out


def test_wrong_number_fixed_by_retry():
    out, _, vlm = _run([_page(HEB, rawdict=TABLE)], (HEB, 1),
                       vlm_outputs=["| 91,394 | 1,536,991 |", "| 91,394 | 1,536,691 |"])
    assert vlm.transcribe_page.call_count == 2
    assert "1,536,691" in out and "dbank:" not in out


def test_a_lost_digit_fixed_by_retry():
    # Tempo page 98: (8,16) for (8,616) went through, it reads as the list "8, 16"
    out, _, vlm = _run([_page(HEB, rawdict=TABLE)], (HEB, 1),
                       vlm_outputs=["| 91,39 | 1,536,691 |", "| 91,394 | 1,536,691 |"])
    assert vlm.transcribe_page.call_count == 2
    assert "91,394" in out and "dbank:" not in out


def test_a_lost_digit_flagged_when_retry_fails():
    out, _, vlm = _run([_page(HEB, rawdict=TABLE)], (HEB, 1),
                       vlm_outputs=["| 91,39 | 1,536,691 |", "| 9,394 | 1,53,691 |"])
    assert vlm.transcribe_page.call_count == 2
    assert "<!-- dbank: numbers with a digit lost: 91,39 -->" in out


@pytest.mark.parametrize("text, found", [
    ("(8,16)", ["8,16"]), ("861", ["861"]), ("616", ["616"]),
    ("8,616 and 616", []),        # the page's number is there
    ("8, 16, 86", []),            # small numbers, not one number
    ("8,6", []), ("8.16", []),    # two digits lost; a decimal
    ("817 pages", ["817"]), ("817", ["817"]),
    ("250", []),                  # the page has a 250 of its own
    ("3,603", []),                # not_on_page lists it already
])
def test_lost_digit(text, found):
    from app.converters.number_check import lost_digit
    page = {"817": "8,173", "250": "2,250 250", "3,603": "83,603"}.get(text.split()[0], "(8,616)")
    assert lost_digit(text, [(page, 0, 0)]) == found


def test_wrong_number_flagged_when_retry_fails():
    out, _, vlm = _run([_page(HEB, rawdict=TABLE)], (HEB, 1),
                       vlm_outputs=["| 91,394 | 1,536,991 |", "| 91,394 | 1,536,901 |"])
    assert vlm.transcribe_page.call_count == 2
    assert "<!-- dbank: numbers not on the page: 1,536,991 -->" in out


def _grid(*runs):
    """rawdict with one line per (text, x0, y) run; 4pt per glyph."""
    lines = [{"spans": [{"chars": [{"c": ch, "bbox": (x0 + 4 * n, y, x0 + 4 * n + 4, y + 10)}
                                   for n, ch in enumerate(text)]}]} for text, x0, y in runs]
    return {"blocks": [{"lines": lines}]}


# 2024 column on the right (x=300), 2023 on the left (x=200), three rows.
GRID = _grid(("2024", 300, 100), ("2023", 200, 100),
             ("2,505,293", 300, 120), ("1,994,001", 200, 120),
             ("1,715,080", 300, 140), ("1,375,592", 200, 140))
GRID_OK = "| | 2024 | 2023 |\n|---|---|---|\n| a | 2,505,293 | 1,994,001 |\n| b | 1,715,080 | 1,375,592 |"
GRID_SWAPPED = "| | 2024 | 2023 |\n|---|---|---|\n| a | 2,505,293 | 1,994,001 |\n| b | 1,375,592 | 1,715,080 |"


def test_value_in_the_wrong_column_fixed_by_retry():
    # every number is on the page, so only the table check can see this
    out, _, vlm = _run([_page(HEB, rawdict=GRID)], (HEB, 1),
                       vlm_outputs=[GRID_SWAPPED, GRID_OK])
    assert vlm.transcribe_page.call_count == 2
    assert GRID_OK in out and "dbank:" not in out


def test_value_in_the_wrong_column_flagged_when_retry_fails():
    out, _, vlm = _run([_page(HEB, rawdict=GRID)], (HEB, 1),
                       vlm_outputs=[GRID_SWAPPED, GRID_SWAPPED])
    assert vlm.transcribe_page.call_count == 2
    assert "<!-- dbank: table cells not where the page has them: 1375592 not in column 2" in out



def test_a_number_misread_twice_is_taken_from_the_page():
    # one digit wrong, then two digits in the wrong order: the page has 1,715,080 there
    out, _, vlm = _run([_page(HEB, rawdict=GRID)], (HEB, 1),
                       vlm_outputs=[GRID_OK.replace("1,715,080", "1,715,680"),
                                    GRID_OK.replace("1,715,080", "1,751,080")])
    assert vlm.transcribe_page.call_count == 2
    assert GRID_OK in out and "dbank:" not in out


@pytest.mark.parametrize("answer, listed", [
    (GRID_OK.replace("1,715,080", "9,999,080"), "9,999,080"),        # not a misread of it
    (GRID_OK.replace("1,715,080", "1,715,680").replace("1,994,001", "-"), "1,715,680"),  # two missing
    ("the total was 1,715,680; 2,505,293; 1,994,001; 1,375,592", "1,715,680"),  # no table cell
    (GRID_SWAPPED.replace("1,715,080", "1,715,680"), "1,715,680"),   # another column
])
def test_an_uncertain_number_stays_flagged(answer, listed):
    out, _, _vlm = _run([_page(HEB, rawdict=GRID)], (HEB, 1), vlm_outputs=[answer] * 3)
    assert listed in out and f"<!-- dbank: numbers not on the page: {listed} -->" in out


GRID_ONE_COLUMN = "| | 2024 |\n|---|---|\n| a | 2,505,293 |\n| b | 1,715,080 |"


@pytest.mark.parametrize("image", [False, True])
def test_a_lost_column_fixed_by_retry(image):
    # Tempo Q1 2024 page 26: one of three number columns came back, every number in it right
    for lost in (1, 2):
        out, _, vlm = _run([_page(HEB, image=image, rawdict=GRID)], (HEB, 1),
                           vlm_outputs=[GRID_ONE_COLUMN] * lost + [GRID_OK])
        assert vlm.transcribe_page.call_count == lost + 1
    assert GRID_OK in out and "dbank:" not in out


def test_a_lost_column_flagged_when_retry_fails():
    out, _, vlm = _run([_page(HEB, rawdict=GRID)], (HEB, 1), vlm_outputs=[GRID_ONE_COLUMN] * 3)
    assert vlm.transcribe_page.call_count == 3
    assert "<!-- dbank: numbers of the page missing here: 1,994,001; 1,375,592 -->" in out


def test_a_lost_column_is_worse_than_one_wrong_number():
    wrong = GRID_OK.replace("1,715,080", "9,999,080")
    out, _, _vlm = _run([_page(HEB, rawdict=GRID)], (HEB, 1), vlm_outputs=[GRID_ONE_COLUMN, wrong])
    assert wrong in out and "numbers not on the page: 9,999,080" in out and "missing here" not in out


def test_lost_numbers():
    from app.converters.number_check import lost_numbers
    runs = [(t, 0, 0) for t in "2024 91,394 91,394 12 34 56 78 90".split()]
    assert lost_numbers("91,394 and 91,394, 2024", runs) == ["12", "34", "56", "78", "90"]
    assert lost_numbers("91,394 91,394 12", runs) == []            # four small numbers
    assert lost_numbers("91,394 12 <!-- 91,394 -->", runs) == ["91,394"]


def test_wrong_number_on_a_picture_page_fixed_by_retry():
    # Strauss Q1 2024 page 124: 332,559 for 332,359 went through, the page has a picture
    out, _, vlm = _run([_page(HEB, image=True, rawdict=TABLE)], (HEB, 0),
                       vlm_outputs=["| 91,394 | 1,536,991 |", "| 91,394 | 1,536,691 |"])
    assert vlm.transcribe_page.call_count == 2
    assert "1,536,691" in out and "dbank:" not in out


def test_numbers_in_a_figure_description_are_not_checked():
    out, _, vlm = _run([_page(HEB, image=True, rawdict=TABLE)], (HEB, 0),
                       vlm_outputs=["| 91,394 |\n\n![chart: sales [NIS]\n2,345 and 6,789](image)"] * 3)
    # only the page's own missing number is reported
    assert re.findall("<!-- dbank:.*", out) == ["<!-- dbank: numbers of the page missing here: 1,536,691 -->"]


def test_numbers_inside_a_letterhead_image_are_not_flagged():
    # Amram annual 2024 page 185: the auditor's phone list is an image
    out, _, vlm = _run([_page(HEB, image=True, rawdict=TABLE)], (HEB, 0),
                       vlm_outputs=["| 91,394 | 1,536,691 |\n\n03-6085555"])
    assert vlm.transcribe_page.call_count == 1 and "dbank:" not in out


def test_scanned_page_is_not_number_checked():
    # no text layer -> nothing to check against -> one call, no flag
    out, _, vlm = _run([_page("")], (HEB, 0), vlm_outputs=["| 1,536,991 |"])
    assert vlm.transcribe_page.call_count == 1 and "dbank:" not in out


# -- page markers ------------------------------------------------------------------

def test_pages_carry_original_page_numbers_across_skipped_pages():
    # page 2 (blank) is skipped -> markers 1 and 3, in order
    out, _, _ = _run([_page(PROSE), _page(""), _page(PROSE)], (PROSE, 0),
                     vlm_outputs=None)
    assert out.startswith("<!-- page 1 -->")
    assert "<!-- page 2 -->" not in out and "<!-- page 3 -->" in out
    assert out.index("<!-- page 1 -->") < out.index("<!-- page 3 -->")


def test_vlm_page_keeps_its_page_number():
    out, _, vlm = _run([_page(HEB), _page(HEB, image=True)], (HEB, 0))
    assert vlm.transcribe_page.called
    assert out.index("<!-- page 1 -->") < out.index("<!-- page 2 -->")


def test_a_failed_page_is_asked_once_more():
    """A page that fails the table check is transcribed once more by the same model
    (the stronger escalation model was removed in 1.4.8.5); the better attempt wins."""
    conv = DbankConverter()
    vlm = MagicMock()
    vlm.transcribe_page.side_effect = [GRID_SWAPPED, GRID_OK]

    def ensure():
        conv._vlm = vlm

    with patch("pymupdf.open", return_value=_fake_doc([_page(HEB, rawdict=GRID)])), \
         patch.object(DbankConverter, "validate_path", return_value=None), \
         patch.object(DbankConverter, "_render", return_value="IMG_B64"), \
         patch.object(conv, "_docling_convert", return_value=(HEB, 1)), \
         patch.object(conv, "_ensure_vlm", side_effect=ensure):
        out = conv.convert(Path("/tmp/whatever.pdf"))
    assert vlm.transcribe_page.call_count == 2
    assert GRID_OK in out and "dbank:" not in out


def test_a_daily_cap_on_one_page_cancels_the_queued_pages():
    """One failed page fails the document; the queued pages must not each wait out a
    busy model first (a 200-page document used to run ~75 min before failing)."""
    from shared.llm_factory.core.resilience import LLMDailyLimitError

    conv = DbankConverter(vlm_concurrency=1)
    vlm = MagicMock()
    vlm.transcribe_page.side_effect = LLMDailyLimitError("daily token limit reached")
    pages = [_page("", image=True) for _ in range(20)]
    with patch("pymupdf.open", return_value=_fake_doc(pages)), \
         patch.object(DbankConverter, "validate_path", return_value=None), \
         patch.object(DbankConverter, "_render", return_value="IMG_B64"), \
         patch.object(conv, "_docling_convert", return_value=("", 0)), \
         patch.object(conv, "_ensure_vlm", side_effect=lambda: setattr(conv, "_vlm", vlm)), \
         pytest.raises(LLMDailyLimitError):
        conv.convert(Path("/tmp/whatever.pdf"))
    assert vlm.transcribe_page.call_count < 5, vlm.transcribe_page.call_count


# -- dbank v2: defaults, vlm_only, the checked empty-answer fallback ---------------

def test_tables_first_is_opt_in_and_the_prose_number_check_is_on(monkeypatch):
    """Pod-sized (3.6 GB, 1.4 CPU): TableFormer loses (Tempo annual 1062 s vs 477 s; the
    224-page bank report stops at the memory guard), so tables_first is opt-in; the prose
    number check alone costs nothing (613 s vs 709 s, 437 s vs 477 s) and stays on."""
    monkeypatch.delenv("DBANK_TABLES_FIRST", raising=False)
    monkeypatch.delenv("DBANK_PROSE_NUMBER_CHECK", raising=False)
    conv = DbankConverter()
    assert not conv._tables_first and conv._prose_number_check
    monkeypatch.setenv("DBANK_TABLES_FIRST", "1")
    monkeypatch.setenv("DBANK_PROSE_NUMBER_CHECK", "0")
    conv = DbankConverter()
    assert conv._tables_first and not conv._prose_number_check


def test_vlm_only_sends_every_page_to_the_vlm():
    conv = DbankConverter(vlm_only=True)
    vlm = MagicMock()
    vlm.transcribe_page.return_value = HEB
    with patch("pymupdf.open", return_value=_fake_doc([_page(PROSE), _page(HEB)])), \
         patch.object(DbankConverter, "validate_path", return_value=None), \
         patch.object(DbankConverter, "_render", return_value="IMG_B64"), \
         patch.object(conv, "_docling_convert") as dmock, \
         patch.object(conv, "_ensure_vlm", side_effect=lambda: setattr(conv, "_vlm", vlm)):
        out = conv.convert(Path("/tmp/whatever.pdf"))
    assert vlm.transcribe_page.call_count == 2 and not dmock.called
    assert "<!-- page 1 -->" in out and "<!-- page 2 -->" in out


def test_empty_vlm_answer_marks_docling_numbers_the_page_does_not_have():
    # the page says 2014; docling's text layer copy reads '4 201'
    page = PROSE + " התשע\"ד-2014"
    docling = PROSE + " התשע\"ד - 4 201"
    out, _, _ = _run([_page(page, rawdict=_glyphs((page, 10)))], (docling, 1), vlm_outputs=["", ""])
    assert docling in out and "numbers not verified against the page: 201" in out


# -- the CPU pass and the VLM calls overlap -------------------------------------------

def _overlap_run(transcribe, docling):
    """page 1 is an image page (straight to the VLM), pages 2-4 prose (docling)."""
    pages = [_page("", image=True)] + [_page(PROSE) for _ in range(3)]
    conv = DbankConverter()
    vlm = MagicMock()
    vlm.transcribe_page.side_effect = transcribe
    with patch("pymupdf.open", return_value=_fake_doc(pages)), \
         patch.object(DbankConverter, "validate_path", return_value=None), \
         patch.object(DbankConverter, "_render", return_value="IMG_B64"), \
         patch.object(conv, "_docling_convert", side_effect=docling) as dmock, \
         patch.object(conv, "_ensure_vlm", side_effect=lambda: setattr(conv, "_vlm", vlm)):
        return conv.convert(Path("/tmp/whatever.pdf")), dmock


def test_a_vlm_call_runs_while_docling_converts_later_pages():
    import threading
    started, seen = threading.Event(), []

    def transcribe(_img):
        started.set()
        return HEB

    def docling(*_a, **_k):
        seen.append(started.wait(timeout=5))  # sequential phases would never see it
        return (PROSE, 0)

    out, _ = _overlap_run(transcribe, docling)
    assert seen == [True, True, True]
    assert out.index("<!-- page 1 -->") < out.index("<!-- page 2 -->")  # order kept


def test_a_failed_vlm_call_stops_the_cpu_pass():
    import threading
    failed = threading.Event()

    def transcribe(_img):
        failed.set()
        raise RuntimeError("model down")

    def docling(*_a, **_k):
        failed.wait(timeout=5)
        import time
        time.sleep(0.05)  # let the future record its exception
        calls.append(1)
        return (PROSE, 0)

    calls = []
    with pytest.raises(RuntimeError, match="model down"):
        _overlap_run(transcribe, docling)
    assert len(calls) < 3, "the pass went on converting after a page call failed"
