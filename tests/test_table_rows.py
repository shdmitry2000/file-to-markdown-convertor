"""A docling table with wrong rows is laid out again from the page's printed lines."""
from types import SimpleNamespace

import pymupdf
from docling_core.types.doc import BoundingBox, CoordOrigin, TableCell, TableData

from app.converters.table_rows import _in_reading_order, _items, repair

X = [60, 160, 260, 360]  # where each column is printed
HEAD = ["Total", "Land", "Cars", "Item"]
ROWS = [["1,215,462", "58,181", "65,507", "Balance 2024"],
        ["110,576", "10,871", "7,659", "Yearly cost"],
        ["(88,696)", "-", "(32,537)", "Sold"],
        ["1,425,810", "73,016", "73,614", "Balance 2025"]]


def _page(rows=ROWS, head=HEAD, extra=()):
    page = pymupdf.open().new_page()
    for r, row in enumerate([head, *rows]):
        for x, text in zip(X, row):
            page.insert_text((x, 100 + 14 * r), text, fontsize=9)
    for x, y, text in extra:
        page.insert_text((x, y), text, fontsize=9)
    return page


def _table(rows, head=HEAD):
    """What docling made: ``rows`` as cells, each column's box where it is printed."""
    def box(r, c):
        return BoundingBox(l=X[c] - 3, t=90 + 14 * r, r=X[c] + 60, b=103 + 14 * r, coord_origin=CoordOrigin.TOPLEFT)
    cells = [TableCell(text=text, start_row_offset_idx=r, end_row_offset_idx=r + 1, start_col_offset_idx=c,
                       end_col_offset_idx=c + 1, column_header=r == 0, bbox=box(r, c))
             for r, row in enumerate([head, *rows]) for c, text in enumerate(row)]
    area = BoundingBox(l=50, t=88, r=440, b=170, coord_origin=CoordOrigin.TOPLEFT)
    return SimpleNamespace(data=TableData(num_rows=len(rows) + 1, num_cols=4, table_cells=cells),
                           prov=[SimpleNamespace(bbox=area)])


def _rows(table):
    grid = [[""] * table.data.num_cols for _ in range(table.data.num_rows)]
    for c in table.data.table_cells:
        grid[c.start_row_offset_idx][c.start_col_offset_idx] = c.text
    return grid


BROKEN = [["1,215,462", "10 871", "7,659", "Balance"],  # two printed lines in one row
          ["", "", "", "2024 Yearly cost"],
          ["(88,696)", "-", "(32,537)", "Sold"],
          ["1,425,810", "73,016", "73,614", "Balance 2025"]]


def test_two_lines_in_one_row_are_taken_apart():
    table = _table(BROKEN)
    assert repair(table, _page(), 842)
    assert _rows(table) == [HEAD, *ROWS]


def test_two_numbers_in_one_cell_are_taken_apart():
    table = _table([["1,215,462 110,576", "58,181 10,871", "65,507 7,659", "Balance 2024 Yearly cost"], *ROWS[2:]])
    assert repair(table, _page(), 842)
    assert _rows(table) == [HEAD, *ROWS]


def test_a_table_that_passes_is_left_alone():
    table = _table(ROWS)
    before = table.data
    assert not repair(table, _page(), 842) and table.data is before


def test_a_repair_that_would_not_pass_is_not_used():
    # 99,999 is printed next to 58,181, in the same column: no layout with one number a cell
    table = _table(BROKEN)
    before = table.data
    assert not repair(table, _page(extra=[(200, 114, "99,999")]), 842) and table.data is before


def test_a_line_above_the_rows_that_no_heading_holds_stops_the_repair():
    table = _table(BROKEN, head=["Total", "Land", "", "Item"])
    before = table.data
    assert not repair(table, _page(), 842) and table.data is before


def test_reading_order():
    hebrew = [(700, 730, "יתרה"), (680, 698, "ליום"), (670, 678, "31"), (640, 668, "בדצמבר"), (615, 638, "2024")]
    assert _in_reading_order(hebrew) == "יתרה ליום 31 בדצמבר 2024"
    assert _in_reading_order([(100, 130, "תקן"), (60, 80, "IFRS"), (82, 95, "16")]) == "תקן IFRS 16"
    assert _in_reading_order([(82, 95, "16"), (60, 80, "IFRS")]) == "IFRS 16"


def test_pieces_that_touch_are_one_word():
    assert _in_reading_order([(86, 91, "ש"), (81, 86, '"'), (76, 81, "ח"), (94, 111, "אלפי")]) == 'אלפי ש"ח'
    assert _in_reading_order([(516, 539, "הפסד"), (511, 514, "("), (493, 511, "רווח"), (490, 493, ")"),
                              (456, 488, "משערוך"), (453, 456, ","), (440, 451, "נטו")]) == "הפסד (רווח) משערוך, נטו"
    assert _in_reading_order([(100, 120, "ליום"), (90, 100, "31")]) == "ליום 31"  # a number stays a word
    assert _in_reading_order([(100, 120, "ריבית"), (92, 98, "%"), (84, 92, "5")]) == "ריבית 5%"
    assert _in_reading_order([(92, 98, "%"), (76, 92, "4.95")]) == "4.95%"


def test_the_brackets_of_a_number_are_not_left_beside_it():
    # Hebrew PDFs store ')', '88,696' and '(' as three pieces; digits here are wider than estimated
    words = [(71, 0, 74, 10, ")"), (74, 0, 101, 10, "88,696"), (101, 0, 105, 10, "("), (150, 0, 154, 10, "-")]
    page = SimpleNamespace(get_text=lambda _kind: words)
    assert _items(page, [(")88,696(", 88, 5)], (0, 0, 200, 20)) == [(5, 71, 105, "(88,696)"), (5, 150, 154, "-")]
