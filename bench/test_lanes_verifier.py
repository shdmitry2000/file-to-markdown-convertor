"""verify_page: digit grounding and table math."""
from bench.lanes.models import FinancialTable, PageExtraction, TableRow
from bench.lanes.verifier import reference_from_text, verify_page

RAW = 'הכנסות 1,234 הוצאות (567) סה"כ 667 לשנת 2024 ' + "x" * 50


def _page(numbers, rows=()):
    return PageExtraction(markdown_content="", extracted_numbers=list(numbers),
                          tables=[FinancialTable(headers=["2024"], rows=list(rows))] if rows else [])


def test_numbers_on_the_page_pass():
    assert verify_page(_page(["1,234", "(567)", "667", "2024"]), RAW) == []


def test_a_changed_digit_is_caught():
    assert verify_page(_page(["1,284"]), RAW) == ["number not on page: 1,284"]


def test_short_text_layer_skips_grounding():
    assert verify_page(_page(["999"]), "scanned") == []


def test_glyph_reference_wins_over_raw_text():
    # pdfium returns the digit groups of a Hebrew-page number right-to-left: "394,91"
    assert verify_page(_page(["91,394"]), "394,91 " + "x" * 60) == ["number not on page: 91,394"]
    assert verify_page(_page(["91,394"]), "394,91 " + "x" * 60, reference={"91394"}) == []


def test_table_total_within_tolerance():
    rows = [TableRow(label="a", cells=["1,000"], values=[1000.0]),
            TableRow(label="b", cells=["(250)"], values=[-250.0]),
            TableRow(label='סה"כ', cells=["751"], values=[751.0], is_total=True)]
    assert verify_page(_page([], rows), "") == []


def test_table_total_off_is_caught():
    rows = [TableRow(label="a", cells=["1,000"], values=[1000.0]),
            TableRow(label="b", cells=["250"], values=[250.0]),
            TableRow(label='סה"כ', cells=["1,350"], values=[1350.0], is_total=True)]
    [error] = verify_page(_page([], rows), "")
    assert "sum 1,250.00 != total 1,350.00" in error


def test_reference_drops_separators():
    assert reference_from_text("1,234.5 and (67)") == {"12345", "67"}


def test_dates_ranges_and_lists_are_separate_numbers():
    raw = "בתוקף 02/2025 סעיפים 101-103 ו-3038,3037 סך 1,234,567 " + "x" * 50
    assert verify_page(_page(["02/2025", "101-103", "3037,", "3038", "1,234,567"]), raw) == []
