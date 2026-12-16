"""Inspect layout overlay: one page of an original — dbank's route for it and docling's
boxes (POST /layout, then GET /layout/{id}). Nothing is stored; the task runs on a
worker ahead of queued conversions."""

from __future__ import annotations

from pathlib import Path

import pymupdf as fitz
import pytest
from fastapi.testclient import TestClient


def _table_doc(doc: fitz.Document) -> None:
    page = doc.new_page()
    page.insert_text((72, 60), "Quarterly results", fontsize=14)
    for r in range(4):
        for c in range(3):
            rect = fitz.Rect(72 + c * 120, 90 + r * 22, 192 + c * 120, 112 + r * 22)
            page.draw_rect(rect, color=(0, 0, 0), width=0.5)
            page.insert_text((rect.x0 + 6, rect.y1 - 7), f"{(r + 1) * (c + 3) * 111:,}", fontsize=10)


def _pdf(tmp_path: Path, build) -> Path:
    doc = fitz.open()
    build(doc)
    path = tmp_path / "doc.pdf"
    doc.save(path)
    return path


@pytest.fixture(scope="module")
def dbank():
    from app.converters.dbank import DbankConverter
    return DbankConverter(table_structure=True)


# -- the converter: route + boxes -------------------------------------------------

def test_a_table_page_goes_to_the_vlm_and_its_cells_have_boxes(dbank, tmp_path):
    out = dbank.page_layout(_pdf(tmp_path, _table_doc), 1)
    assert out["page"] == 1 and out["pages"] == 1
    assert out["route"] == {"lane": "vlm", "why": "table"}
    (table,) = out["tables"]
    assert (table["rows"], table["cols"]) == (4, 3)
    assert len(table["cells"]) == 12
    for box in [table["bbox"], *(c["bbox"] for c in table["cells"])]:
        left, top, right, bottom = box
        assert 0 <= left < right <= 1 and 0 <= top < bottom <= 1   # fractions, top-left origin
    assert {(c["row"], c["col"]) for c in table["cells"]} == {(r, c) for r in range(4) for c in range(3)}


def test_a_page_without_text_is_blank_in_a_document_with_text(dbank, tmp_path):
    def build(doc):
        for _ in range(3):
            doc.new_page().insert_text((72, 72), "Annual report " * 8, fontsize=11)
        doc.new_page()
    out = dbank.page_layout(_pdf(tmp_path, build), 4)
    assert out["route"]["lane"] == "blank"


def test_a_scanned_document_routes_every_page_to_the_vlm(dbank, tmp_path):
    def build(doc):
        page = doc.new_page()
        pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 400, 300), False)
        pix.clear_with(200)
        page.insert_image(page.rect, pixmap=pix)
    assert dbank.page_layout(_pdf(tmp_path, build), 1)["route"] == {"lane": "vlm", "why": "scanned"}


def test_a_page_outside_the_document_is_refused(dbank, tmp_path):
    with pytest.raises(ValueError, match="page 2 is not in this document"):
        dbank.page_layout(_pdf(tmp_path, _table_doc), 2)


def test_routing_splits_without_changing_the_conversion(tmp_path):
    """convert() still routes through _route_page: a table page reaches the VLM with the
    page's numbers to check (the VLM itself is faked)."""
    from app.converters.dbank import DbankConverter

    seen = []

    class FakeVLM:
        def transcribe_page(self, img_b64, *a, **k):
            return "| a |\n|---|\n| 111 |"

    conv = DbankConverter(vlm=FakeVLM())
    conv._transcribe_checked = lambda img, runs, i, picture: seen.append((i, bool(runs))) or "TABLE"
    md = conv.convert(_pdf(tmp_path, _table_doc))
    assert seen == [(0, True)]
    assert md.startswith("<!-- page 1 -->") and "TABLE" in md


# -- the dispatcher ----------------------------------------------------------------

def test_a_layout_task_goes_before_queued_conversions():
    import zmq

    from app.dispatch import Dispatcher, task_id

    ctx = zmq.Context()
    try:
        d = Dispatcher(ctx.socket(zmq.ROUTER), on_fail=lambda *a: None)
        d.submit({"conversion_id": "c1"})
        d.submit({"conversion_id": "c2"})
        d.submit({"type": "layout", "layout_id": "L1"}, front=True)
        assert task_id({"type": "layout", "layout_id": "L1"}) == "L1"
        assert d.state("L1")["queue_position"] == 1
        assert d.state("c1")["queue_position"] == 2
    finally:
        ctx.destroy(linger=0)


# -- the API -----------------------------------------------------------------------

@pytest.fixture
def client(tmp_path, monkeypatch):
    from tests.zmq_fakes import FakeContext
    monkeypatch.setattr("zmq.Context", FakeContext)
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


def test_layout_round_trip(client):
    from app.api import main
    from shared.file_storage import file_store

    key = "space1/raw/report.pdf"
    doc = fitz.open()
    doc.new_page()
    file_store().write_bytes(key, doc.tobytes())

    r = client.post("/layout", json={"file_key": key, "page": 1})
    assert r.status_code == 200, r.text
    lid = r.json()["layout_id"]
    pending = client.get(f"/layout/{lid}").json()
    assert pending["status"] == "pending" and pending["file_key"] == key and pending["page"] == 1
    assert pending["state"] == "queued" and pending["queue_position"] == 1

    main._apply_result({"type": "layout", "layout_id": lid, "status": "completed",
                        "layout": {"route": {"lane": "docling", "why": ""}, "blocks": [], "tables": []}})
    done = client.get(f"/layout/{lid}").json()
    assert done["status"] == "completed" and done["file_key"] == key   # kept for the gateway's space check
    assert done["layout"]["route"]["lane"] == "docling"


@pytest.mark.parametrize("body,code", [
    ({"file_key": "space1/raw/notes.docx", "page": 1}, 415),
    ({"file_key": "space1/raw/missing.pdf", "page": 1}, 404),
    ({"file_key": "space1/raw/x.pdf", "page": 0}, 422),
])
def test_layout_refuses(client, body, code):
    assert client.post("/layout", json=body).status_code == code


def test_an_unknown_layout_id_is_404(client):
    assert client.get("/layout/nope").status_code == 404


def test_a_file_replaced_at_the_same_path_is_read_again(dbank, tmp_path):
    """pvc keeps a re-uploaded file's path: the cached docling batch must not answer for it."""
    import os
    import time

    def prose(doc):
        doc.new_page().insert_text((72, 72), "Annual report " * 8, fontsize=11)

    path = _pdf(tmp_path, prose)
    assert dbank.page_layout(path, 1)["tables"] == []
    time.sleep(0.01)
    (tmp_path / "new").mkdir()
    os.replace(_pdf(tmp_path / "new", _table_doc), path)
    out = dbank.page_layout(path, 1)
    assert out["route"] == {"lane": "vlm", "why": "table"} and len(out["tables"]) == 1


def test_layout_is_refused_without_warm_workers(monkeypatch):
    """Inline, docling would run in the worker process with no timeout."""
    from app.workers import worker

    monkeypatch.setenv("DOCLING_WARM_WORKER", "false")
    sent = []

    class Sock:
        def send_json(self, msg):
            sent.append(msg)

    worker._layout_task({"layout_id": "L1", "file_key": "s/raw/a.pdf", "page": 1}, Sock())
    (msg,) = sent
    assert msg["status"] == "failed" and "warm workers" in msg["error"] and msg["layout_id"] == "L1"


def _cover_doc(doc):
    """Text pages plus a cover with no text layer: its 'title' is filled vector shapes."""
    cover = doc.new_page()
    for k in range(6):  # ~ a drawn title line and a logo, ~4% of the page
        cover.draw_rect(fitz.Rect(150 + k * 50, 300, 190 + k * 50, 340), fill=(0.1, 0.2, 0.5), color=None)
    cover.draw_circle(fitz.Point(300, 150), 40, fill=(0.8, 0.1, 0.1), color=None)
    for _ in range(3):
        doc.new_page().insert_text((72, 72), "Annual report " * 8, fontsize=11)
    speck = doc.new_page()
    speck.draw_rect(fitz.Rect(300, 800, 302, 802), fill=(0, 0, 0), color=None)  # a dot: still empty


def test_a_page_drawn_without_a_text_layer_goes_to_the_vlm(dbank, tmp_path):
    path = _pdf(tmp_path, _cover_doc)
    assert dbank.page_layout(path, 1)["route"] == {"lane": "vlm", "why": "no text layer"}
    assert dbank.page_layout(path, 5)["route"]["lane"] == "blank"


def test_a_drawn_cover_is_kept_in_the_conversion(tmp_path):
    from app.converters.dbank import DbankConverter

    conv = DbankConverter(vlm=object())
    conv._transcribe_checked = lambda img, runs, i, picture: f"VLM page {i + 1}"
    md = conv.convert(_pdf(tmp_path, _cover_doc))
    assert md.startswith("<!-- page 1 -->\n\nVLM page 1")
    assert "<!-- page 5 -->" not in md   # the speck page is still skipped
