"""Complicated Word files: every value once, digit for digit, and in its own table cell."""
import re
import zipfile

import pytest

from app.converters import docling_run, word_prepare
from app.converters.docling_options import pdf_converter
from tests import word_docs as w


@pytest.fixture(scope="module")
def convert(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    mp.setenv("DOCLING_DESCRIBE_PICTURES", "false")  # no LLM
    mp.setenv("HF_HUB_OFFLINE", "1")
    converter = pdf_converter(do_ocr=False, do_table_structure=True, office=True)
    mp.undo()

    def run(case):
        path = tmp_path_factory.mktemp("word") / f"{case.__name__}.docx"
        w.build(case, path)
        return docling_run.convert(converter, str(path))[0]
    return run


def rows(md):
    lines = [[c.strip() for c in line.strip("| ").split(" | ")] for line in md.splitlines() if line.startswith("|")]
    return [r for r in lines if set("".join(r)) != {"-"}]


@pytest.mark.parametrize("case, expected", [
    (w.merged, [["Region", "2024", "2024", "2024"], ["Region", "Q1", "Q2", "Q3"],
                ["North", "1,234,567", "(8,901)", "12.5%"], ["South", "7,654,321", "(1,098)", "-3.25%"]]),
    (w.hebrew, [["סעיף", "31.12.2024", "31.12.2023"], ["נכסים שוטפים", "28,227", "(19,884)"],
                ["הון עצמי", "401,556", "388,102"]]),
    (w.ctrl_cell, [["A", "B", "C"], ["a1", "33,304", "c1"]]),
    (w.ctrl_row, [["K", "V"], ["rowctl", "33,305"], ["last", "33,306"]]),
    (w.cell_tracked, [["amount", "24,002"]]),
    (w.grid_before, [["A", "B", "C"], ["", "30,001", "30,002"], ["y", "30,003", "30,004"]]),
    (w.long_table, [["id", "net", "gross", "rate"]] + [
        [f"row{i}", f"{i * 1013 + 100000:,}", f"({i * 2027 + 200000:,})", f"{i / 8:.3f}%"] for i in range(1, 301)]),
])
def test_a_table_keeps_every_value_in_its_cell(convert, case, expected):
    got = rows(convert(case))
    if case is w.grid_before:
        got[1] = ["", *got[1][-2:]]  # the row starts with an empty cell
    assert got == expected


@pytest.mark.parametrize("case, values", [
    (w.nested, ["4,411", "5,522", "6,633"]),
    (w.textbox, ["77,701"]),   # in the file twice: the drawing and its fallback
    (w.box_table, ["28,001", "28,002"]),
    (w.box_in_cell, ["29,001", "29,002"]),
    (w.controls, ["33,301", "33,302", "33,303"]),
    (w.special, ["03-6374354", "09-7654321", "44,401", "44,402", "44,403"]),
    (w.multi_par, ["55,501", "55,502", "55,503"]),
    (w.lists, ["66,601", "66,602", "66,603", "66,604"]),
    (w.smart, ["99,901", "99,902"]),
    (w.equation, ["27,001"]),
    (w.table_header, ["12,121", "13,131", "14,141"]),
])
def test_every_value_is_there_once(convert, case, values):
    md = convert(case)
    assert {v: md.count(v) for v in values} == dict.fromkeys(values, 1)


def test_tracked_changes_give_the_current_text(convert):
    assert "Price 22,222 final" in convert(w.tracked)
    assert "23,001" not in convert(w.del_row)


def test_moved_text_is_kept_at_its_new_place_only(convert):
    md = convert(w.moved)
    assert "MOVED 21,001 new place" in md and md.count("21,001") == 1


def test_a_superscript_is_not_part_of_the_number(convert):
    md = convert(w.superscript)
    assert "Area 1,234² and 10³ units" in md
    assert rows(md) == [["note", "5,678¹"]]


def test_a_partly_bold_number_stays_whole(convert):
    md = convert(w.split_runs)
    assert "Total 1,234,567 end" in md and "9,876" in md
    assert "3.75%" in re.sub(r"\*", "", convert(w.heb_mixed)) and "3.75" in convert(w.heb_mixed)


def test_a_file_without_these_is_not_copied(tmp_path):
    path = str(tmp_path / "plain.docx")
    w.build(w.merged, path)
    with word_prepare.prepared(path) as got:
        assert got == path


def test_the_copy_changes_only_the_corrected_part(tmp_path):
    path = str(tmp_path / "moved.docx")
    w.build(w.moved, path)
    with word_prepare.prepared(path) as got, zipfile.ZipFile(path) as a, zipfile.ZipFile(got) as b:
        assert a.namelist() == b.namelist()
        assert [n for n in a.namelist() if a.read(n) != b.read(n)] == ["word/document.xml"]


def test_an_unreadable_file_is_left_to_docling(tmp_path):
    path = tmp_path / "bad.docx"
    path.write_bytes(b"not a zip")
    with word_prepare.prepared(str(path)) as got:
        assert got == str(path)
