"""The VLM fallback re-reads rendered PDF pages, so it runs for PDFs only.

A table-heavy docx (a Hebrew form: mostly `|`, `-` and blanks) reads as "unusable"
by letter ratio. Sending it to the VLM failed the whole file — the VLM opens only
PDFs, and on OCP its pod-lane client cannot even be built (no PROXY_AUTH_TOKEN).
"""
from __future__ import annotations

import pytest

from app.workers import worker

TABLE_FORM = "| שם | |\n|---|---|\n" + "| | |\n" * 100  # letters/len < 0.10


def test_a_table_heavy_form_reads_as_unusable():
    assert worker._docling_output_unusable(TABLE_FORM)


def test_a_docx_keeps_docling_output():
    assert worker._vlm_fallback_wanted("/x/301_טופס.docx", TABLE_FORM) is False


def test_a_pdf_with_a_broken_text_layer_still_goes_to_the_vlm():
    assert worker._vlm_fallback_wanted("/x/scan.PDF", TABLE_FORM) is True


def test_usable_output_never_goes_to_the_vlm():
    assert worker._vlm_fallback_wanted("/x/a.pdf", "plain readable text " * 20) is False


def test_the_fallback_cannot_be_turned_off(monkeypatch):
    """VLM_FALLBACK_ENABLED was removed in 1.4.8.5 (never set to anything but on)."""
    monkeypatch.setenv("VLM_FALLBACK_ENABLED", "false")
    assert worker._vlm_fallback_wanted("/x/scan.pdf", TABLE_FORM) is True


def test_an_empty_non_pdf_still_fails_loudly():
    with pytest.raises(Exception, match="Unreadable document"):
        worker._vlm_fallback_wanted("/x/empty.docx", "  \n")


def test_page_marks_are_not_the_documents_letters():
    assert worker._docling_output_unusable("<!-- page 1 -->\n\n(1) 2 3 ; 4")
    assert not worker._docling_output_unusable("<!-- page 1 -->\n\nשלום")


def test_image_tags_are_not_the_documents_letters():
    """A scan converts to these only; their letters kept it away from the VLM."""
    tags = "<!-- page 1 -->\n\n<!-- image page=1 n=1 id=p1-i1 bbox=0.10,0.04,0.28,0.42 -->\n\n" * 9
    assert worker._vlm_fallback_wanted("/x/scan.pdf", tags) is True
    assert worker._vlm_fallback_wanted("/x/deck.pdf", tags + "plain readable text") is False


def test_a_pdf_that_converts_to_image_tags_only_is_read_by_the_vlm(monkeypatch):
    import queue

    from app.converters import docling_options, docling_run, vlm
    tags = "<!-- page 1 -->\n\n<!-- image page=1 n=1 id=p1-i1 bbox=0.10,0.04,0.28,0.42 -->"
    monkeypatch.setattr(docling_options, "pdf_converter", lambda **kw: object())
    monkeypatch.setattr(docling_run, "convert", lambda converter, path: (tags, 1, "deck", ""))

    class _VLM:
        def convert(self, path):
            return "Company registration in Bulgaria, 2500 EUR"
    monkeypatch.setattr(vlm, "VLMConverter", _VLM)

    out = queue.Queue()
    worker._convert_job("/x/deck.pdf", "docling", False, out, True)
    status, result = out.get_nowait()
    assert status == "success", result
    assert result["converter_used"] == "docling+vlm" and "2500 EUR" in result["markdown"]
