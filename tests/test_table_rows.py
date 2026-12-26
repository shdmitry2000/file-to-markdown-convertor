"""A docling table with wrong rows is laid out again from the page's printed lines."""
from types import SimpleNamespace

import pymupdf
from docling_core.types.doc import BoundingBox, CoordOrigin, TableCell, TableData

from app.converters.table_rows import _in_reading_order, _items, _join_wrapped_labels, _lines, _row, _torn, repair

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


def test_a_percentage_is_not_doubled():
    # Strauss Q1 2024 page 37: '11.2%' is one word of the page, its number another: '11.2%11.2'
    page = SimpleNamespace(get_text=lambda _kind: [(263, 0, 288, 10, "11.2%"), (263, 30, 288, 40, "(0.8%)")])
    items = _items(page, [("11.2", 272, 5), ("(0.8", 270, 35), (")", 286, 35)], (200, 0, 300, 50))
    assert [_row(line, [(260, 290)]) for _y, line in _lines(items)] == [["11.2%"], ["(0.8%)"]]


def test_a_labels_bracket_stored_with_a_far_number_is_kept():
    # Hapoalim Q1 2026 page 149: the ')' of '(loss)' and '356', 60 pt apart, are one word
    words = [(509, 0, 512, 10, "("), (489, 0, 509, 10, "הפסד"), (424, 0, 489, 10, ")356")]
    items = _items(SimpleNamespace(get_text=lambda _kind: words), [("356", 430, 5), (")", 488, 5), ("(", 511, 5)],
                   (400, 0, 540, 20))
    assert sorted(i[3] for i in items) == ["(", ")", "356", "הפסד"]


def test_a_number_printed_close_to_its_label_stays_in_its_column():
    # Hapoalim Q1 2026 page 176: 6,865 stands 4 pt from its label
    columns = [(350, 372), (400, 425), (429, 533)]
    line = [(358, 371, "954"), (406, 425, "6,865"), (429, 450, "נגזרים"), (452, 481, "מכשירים")]
    assert _row(line, columns) == ["954", "6,865", "מכשירים נגזרים"]
    assert _row([(429, 450, "2024"), (452, 481, "ליום")], columns) == ["", "", "ליום 2024"]


def test_a_cell_over_several_lines_is_not_torn_from_its_numbers():
    # Strauss Q1 2024 page 37, an explanation column; Amram 2024 page 84, numbers at half height of a label
    assert _torn([["2,539", "", "Assets"], ["", "rose with sales", ""]], [100, 112], 11)
    assert _torn([["", "Beit Shemesh"], ["40,718", ""], ["", "site 73146"]], [100, 106, 112], 11)
    assert _torn([["rose in 2,024 sites", "Risk"], ["and fell", ""]], [100, 112], 11)  # Amram 2024 page 89: only text
    assert not _torn([["not audited", ""], ["2,539", "Assets"], ["", "Long-term"], ["517", "loans"], ["8,170", ""]],
                     [90, 100, 112, 124, 136], 11)


def test_a_heading_cell_docling_did_not_mark_is_kept():
    table = _table(BROKEN)
    table.data.table_cells[1].column_header = False
    assert repair(table, _page(), 842)
    assert _rows(table) == [HEAD, *ROWS]


def _joined_labels(labels, numbers, ys, rules=(), bold=(), more=()):
    """The label column after _join_wrapped_labels, for lines drawn at ``ys``."""
    page = pymupdf.open().new_page()
    for i, (y, label, number) in enumerate(zip(ys, labels, numbers)):
        page.insert_text((200, y), label, fontsize=9, fontname="hebo" if i in bold else "helv")
        page.insert_text((60, y), number, fontsize=9)
    for y in rules:
        page.draw_line((50, y), (400, y), width=0.5)
    words = page.get_text("words")
    centres = [next((w[1] + w[3]) / 2 for w in words if abs(w[3] - y) < 5) for y in ys]
    rows = _join_wrapped_labels([[n, label] for n, label in zip(numbers, labels)], centres, page, (50, 80, 420, 400), 12)
    return [r[1] for r in rows], [r[0] for r in rows]


def test_a_label_on_two_lines_is_one_row():
    # Tempo: headings are bold; the numbers stand on the label's last line
    assert _joined_labels(["Current liabilities", "Overdraft and short-term loans", "from banks", "Suppliers"],
                          ["", "", "471,754", "286,483"], [100, 112, 124, 136], bold=[0]) == (
        ["Current liabilities", "Overdraft and short-term loans from banks", "Suppliers"], ["", "471,754", "286,483"])
    # Hapoalim: a rule between the rows, none inside a label
    assert _joined_labels(["Income", "Costs of", "credit losses", "Fees", "Total"], ["1,099", "", "2,262", "1,090", "5,690"],
                          [100, 114, 126, 140, 154], rules=[104, 130, 144])[0] == ["Income", "Costs of credit losses", "Fees", "Total"]


def test_a_heading_is_not_joined_to_the_row_below_it():
    apart = lambda labels, numbers, ys, **kw: _joined_labels(labels, numbers, ys, **kw)[0] == labels
    assert apart(["Liabilities", "Suppliers"], ["", "286,483"], [100, 112], bold=[0])      # bold
    assert apart(["Adjustments:", "Depreciation"], ["", "78,336"], [100, 112], bold=[])    # ends with ':'
    assert apart(["Equity", "Share capital", "Total"], ["", "1,099", "5,690"], [100, 124, 136], bold=[2])  # a gap
    assert apart(["Assets", "Cash", "Securities"], ["", "90,552", "133,277"], [100, 114, 128], rules=[104, 118])
    assert apart(["Assets", "Cash and cash equivalents"], ["", "90,552"], [100, 112])      # nothing tells: it had room
    assert apart(["Share capital", "Premium", "Total"], ["-", "1,364", "5,690"], [100, 112, 124], bold=[2])  # a value: '-'


def test_a_section_title_marked_as_heading_is_a_body_row():
    # Tempo 2025 page 76: docling marked "Equity", 20 rows down; every row above it was kept as docling's
    table = _table([["1,215,462", "58,181", "65,507", "l Balance 2024"], *BROKEN[1:]])
    next(c for c in table.data.table_cells if c.start_row_offset_idx == 3).column_header = True
    assert repair(table, _page(), 842)
    assert _rows(table) == [HEAD, *ROWS]


def test_a_second_table_under_the_first_keeps_its_own_heading():
    # Hapoalim Q1 2026 page 55: two dates under each other, the heading printed again for the second
    table = _table([*ROWS, HEAD, *BROKEN])
    for c in table.data.table_cells:
        c.column_header = c.start_row_offset_idx in (0, 5)
    table.prov[0].bbox.b = 240
    assert repair(table, _page([*ROWS, HEAD, *ROWS]), 842)
    assert _rows(table) == [HEAD, *ROWS, HEAD, *ROWS]
