"""docling_run: PDFs in page batches, tables re-read from the PDF, unverified numbers marked."""
import tempfile
from pathlib import Path
from unittest.mock import patch

import pymupdf
import pytest

from app.converters import docling_run
from app.converters.docling_options import pdf_converter


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")  # cached models, no Hub round trips


@pytest.fixture(scope="module")
def converter():
    mp = pytest.MonkeyPatch()
    mp.setenv("HF_HUB_OFFLINE", "1")
    try:
        return pdf_converter(do_ocr=False, do_table_structure=True)
    finally:
        mp.undo()


def _pdf(texts) -> str:
    doc = pymupdf.open()
    for t in texts:
        doc.new_page().insert_text((72, 72), t, fontsize=11)
    path = Path(tempfile.mkdtemp()) / "doc.pdf"
    doc.save(path)
    return str(path)


def test_a_pdf_converts_in_page_batches_and_keeps_every_page(converter, monkeypatch):
    monkeypatch.setenv("DOCLING_BATCH_PAGES", "2")
    path = _pdf(["First page alpha 1111", "Second page beta 2222", "Third page gamma 3333"])
    with patch.object(converter, "convert", wraps=converter.convert) as spy:
        md, pages, _name, _origin = docling_run.convert(converter, path)
    assert [c.kwargs["page_range"] for c in spy.call_args_list] == [(1, 2), (3, 3)]
    assert pages == 3
    assert md.index("alpha") < md.index("beta") < md.index("gamma")
    assert "not verified" not in md


def test_a_number_the_page_does_not_have_is_marked(converter):
    path = _pdf(["The law of 2014 applies here, in full and as amended."])
    with patch("app.converters.docling_run.not_verbatim", return_value=["201"]):
        md, *_ = docling_run.convert(converter, path)
    assert "<!-- docling: numbers not verified against the page: p1: 201 -->" in md


def test_other_formats_convert_whole():
    class _Doc:
        name, origin = "memo", None

        def export_to_markdown(self):
            return "# memo"

        def num_pages(self):
            return 1

        def iterate_items(self):
            return iter(())

    class _Conv:
        def __init__(self):
            self.calls = []

        def convert(self, path, **kw):
            self.calls.append(kw)
            return type("R", (), {"document": _Doc()})()

    conv = _Conv()
    md, pages, *_ = docling_run.convert(conv, "/tmp/memo.docx")
    assert md == "# memo" and pages == 1 and conv.calls == [{}]
