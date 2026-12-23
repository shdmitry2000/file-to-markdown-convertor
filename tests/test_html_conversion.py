"""HTML pages on the docling lane: clean markdown, nothing a reader sees lost, nothing fetched."""
import pytest

from app.converters import docling_run
from app.converters.docling_options import pdf_converter

PAGE = """<!DOCTYPE html><html lang="he" dir="rtl"><head><meta charset="{charset}"><title>תעריפון</title>
<style>.a{{color:red}}</style><script>var x="NOISE_JS";</script></head><body>
<p>פתיח לפני הכותרת 999</p><table><tr><th>קוד</th><th>סניף</th></tr><tr><td>PRE</td><td>512</td></tr></table>
<!-- NOISE_COMMENT --><h1>תעריף עמלות</h1><p>עמלת <b>העברה</b> היא 47.5</p>
<table><tr><th>פעולה</th><th>עמלה</th></tr><tr><td>העברה בינלאומית</td><td>47.5</td></tr></table>
<script>NOISE_JS2()</script></body></html>"""


@pytest.fixture(scope="module")
def converter():
    return pdf_converter(do_ocr=False, do_table_structure=False, office=True)


@pytest.mark.parametrize("charset", ["utf-8", "windows-1255"])
def test_html_becomes_clean_markdown(converter, tmp_path, charset):
    path = tmp_path / "page.html"
    path.write_bytes(PAGE.format(charset=charset).encode(charset))
    md = docling_run.convert(converter, path)[0]
    assert "NOISE" not in md and "<td>" not in md and "color:red" not in md
    assert "# תעריף עמלות" in md and "| העברה בינלאומית | 47.5 |" in md


def test_text_above_the_first_heading_is_kept(converter, tmp_path):
    path = tmp_path / "page.htm"
    path.write_text(PAGE.format(charset="utf-8"), encoding="utf-8")
    md = docling_run.convert(converter, path)[0]
    assert "פתיח לפני הכותרת 999" in md and "| PRE | 512 |" in md
    assert md.index("999") < md.index("# תעריף עמלות")


def test_an_uploaded_page_makes_the_service_fetch_nothing(converter):
    from docling.datamodel.base_models import InputFormat

    opts = converter.format_to_options[InputFormat.HTML].backend_options
    assert opts.enable_remote_fetch is False and opts.enable_local_fetch is False
