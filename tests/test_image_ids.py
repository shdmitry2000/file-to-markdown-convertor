"""Image placeholders carry their page, position and id (app/converters/image_ids.py)."""

from docling_core.types.doc import BoundingBox, CoordOrigin, DoclingDocument, ProvenanceItem, Size

from app.converters.image_ids import IMAGE_TAG, annotate_images, parse_image_tag


def _doc(pages: list[int]) -> DoclingDocument:
    doc = DoclingDocument(name="t")
    for p in sorted(set(pages)):
        doc.add_page(page_no=p, size=Size(width=100, height=200))
    for k, p in enumerate(pages):
        doc.add_text(label="text", text=f"paragraph {k}")
        doc.add_picture(prov=ProvenanceItem(
            page_no=p,
            bbox=BoundingBox(l=10, t=190, r=90, b=110, coord_origin=CoordOrigin.BOTTOMLEFT),
            charspan=(0, 0),
        ))
    return doc


def test_each_placeholder_gets_page_position_id_and_box():
    doc = _doc([1, 1, 2])
    md = annotate_images(doc.export_to_markdown(), doc)
    tags = [parse_image_tag(m.group(1)) for m in IMAGE_TAG.finditer(md)]
    assert [t["id"] for t in tags] == ["p1-i1", "p1-i2", "p2-i1"]
    assert tags[0]["page"] == "1" and tags[0]["n"] == "1"
    assert tags[0]["bbox"] == "0.10,0.05,0.90,0.45", "top-left origin fractions"
    assert "<!-- image -->" not in md


def test_a_single_page_conversion_uses_the_callers_page():
    doc = _doc([1])  # dbank converts one page at a time: docling sees page 1
    md = annotate_images(doc.export_to_markdown(), doc, page=23)
    assert "id=p23-i1" in md and "page=23" in md


def test_counts_that_disagree_leave_the_markdown_alone():
    doc = _doc([1, 2])
    md = doc.export_to_markdown() + "\n\n<!-- image -->\n"
    assert annotate_images(md, doc) == md


def test_markdown_without_images_is_untouched():
    doc = DoclingDocument(name="t")
    assert annotate_images("# title\n\ntext", doc) == "# title\n\ntext"


def test_one_page_of_a_multi_page_document_matches_that_pages_pictures():
    # dbank converts pages in batches and exports them one by one
    doc = _doc([1, 2])
    md = annotate_images(doc.export_to_markdown(page_no=2), doc, page=2)
    tags = [parse_image_tag(m.group(1)) for m in IMAGE_TAG.finditer(md)]
    assert [t["id"] for t in tags] == ["p2-i1"]


# -- pictures on pages the VLM transcribes (dbank, slides) ------------------------

def _fitz_page(boxes, w=600.0, h=800.0):
    from unittest.mock import MagicMock
    pg = MagicMock()
    pg.rect.width, pg.rect.height = w, h
    pg.get_image_info.return_value = [{"bbox": b} for b in boxes]
    return pg


def test_vlm_pages_get_tags_from_the_pdfs_own_image_boxes():
    """A page the VLM transcribes has no docling picture to identify: its pictures
    come from the PDF's embedded images, in reading order, logos left out."""
    from app.converters.image_ids import page_image_tags
    page = _fitz_page([
        (60, 400, 540, 760),   # lower picture
        (60, 40, 300, 300),    # upper picture
        (560, 10, 590, 30),    # a logo: too small
        (60, 40, 300, 300),    # the same image drawn twice
    ])
    assert page_image_tags(page, 4) == [
        "<!-- image page=4 n=1 id=p4-i1 bbox=0.10,0.05,0.50,0.38 -->",
        "<!-- image page=4 n=2 id=p4-i2 bbox=0.10,0.50,0.90,0.95 -->",
    ]


def test_a_page_without_images_or_an_unreadable_one_gets_no_tags():
    from unittest.mock import MagicMock
    from app.converters.image_ids import page_image_tags
    assert page_image_tags(_fitz_page([]), 1) == []
    broken = MagicMock()
    broken.get_image_info.side_effect = RuntimeError("bad xref")
    assert page_image_tags(broken, 1) == []


# -- Word / PowerPoint: pictures without a page box ----------------------------------

def test_a_picture_without_a_page_gets_its_order_in_the_document():
    """docling sees no pages in a .docx: its pictures are named by their order in the
    document (``i<n>``), which is also how the crop route finds the embedded image."""
    from pathlib import Path
    from docling.document_converter import DocumentConverter

    src = Path(__file__).parent / "fixtures" / "office_two_pictures.docx"
    doc = DocumentConverter().convert(str(src)).document
    md = annotate_images(doc.export_to_markdown(), doc)
    tags = [parse_image_tag(m.group(1)) for m in IMAGE_TAG.finditer(md)]
    assert [(t["n"], t["id"]) for t in tags] == [("1", "i1"), ("2", "i2")]
    assert all(len(t["px"]) == 12 for t in tags) and tags[0]["px"] != tags[1]["px"], tags
    assert "page" not in tags[0] and "bbox" not in tags[0]


def test_a_slide_picture_keeps_its_slide_and_order():
    from pathlib import Path
    from docling.document_converter import DocumentConverter

    src = Path(__file__).parent / "fixtures" / "office_three_pictures.pptx"
    doc = DocumentConverter().convert(str(src)).document
    md = annotate_images(doc.export_to_markdown(), doc)
    ids = [parse_image_tag(m.group(1))["id"] for m in IMAGE_TAG.finditer(md)]
    assert ids == ["p1-i1", "p2-i1", "p2-i2"]


def test_a_rotated_page_names_the_box_as_shown():
    """Review 2026-12-03: get_image_info boxes are in the unrotated page, page.rect is the
    page as shown — a /Rotate 90 page's tag pointed at blank space."""
    import pymupdf as fitz
    from app.converters.image_ids import page_image_tags
    from app.pictures import crop_png, parse_bbox

    doc = fitz.open()
    page = doc.new_page(width=600, height=800)
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 40, 40), False)
    pix.clear_with(0)                                   # black
    page.insert_image(fitz.Rect(50, 50, 200, 350), pixmap=pix)
    page.set_rotation(90)
    (tag,) = page_image_tags(page, 1)
    box = parse_bbox(parse_image_tag(tag[len("<!-- image "):-len(" -->")])["bbox"])
    png = crop_png(doc.tobytes(), page=1, bbox=box, dpi=72)
    cut = fitz.Pixmap(png)
    assert cut.pixel(cut.width // 2, cut.height // 2) == (0, 0, 0), (tag, box)
