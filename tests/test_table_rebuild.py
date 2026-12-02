"""Table cells re-read from the PDF, and the verbatim number check."""
import pymupdf

from app.converters.number_check import digit_groups, not_verbatim
from app.converters.table_rebuild import _overlap, _unmirror

RUNS = [("53,720", 181.85, 431), ("2014", 300.0, 100)]


def test_a_number_cut_by_the_cell_edge_goes_to_the_cell_holding_most_of_it():
    left, right = pymupdf.Rect(150, 420, 183, 440), pymupdf.Rect(183, 420, 230, 440)
    assert _overlap(left, RUNS[0]) > 0.5 > _overlap(right, RUNS[0])


def test_a_run_on_another_line_is_not_in_the_cell():
    assert _overlap(pymupdf.Rect(150, 300, 230, 320), RUNS[0]) == 0.0


def test_mirrored_parentheses():
    assert _unmirror(")28,227(") == "(28,227)" and _unmirror("28,227") == "28,227"


def test_numbers_must_be_the_pages_own():
    assert not_verbatim("| 53,720 | התשע\"ד-2014 |", RUNS) == []
    assert not_verbatim("| 53 720 |", RUNS) == ["53", "720"]         # split at a cell edge
    assert not_verbatim("התשע\"ד - 4 201", RUNS) == ["201"]          # reversed digit group


def test_image_markers_are_not_numbers_on_the_page():
    assert not_verbatim("<!-- image page=1 n=1 id=p1-i1 bbox=0.15,0.02,0.28,0.05 -->\n| 53,720 |", RUNS) == []


def test_digit_groups_split_dates_ranges_and_lists():
    assert digit_groups("02/2025 101-103 3038,3037 1,234,567 (1,234.5)") == \
        ["02", "2025", "101", "103", "3038", "3037", "1234567", "12345"]
