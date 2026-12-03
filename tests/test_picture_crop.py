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


# -- Word / PowerPoint: the embedded image itself, by its pixel fingerprint -----------

def _office(name: str) -> bytes:
    from pathlib import Path
    return (Path(__file__).parent / "fixtures" / name).read_bytes()


def _color(png: bytes):
    pix = fitz.Pixmap(png)
    return tuple(pix.pixel(pix.width // 2, pix.height // 2))


def _docling_px(name: str) -> list[str]:
    """The px values the converter writes for the file's pictures, in tag order."""
    from pathlib import Path
    from docling.document_converter import DocumentConverter
    from app.converters.image_ids import IMAGE_TAG, annotate_images, parse_image_tag

    doc = DocumentConverter().convert(str(Path(__file__).parent / "fixtures" / name)).document
    md = annotate_images(doc.export_to_markdown(), doc)
    return [parse_image_tag(m.group(1))["px"] for m in IMAGE_TAG.finditer(md)]


def test_a_docx_picture_is_found_by_its_fingerprint():
    from app.pictures import office_image

    red, blue = _docling_px("office_two_pictures.docx")
    assert _color(office_image(_office("office_two_pictures.docx"), "docx", blue)[0]) == (0, 0, 255)
    assert _color(office_image(_office("office_two_pictures.docx"), "docx", red)[0]) == (255, 0, 0)


def test_a_slide_picture_is_the_one_the_tag_names_whatever_the_z_order():
    """Review 2026-12-03: red added first at the bottom, blue second at the top. docling
    reads top-down and tags blue first; counting the slide XML's pictures returned red."""
    from app.pictures import office_image

    first, second = _docling_px("office_zorder.pptx")
    assert _color(office_image(_office("office_zorder.pptx"), "pptx", first)[0]) == (0, 0, 255)
    assert _color(office_image(_office("office_zorder.pptx"), "pptx", second)[0]) == (255, 0, 0)


@pytest.mark.parametrize("px", [None, "", "zz", "0123456789ab"])
def test_a_missing_or_unknown_fingerprint_is_refused(px):
    from app.pictures import CropError, office_image

    with pytest.raises(CropError):
        office_image(_office("office_two_pictures.docx"), "docx", px)


def test_oversized_media_is_not_decompressed(monkeypatch):
    from app import pictures

    monkeypatch.setattr(pictures, "MAX_MEDIA_TOTAL", 10)
    with pytest.raises(pictures.CropError, match="too large"):
        pictures.office_image(_office("office_two_pictures.docx"), "docx", _docling_px("office_two_pictures.docx")[0])


def test_a_broken_original_is_a_crop_error_not_a_500():
    from app.pictures import CropError, crop_png, office_image

    with pytest.raises(CropError):
        office_image(b"not a zip", "docx", "0123456789ab")
    with pytest.raises(CropError):
        crop_png(b"%PDF-broken", page=1, bbox=(0.0, 0.0, 1.0, 1.0))


def test_the_endpoint_serves_an_office_picture(client):
    from shared.file_storage import file_store

    file_store().write_bytes("space1/raw/deck.pptx", _office("office_zorder.pptx"))
    first = _docling_px("office_zorder.pptx")[0]
    r = client.get("/pictures/crop", params={"file_key": "space1/raw/deck.pptx", "page": 1, "px": first})
    assert r.status_code == 200 and _color(r.content) == (0, 0, 255)
    assert client.get("/pictures/crop", params={"file_key": "space1/raw/deck.pptx", "page": 1}).status_code == 422
