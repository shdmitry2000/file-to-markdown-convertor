"""Table cells re-read from the PDF, and the verbatim number check."""
import pymupdf

import pytest

from app.converters.number_check import digit_groups, not_verbatim, numeric_runs
from app.converters.table_rebuild import _JOINERS, _overlap, _unmirror, cell_text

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


CELL = pymupdf.Rect(50, 80, 400, 110)


@pytest.mark.parametrize("text", ["12/95", "1/8/78", "16/12/01", "9/12/2004", "18:30", "03-6374354", "2021-01-034549"])
def test_a_date_time_or_phone_in_a_cell_stays_whole(text):
    """Was '12 95 /', '1 8 78 //': the separators were not part of the number."""
    page = pymupdf.open().new_page()
    page.insert_text((60, 100), text)
    assert cell_text(page, CELL, numeric_runs(page, _JOINERS)) == text


def test_a_separator_at_the_end_of_a_number_is_not_part_of_it():
    page = pymupdf.open().new_page()
    page.insert_text((60, 100), "-5/")
    assert [r[0] for r in numeric_runs(page, _JOINERS)] == ["5"]
    page = pymupdf.open().new_page()
    page.insert_text((60, 100), "-")
    assert numeric_runs(page, _JOINERS) == []


class TextLayer:
    """A page whose text layer says ``text``; the runs say what is printed."""

    def __init__(self, text):
        self.text = text

    def get_text(self, *_args, **_kwargs):
        return self.text


def runs(*texts):
    return [(t, 80 + 60 * i, 95) for i, t in enumerate(texts)]


def test_numbers_keep_their_place_in_the_sentence():
    """Was 'ליום 2023 30 ביוני': all the numbers were put where the first one stood."""
    assert cell_text(TextLayer("ליום30 ביוני2023"), CELL, runs("2023", "30")) == "ליום 30 ביוני 2023"


def test_a_date_the_text_layer_stores_reversed_is_read_as_printed():
    assert cell_text(TextLayer("בנקאי תקין 95/12"), CELL, runs("12/95")) == "בנקאי תקין 12/95"


def test_a_stray_comma_from_the_next_cell_is_dropped():
    assert cell_text(TextLayer(", 624,954"), CELL, runs("624,954")) == "624,954"
