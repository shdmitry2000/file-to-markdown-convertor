"""docling-parse 7.25+ writes U+FFFD for the digits and punctuation of some Hebrew PDF
fonts while the PDF's text layer has them (directive 360: "10" -> "1\ufffd", "6" ->
"\ufffd", and the answer said 5 days). Such a PDF is converted again with dbank."""
from __future__ import annotations

import queue
from unittest.mock import MagicMock, patch

import pymupdf
import pytest

from app.workers import worker

GOOD = "at least 10 business days, and for all other employees at least 6 business days"
LOST = "at least 1\ufffd business days\ufffd and for all other employees at least \ufffd business days"
FIXED = "<!-- page 1 -->\n\n" + GOOD


@pytest.fixture
def pdf(tmp_path):
    path = tmp_path / "360.pdf"
    with pymupdf.open() as doc:
        doc.new_page().insert_text((72, 72), GOOD)
        doc.save(path)
    return str(path)


def _convert(path, markdown, dbank):
    """The cold path with docling's answer and dbank's stubbed."""
    out, docling = queue.Queue(), object()
    with patch("app.converters.docling_options.pdf_converter", return_value=docling), \
         patch("app.converters.docling_run.convert", return_value=(markdown, 1, "360", "test")), \
         patch("app.converters.dbank.DbankConverter", return_value=dbank) as cls:
        worker._convert_job(path, "docling", False, out, True)
    status, payload = out.get_nowait()[:2]
    assert status == "success", payload
    return payload, cls, docling


def test_a_pdf_that_lost_characters_is_converted_again_with_dbank(pdf):
    dbank = MagicMock(convert=MagicMock(return_value=FIXED))
    payload, cls, docling = _convert(pdf, LOST, dbank)
    assert payload["markdown"] == FIXED and payload["converter_used"] == "docling+dbank"
    # the loaded models are reused: a second set is ~0.9 GB
    assert cls.call_args.kwargs["docling"] is docling


def test_a_good_pdf_stays_on_docling(pdf):
    payload, cls, _ = _convert(pdf, GOOD, MagicMock())
    assert payload["markdown"] == GOOD and payload["converter_used"] == "docling"
    assert not cls.called


def test_without_a_working_vlm_the_docling_text_is_kept(pdf):
    dbank = MagicMock(convert=MagicMock(side_effect=RuntimeError("no VLM configured")))
    payload, _, _ = _convert(pdf, LOST, dbank)
    assert payload["markdown"] == LOST and payload["converter_used"] == "docling"


def test_characters_the_pdf_itself_lacks_are_not_lost(pdf):
    page = MagicMock(get_text=MagicMock(return_value=LOST))
    doc = MagicMock(__enter__=lambda s: [page], __exit__=lambda *a: None)
    with patch("pymupdf.open", return_value=doc):
        assert worker._docling_lost_characters(pdf, LOST) is False


def test_only_pdfs_are_checked():
    assert worker._docling_lost_characters("/x/a.docx", LOST) is False


def test_the_warm_worker_does_the_same_and_beats_per_page(pdf):
    import multiprocessing

    beats = multiprocessing.Value("i", 0)
    jobs, out, docling = queue.Queue(), queue.Queue(), MagicMock()
    jobs.put((pdf, None))
    jobs.put(None)

    def dbank(docling, on_progress):
        return MagicMock(convert=lambda _p: (on_progress(1, 1), FIXED)[1])

    with patch("app.converters.docling_options.pdf_converter", return_value=docling), \
         patch.object(worker, "_prewarm_convert"), patch.object(worker, "_die_with_parent"), \
         patch.object(worker, "_install_page_progress"), \
         patch("app.converters.docling_run.convert", return_value=(LOST, 1, "360", "test")), \
         patch("app.converters.dbank.DbankConverter", side_effect=dbank) as cls:
        worker._warm_docling_loop(jobs, out, False, True, beats, multiprocessing.Value("i", 0))
    assert out.get_nowait()[0] == "ready"
    status, payload = out.get_nowait()[:2]
    assert status == "success", payload
    assert payload["markdown"] == FIXED and payload["converter_used"] == "docling+dbank"
    assert cls.call_args.kwargs["docling"] is docling and beats.value == 1
