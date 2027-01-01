"""Hebrew Windows CSV files and web pages reach docling as UTF-8; every other file as it is."""
import pytest
from docling.document_converter import DocumentConverter

from app.converters import docling_run

ROWS = 'שם,סכום,הערה\r\nדני כהן,"1,500",אושר על ידי הבנק\r\nרונית לוי,2300,לקוח VISA\r\n'
PAGE = "<html><head>{}</head><body><h1>נוהל אשראי</h1><p>העמלה היא 5% מהסכום.</p></body></html>"
NAMED = "<meta charset='windows-1255'>"


def _markdown(path, data: bytes) -> str:
    path.write_bytes(data)
    return docling_run.convert(DocumentConverter(), path)[0]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "cp1255"])
def test_a_hebrew_csv_is_read_as_excel_saves_it(tmp_path, encoding):
    md = _markdown(tmp_path / "a.csv", ROWS.encode(encoding))
    assert all(word in md for word in ("שם", "דני כהן", "1,500", "אושר על ידי הבנק", "VISA"))


@pytest.mark.parametrize("head,encoding", [("", "utf-8"), ("", "cp1255"), (NAMED, "cp1255")])
def test_a_hebrew_web_page_is_read_with_or_without_a_named_encoding(tmp_path, head, encoding):
    md = _markdown(tmp_path / "a.html", PAGE.format(head).encode(encoding))
    assert "# נוהל אשראי" in md and "העמלה היא 5% מהסכום." in md


def test_a_western_csv_is_still_read_as_western(tmp_path):
    md = _markdown(tmp_path / "a.csv", "nom,ville\r\nRené Lévêque,Orléans\r\nZoë,Genève\r\n".encode("cp1252"))
    assert "René Lévêque" in md and "Genève" in md


def test_a_damaged_byte_does_not_turn_a_utf8_csv_into_another_encoding(tmp_path):
    md = _markdown(tmp_path / "a.csv", ROWS.encode() + b"\xff,1,2\r\n")
    assert "דני כהן" in md


def test_the_document_keeps_the_files_name(tmp_path):
    (tmp_path / "דוח.csv").write_bytes(ROWS.encode("cp1255"))
    assert "דוח" in docling_run.convert(DocumentConverter(), tmp_path / "דוח.csv")[2]
