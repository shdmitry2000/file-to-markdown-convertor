"""layout_repair: a heading docling took for a picture, a table row it cut off."""
import pymupdf
import pytest
from docling_core.types.doc import (BoundingBox, CoordOrigin, DocItemLabel, DoclingDocument,
                                    ProvenanceItem, Size, TableCell, TableData)

from app.converters.layout_repair import repair
from app.converters.table_rebuild import rebuild

HEADING = (70, 58, 179, 76)


def _prov(box):
    x0, y0, x1, y1 = box
    return ProvenanceItem(page_no=1, charspan=(0, 0), bbox=BoundingBox(
        l=x0, t=842 - y0, r=x1, b=842 - y1, coord_origin=CoordOrigin.BOTTOMLEFT))


def _doc():
    doc = DoclingDocument(name="d")
    doc.add_page(page_no=1, size=Size(width=595, height=842))
    page = pymupdf.open().new_page(width=595, height=842)
    return doc, page


def _picture(doc, box, text=None):
    pic = doc.add_picture(prov=_prov(box))
    if text:
        doc.add_heading(text, prov=_prov(box), parent=pic)


def test_a_heading_taken_for_a_picture_is_text_again_in_its_place():
    doc, page = _doc()
    doc.add_text(DocItemLabel.TEXT, "Before", prov=_prov((70, 30, 200, 40)))
    _picture(doc, HEADING, "Second page")
    doc.add_text(DocItemLabel.TEXT, "After", prov=_prov((70, 90, 200, 100)))
    _picture(doc, (70, 158, 179, 176), "Third part")
    _picture(doc, (150, 300, 450, 480))
    page.insert_text((72, 72), "Second page")
    page.insert_text((72, 172), "Third part")
    repair(doc, page.parent)
    assert doc.export_to_markdown() == \
        "Before\n\n## Second page\n\nAfter\n\n## Third part\n\n<!-- image -->"


def test_a_background_around_the_heading_does_not_make_it_a_picture():
    doc, page = _doc()
    _picture(doc, HEADING, "Second page")
    page.draw_rect(page.rect, fill=(1, 1, 0.9), color=None)
    repair(doc, page.parent)
    assert doc.export_to_markdown() == "## Second page"


@pytest.mark.parametrize("draw", [
    lambda page: page.draw_line((80, 60), (120, 75)),                               # a chart
    lambda page: page.insert_image(page.rect, keep_proportion=False,
                                   pixmap=pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 9, 9))),  # a scan
])
def test_a_drawn_picture_with_a_label_stays_a_picture(draw):
    doc, page = _doc()
    _picture(doc, HEADING, "Axis label")
    draw(page)
    repair(doc, page.parent)
    assert doc.export_to_markdown() == "<!-- image -->"


COLUMNS = {0: (100, "Date"), 1: (250, "Details"), 2: (400, "Id")}


def _table(line_words, line="1 Original text 18/12/05", bottom=123):
    """A header row, and the line under it that the table's box cuts through."""
    doc, page = _doc()
    cells = []
    for c, (x, text) in COLUMNS.items():
        page.insert_text((x, 107), text, fontsize=11)
        cells.append(TableCell(text=text, start_row_offset_idx=0, end_row_offset_idx=1,
                               start_col_offset_idx=c, end_col_offset_idx=c + 1,
                               bbox=BoundingBox(l=x, t=96, r=x + 35, b=108, coord_origin=CoordOrigin.TOPLEFT)))
    doc.add_table(TableData(num_rows=1, num_cols=3, table_cells=cells), prov=_prov((98, 96, 440, bottom)))
    for x, text in line_words:
        page.insert_text((x, 125), text, fontsize=11)
    group = doc.add_list_group()
    doc.add_list_item(line, prov=_prov((98, 114, 440, 128)), parent=group)
    repair(doc, page.parent)
    rebuild(doc, page.parent)
    return doc


def _rows(doc):
    return [[c.text for c in row] for row in doc.tables[0].data.grid]


def test_a_row_cut_off_by_the_table_box_is_the_last_row_again():
    doc = _table([(100, "18/12/05"), (225, "Original text"), (400, "1")])
    assert _rows(doc) == [["Date", "Details", "Id"], ["18/12/05", "Original text", "1"]]
    assert "Original" not in doc.export_to_markdown().split("|")[-1]


def test_a_cell_the_row_does_not_have_stays_empty():
    assert _rows(_table([(100, "18/12/05"), (400, "1")]))[1] == ["18/12/05", "", "1"]


@pytest.mark.parametrize("words,bottom", [
    ([(100, "18/12/05"), (180, "between"), (400, "1")], 123),     # not under a column
    ([(100, "A sentence that runs on under the whole table, across columns")], 123),
    ([(100, "18/12/05"), (225, "Original text"), (400, "1")], 112),  # the box ends above it
])
def test_a_line_that_is_not_a_row_stays_text(words, bottom):
    doc = _table(words, bottom=bottom)
    assert len(_rows(doc)) == 1 and "Original text" in doc.export_to_markdown()


def test_the_row_put_back_survives_the_row_repair():
    # The box ends at the top of the last row, and docling joined the two rows above it:
    # table_rows lays the table out again from its box, which must hold the last row too.
    from app.converters.table_rows import repair as repair_rows
    doc, page = _doc()
    lines = [(107, "2024", "2023"), (127, "1,111", "2,222"), (147, "3,333", "4,444"), (167, "5,555", "6,666")]
    for y, *texts in lines:
        for x, text in zip((100, 250), texts):
            page.insert_text((x, y), text, fontsize=11)
    cells = [TableCell(text=text, start_row_offset_idx=r, end_row_offset_idx=r + 1, start_col_offset_idx=c,
                       end_col_offset_idx=c + 1, column_header=r == 0,
                       bbox=BoundingBox(l=x, t=t, r=x + 35, b=b, coord_origin=CoordOrigin.TOPLEFT))
             for r, (t, b, *texts) in enumerate([(96, 108, "2024", "2023"),
                                                 (116, 148, "1,111 3,333", "2,222 4,444")])
             for c, (x, text) in enumerate(zip((100, 250), texts))]
    doc.add_table(TableData(num_rows=2, num_cols=2, table_cells=cells), prov=_prov((98, 96, 290, 158)))
    doc.add_text(DocItemLabel.TEXT, "5,555 6,666", prov=_prov((98, 156, 290, 170)))
    repair(doc, page.parent)
    rebuild(doc, page.parent)
    assert repair_rows(doc.tables[0], page, 842)
    assert _rows(doc) == [["2024", "2023"], ["1,111", "2,222"], ["3,333", "4,444"], ["5,555", "6,666"]]
