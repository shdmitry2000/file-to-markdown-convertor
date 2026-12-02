"""dbank converts pages with docling in batches (page_range), not one page at a time."""
import tempfile
from pathlib import Path
from unittest.mock import patch

import pymupdf
import pytest

from app.converters.dbank import DbankConverter

PROSE = "This page is prose with a number 2024 in it. " * 6


def _pdf() -> str:
    doc = pymupdf.open()
    for n in range(3):
        page = doc.new_page()
        page.insert_text((72, 72), PROSE[:80], fontsize=11)
        if n == 1:  # page 2 carries a ruled table
            for r in range(4):
                for c in range(3):
                    rect = pymupdf.Rect(72 + c * 120, 120 + r * 22, 192 + c * 120, 142 + r * 22)
                    page.draw_rect(rect, color=(0, 0, 0), width=0.5)
                    page.insert_text((rect.x0 + 6, rect.y1 - 7), f"{(r + 1) * (c + 3) * 111:,}", fontsize=10)
    path = Path(tempfile.mkdtemp()) / "three.pdf"
    doc.save(path)
    return str(path)


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")  # cached models, no Hub round trips


def test_pages_come_from_one_docling_call_with_their_own_tables():
    path = _pdf()
    conv = DbankConverter(tables_first=True)
    conv._docling_convert(path, page=1)  # builds docling
    with patch.object(conv._docling, "convert", wraps=conv._docling.convert) as spy:
        conv._batch = None
        pages = [conv._docling_convert(path, page=p) for p in (1, 2, 3)]
    assert spy.call_count == 1 and spy.call_args.kwargs["page_range"] == (1, 3)
    assert [n for _md, n in pages] == [0, 1, 0]
    assert "1,332" in pages[1][0]          # the table cell, re-read from the PDF
    assert "1,332" not in pages[0][0]       # page 1's markdown is page 1 only


def test_a_page_past_the_batch_loads_the_next_batch(monkeypatch):
    monkeypatch.setenv("DOCLING_BATCH_PAGES", "2")
    path = _pdf()
    conv = DbankConverter(tables_first=True)
    conv._docling_convert(path, page=1)
    with patch.object(conv._docling, "convert", wraps=conv._docling.convert) as spy:
        conv._batch = None
        for p in (1, 2, 3):
            conv._docling_convert(path, page=p)
    assert [c.kwargs["page_range"] for c in spy.call_args_list] == [(1, 2), (3, 3)]
