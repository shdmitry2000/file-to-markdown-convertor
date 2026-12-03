"""Picture crops cut from the original on request (GET /pictures/crop).

Every identified picture has its page and box (<!-- image page/n/id/bbox -->), and the
original PDF is in the space's storage, so a crop needs nothing stored: the gateway asks
this service, which already reads PDFs, to cut the box out of the page as a PNG.
"""

from __future__ import annotations

import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient

PNG = b"\x89PNG\r\n\x1a\n"


@pytest.fixture(autouse=True)
def mock_zmq(monkeypatch):
    from tests.zmq_fakes import FakeContext

    monkeypatch.setattr("zmq.Context", FakeContext)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("FILE_STORAGE_BACKEND", "pvc")
    monkeypatch.setenv("PROJECTS_BASE_PATH", str(tmp_path))
    monkeypatch.setenv("CONVERTED_FILES_DIR", str(tmp_path / "converted"))
    from app import storage
    from shared.file_storage import reset_file_store_cache

    storage.reset()
    reset_file_store_cache()
    from app.api.main import app
    with TestClient(app) as c:
        yield c
    storage.reset()
    reset_file_store_cache()


def _pdf_bytes(pages=2) -> bytes:
    doc = fitz.open()
    for _ in range(pages):
        page = doc.new_page(width=600, height=800)
        page.insert_text((50, 60), "Annual report", fontsize=12)
    data = doc.tobytes()
    doc.close()
    return data


@pytest.fixture
def stored_pdf(client):
    from shared.file_storage import file_store

    key = "space1/raw/report.pdf"
    file_store().write_bytes(key, _pdf_bytes())
    return key


def test_crop_png_cuts_the_box_out_of_the_page():
    from app.pictures import crop_png

    png = crop_png(_pdf_bytes(), page=2, bbox=(0.0, 0.0, 0.5, 0.25), dpi=72)
    assert png.startswith(PNG)
    pix = fitz.Pixmap(png)
    assert (pix.width, pix.height) == (300, 200)


@pytest.mark.parametrize("page,bbox", [
    (0, (0, 0, 1, 1)), (3, (0, 0, 1, 1)),            # no such page
    (1, (0.5, 0, 0.4, 1)), (1, (0, 0, 1.2, 1)),        # box upside down / off the page
    (1, (0, 0, 0.001, 0.001)),                         # too small to be a picture
])
def test_a_bad_page_or_box_is_refused(page, bbox):
    from app.pictures import CropError, crop_png

    with pytest.raises(CropError):
        crop_png(_pdf_bytes(), page=page, bbox=bbox)


def test_a_huge_box_is_rendered_at_a_capped_size():
    from app.pictures import MAX_PIXELS, crop_png

    pix = fitz.Pixmap(crop_png(_pdf_bytes(), page=1, bbox=(0, 0, 1, 1), dpi=600))
    assert pix.width * pix.height <= MAX_PIXELS


def test_the_endpoint_serves_a_png(client, stored_pdf):
    r = client.get("/pictures/crop", params={"file_key": stored_pdf, "page": 1, "bbox": "0.1,0.1,0.6,0.4"})
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert r.content.startswith(PNG)


def test_the_endpoint_refuses_bad_input(client, stored_pdf):
    get = lambda **p: client.get("/pictures/crop", params=p).status_code  # noqa: E731
    assert get(file_key="space1/raw/missing.pdf", page=1, bbox="0,0,1,1") == 404
    assert get(file_key="../etc/passwd", page=1, bbox="0,0,1,1") == 400
    assert get(file_key=stored_pdf, page=9, bbox="0,0,1,1") == 422
    assert get(file_key=stored_pdf, page=1, bbox="a,b,c,d") == 422
    assert get(file_key="space1/raw/sheet.xlsx", page=1, bbox="0,0,1,1") == 415


# -- Word / PowerPoint: the embedded image itself, by order ---------------------------

def _office(name: str) -> bytes:
    from pathlib import Path
    return (Path(__file__).parent / "fixtures" / name).read_bytes()


def _color(png: bytes):
    pix = fitz.Pixmap(png)
    return tuple(pix.pixel(pix.width // 2, pix.height // 2))


def test_a_docx_picture_is_its_embedded_image_in_document_order():
    from app.pictures import office_image

    data, media = office_image(_office("office_two_pictures.docx"), "docx", n=2)
    assert media == "image/png" and _color(data) == (0, 0, 255)          # the second: blue
    assert _color(office_image(_office("office_two_pictures.docx"), "docx", n=1)[0]) == (255, 0, 0)


def test_a_pptx_picture_is_the_nth_on_its_slide():
    from app.pictures import office_image

    data, _ = office_image(_office("office_three_pictures.pptx"), "pptx", n=2, page=2)
    assert _color(data) == (0, 0, 0)                                        # slide 2, second: black
    assert _color(office_image(_office("office_three_pictures.pptx"), "pptx", n=1, page=1)[0]) == (0, 128, 0)


@pytest.mark.parametrize("ext,n,page", [("docx", 3, None), ("docx", 0, None), ("pptx", 1, 9), ("pptx", 3, 2), ("pptx", 1, None)])
def test_an_office_picture_that_is_not_there_is_refused(ext, n, page):
    from app.pictures import CropError, office_image

    name = "office_two_pictures.docx" if ext == "docx" else "office_three_pictures.pptx"
    with pytest.raises(CropError):
        office_image(_office(name), ext, n=n, page=page)


def test_the_endpoint_serves_an_office_picture(client):
    from shared.file_storage import file_store

    file_store().write_bytes("space1/raw/deck.pptx", _office("office_three_pictures.pptx"))
    r = client.get("/pictures/crop", params={"file_key": "space1/raw/deck.pptx", "page": 2, "n": 2})
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert client.get("/pictures/crop", params={"file_key": "space1/raw/deck.pptx", "page": 2}).status_code == 422
