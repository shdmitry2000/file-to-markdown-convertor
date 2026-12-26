"""Rows of a docling table rebuilt from the lines printed on the page.

On a dense table TableFormer may draw a row boundary through a line: the numbers of two
printed lines end up in one row, others are cut or lost (Tempo 2025, page 97: the balance
of 31 December 2024 stood in the row of the 2025 depreciation, six numbers were gone). Its
columns and headings are still right, and the page knows where every line is.

So a table that fails the checks is laid out again: docling's columns and heading rows
stay, and every printed line below them becomes one row. The new table is used only when
it passes every check the old one failed; otherwise the table stays as docling made it,
and the caller's warning names its numbers.
"""
from __future__ import annotations

import re
from collections import Counter
from statistics import median

from .number_check import not_verbatim, numbers, numeric_runs
from .table_check import misplaced
from .table_rebuild import _GLYPH_W, _JOINERS, _unmirror

_LINE = 3.0  # pt: centres this close are one printed line (lines are 8+ pt apart)
_SPACE = 6.0  # pt: a wider gap between words starts another cell's text
_TOUCH = 1.0  # pt: pieces this close are one word ('ש', '"', 'ח'); a space is 2+ pt
_LETTER = re.compile(r"[^\W\d_]")
_HEBREW = re.compile(r"[א-ת]")
_NUMBER_WORD = re.compile(r"%?[\d,.()/:-]*\d[\d,.()/:-]*%?[()]?")


def _joined(words: list[tuple[float, float, str]]) -> str:
    """Words in reading order as text: a space between them, none between pieces that
    touch on the page — but a number never runs into a Hebrew word."""
    text = ""
    for prev, (x0, x1, word) in zip([None, *words], words):
        if prev:
            apart = max(prev[0] - x1, x0 - prev[1]) > _TOUCH
            glued = {bool(_HEBREW.search(prev[2])), bool(_HEBREW.search(word))} == {True, False} and (
                re.search(r"\d", prev[2] + word))
            text += " " if apart or glued else ""
        text += word
    return text


def _in_reading_order(words: list[tuple[float, float, str]]) -> str:
    """Words of one line, (x0, x1, text), as they are read: right to left when there is
    Hebrew, with a Latin phrase or a percentage inside it ('IFRS 16', '5%') still left to
    right."""
    words = sorted(words)
    if not any(_HEBREW.search(w[2]) for w in words):
        return _joined(words)
    out: list = []
    group: list = []

    def close():
        out.extend(group[::-1] if any(_LETTER.search(w[2]) or "%" in w[2] for w in group) else group)
        group.clear()

    for word in reversed(words):
        if _HEBREW.search(word[2]):
            close()
            out.append(word)
        else:
            group.append(word)
    close()
    return _joined(out)


def _lines(items: list[tuple[float, float, float, str]]) -> list[tuple[float, list[tuple[float, float, str]]]]:
    """(y, x0, x1, text) items as printed lines with their y, top to bottom."""
    lines, top = [], None
    for y, x0, x1, text in sorted(items):
        if top is None or y - top > _LINE:
            lines.append((y, []))
            top = y
        lines[-1][1].append((x0, x1, text))
    return lines


def _row(line: list[tuple[float, float, str]], columns: list[tuple[float, float]]) -> list[str]:
    """One printed line as the table's cells."""
    segments: list[list] = []
    for word in sorted(line):
        if segments and word[0] - segments[-1][-1][1] <= _SPACE:
            segments[-1].append(word)
        else:
            segments.append([word])
    cells: list[list] = [[] for _ in columns]

    def overlap(part, c):
        return min(max(w[1] for w in part), columns[c][1]) - max(part[0][0], columns[c][0])

    def column(part):
        return max(range(len(columns)), key=lambda c: overlap(part, c))

    for seg in segments:
        # A label keeps its words together; numbers go to their columns one by one.
        if any(_LETTER.search(w[2]) for w in seg):
            parts, seg = [], list(seg)
            for end in (0, -1):  # but a number printed close to it, in a column of its own, is not a part of it
                if (_NUMBER_WORD.fullmatch(seg[end][2]) and overlap(seg[end:][:1], own := column(seg[end:][:1])) > 0
                        and own != column(rest := seg[1:] if end == 0 else seg[:-1]) and overlap(rest, own) <= 0):
                    parts.append([seg[end]])
                    seg = rest
            parts.append(seg)
        else:
            parts = [[w] for w in seg]
        for part in parts:
            cells[column(part)].extend(part)
    return [_in_reading_order(c) for c in cells]


def _items(page, runs, box) -> list[tuple[float, float, float, str]]:
    """The words and numbers printed inside ``box`` (x0, y0, x1, y1), as (y, x0, x1, text)."""
    x0, y0, x1, y1 = box
    words = [((w[1] + w[3]) / 2, w[0], w[2], w[4]) for w in page.get_text("words")]
    words = [w for w in words if y0 <= w[0] <= y1 and x0 <= (w[1] + w[2]) / 2 <= x1]
    mixed = [w for w in words if _LETTER.search(w[3]) and re.search(r"\d", w[3])]  # 'EM992871'
    out, used = [], set()
    for text, x, y in runs:  # a label's bracket, stored as one piece with a number far from it (')356')
        if text in "()" and y0 <= y <= y1 and x0 <= x <= x1 and any(
                w[1] <= x <= w[2] and abs(w[0] - y) <= _LINE and re.search(r"\d", w[3])
                and _NUMBER_WORD.fullmatch(w[3]) for w in words):
            out.append((y, x - _GLYPH_W / 2, x + _GLYPH_W / 2, text))
    for text, x, y in runs:
        if (not (y0 <= y <= y1 and x0 <= x <= x1 and re.search(r"\d", text))
                or any(w[1] <= x <= w[2] and abs(w[0] - y) <= _LINE for w in mixed)):
            continue
        # The number comes from its glyphs; the text layer's pieces of it only say how wide it is.
        half = len(text) * _GLYPH_W / 2
        near = [i for i, w in enumerate(words) if abs(w[0] - y) <= _LINE and (_NUMBER_WORD.fullmatch(w[3]) or w[3] in text)]
        parts = [i for i in near if x - half <= (words[i][1] + words[i][2]) / 2 <= x + half]
        while parts:  # its brackets may lie just outside that estimate
            a, b = min(words[i][1] for i in parts), max(words[i][2] for i in parts)
            more = [i for i in near if i not in parts and words[i][1] - b <= _TOUCH and a - words[i][2] <= _TOUCH]
            if not more:
                break
            parts += more
        used.update(parts)
        text = _unmirror(text)
        if any(words[i][3].strip("()") != "%" and "%" in words[i][3] for i in parts):  # '11.2%' is one word
            text = text[:-1] + "%)" if text.endswith(")") else text + "%"
        out.append((y, a, b, text) if parts else (y, x - half, x + half, text))
    for i, (y, a, b, text) in enumerate(words):
        if i in used or _NUMBER_WORD.fullmatch(text):
            continue
        if text == ")(":  # the brackets around a word, stored as one piece across it
            out += [(y, a, a + _GLYPH_W, ")"), (y, b - _GLYPH_W, b, "(")]
        else:
            out.append((y, a, b, text))
    return out


def _markdown(rows: list[list[str]]) -> str:
    return "\n".join("| " + " | ".join(r) + " |" for r in rows)


def _passes(rows: list[list[str]], runs) -> bool:
    """Every number of the table's area is there, whole, once, in its row and column."""
    md = _markdown(rows)
    return (numbers(md) == numbers("\n".join(r[0] for r in runs))
            and not misplaced(md, runs)[1] and not not_verbatim(md, runs)
            and not any(numbers(c).total() > 1 and not _LETTER.search(c) for r in rows for c in r))


def _characters(items) -> Counter:
    return Counter(c for text in items for c in text if c.isalnum() or c in "%()")


def _valued(row: list[str]) -> bool:
    return any(numbers(c) and not _LETTER.search(c) for c in row)


def _label_column(rows: list[list[str]]) -> int:
    """The column with the most text beside numbers, then the most text at all."""
    return max(range(len(rows[0])), key=lambda c: (
        sum(_valued(r) and bool(_LETTER.search(r[c])) for r in rows), sum(bool(_LETTER.search(r[c])) for r in rows)))


def _torn(rows: list[list[str]], ys: list[float], height: float) -> bool:
    """One row per line tears a cell that runs over several lines away from its numbers:
    a column besides the labels has lines of text of its own below the first numbers, or
    numbers stand without a label at half height of label lines (``height``: a line's)."""
    valued = [_valued(r) for r in rows]
    first = valued.index(True) if True in valued else len(rows)
    rows, ys, valued = rows[first:], ys[first:], valued[first:]
    if not rows:
        return True  # a table of text: its cells run over several lines
    label = _label_column(rows)
    text_only = [not v and any(_LETTER.search(c) for c in r) for v, r in zip(valued, rows)]
    if any(alone and any(_LETTER.search(c) for n, c in enumerate(r) if n != label)
           for alone, r in zip(text_only, rows)):
        return True
    return any(not r[label] and text_only[k] and abs(ys[k] - ys[i]) < 0.8 * height
               for i, r in enumerate(rows) for k in (i - 1, i + 1) if 0 <= k < len(rows))


def _join_wrapped_labels(rows: list[list[str]], ys: list[float], page, area, height: float) -> list[list[str]]:
    """Rows with a label printed on several lines made one: its first lines stand alone,
    the numbers on the last. A section heading looks the same, so two lines are joined only
    with no rule and no gap between them, in one typeface, the first without a ':'. Where
    the table neither rules its rows nor has a second typeface, the next word must also not
    have fitted on the first line. In doubt they stay two rows."""
    label = _label_column(rows)
    alone = [bool(_LETTER.search(r[label])) and not any(c for n, c in enumerate(r) if n != label) for r in rows]
    if not any(alone):
        return rows
    x0, y0, x1, y1 = area
    # The label column's words, right of (or left of) every number that stands by itself.
    words = [((w[1] + w[3]) / 2, w[0], w[2], w[4]) for w in page.get_text("words")
             if y0 <= (w[1] + w[3]) / 2 <= y1 and x0 <= (w[0] + w[2]) / 2 <= x1 and _LETTER.search(w[4])]
    line = [sorted((a, b, t) for y, a, b, t in words if abs(y - at) <= _LINE and t in r[label].replace("(", " ").replace(")", " "))
            for at, r in zip(ys, rows)]
    width = [ln[-1][1] - ln[0][0] if ln else 0 for ln in line]
    rules = [d["rect"].y0 for d in page.get_drawings() if d["rect"].height < 2 and d["rect"].width > 15]
    faces: list[set] = [set() for _ in rows]
    for block in page.get_text("dict")["blocks"]:
        for ln in block.get("lines", []):
            for span in ln["spans"]:
                y, x = (span["bbox"][1] + span["bbox"][3]) / 2, (span["bbox"][0] + span["bbox"][2]) / 2
                for i, at in enumerate(ys):
                    if abs(y - at) <= _LINE and line[i] and line[i][0][0] <= x <= line[i][-1][1] and _LETTER.search(span["text"]):
                        faces[i].add((span["font"], round(span["size"])))

    def ruled(i):  # a rule between lines i and i + 1
        return any(ys[i] < y < ys[i + 1] for y in rules)

    def full(i):  # the first word of line i + 1 had no room on line i
        if not line[i] or not line[i + 1]:
            return False
        word = line[i + 1][-1 if _HEBREW.search(rows[i + 1][label]) else 0]
        return width[i] + word[1] - word[0] + 2 > max(width)

    valued = [i for i in range(len(rows) - 1) if _valued(rows[i]) and _valued(rows[i + 1])]
    told_apart = (len(valued) > 2 and all(map(ruled, valued))) or len({f for fs in faces for f in fs}) > 1
    out, open_label = [], ""
    for i, row in enumerate(rows):
        row = [f"{open_label} {c}".strip() if n == label else c for n, c in enumerate(row)]
        open_label = ""
        if (alone[i] and i + 1 < len(rows) and _LETTER.search(rows[i + 1][label]) and not ruled(i)
                and ys[i + 1] - ys[i] <= 1.4 * height and not rows[i][label].endswith(":")
                and faces[i] and faces[i] == faces[i + 1] and (told_apart or full(i))
                # not the end of the label above it, whose numbers stand on its first line
                and not (i and _valued(rows[i - 1]) and not ruled(i - 1) and full(i - 1)
                         and faces[i - 1] == faces[i])):
            open_label = row[label]
            continue
        out.append(row)
    return out


def repair(table, page, page_height: float) -> bool:
    """Lay ``table`` (a docling TableItem) out again when it fails the checks; True when
    it was replaced."""
    marked = sorted((c.start_row_offset_idx, c.start_row_offset_idx + c.row_span)
                    for c in table.data.table_cells if c.column_header)
    n_heads = marked[0][1] if marked else 0
    for start, end in marked:
        if start <= n_heads:
            n_heads = max(n_heads, end)
    # A heading row further down is mostly a section title, laid out again like any row. Where
    # it is a second table's heading, the rows down to it stay as docling made them.
    return _repair(table, page, page_height, n_heads) or (
        bool(marked) and marked[-1][1] > n_heads and _repair(table, page, page_height, marked[-1][1]))


def _repair(table, page, page_height: float, n_heads: int) -> bool:
    """``repair`` with the first ``n_heads`` rows kept."""
    from docling_core.types.doc import CoordOrigin, TableCell, TableData

    def rect(b):
        b = b if b.coord_origin == CoordOrigin.TOPLEFT else b.to_top_left_origin(page_height)
        return b.l, b.t, b.r, b.b

    data = table.data
    # A cell of a heading row that docling did not mark is a heading too.
    heads = [c for c in data.table_cells if c.start_row_offset_idx < n_heads]
    body = [c for c in data.table_cells if c.start_row_offset_idx >= n_heads]
    x0, y0, x1, y1 = rect(table.prov[0].bbox)
    area = (x0 - _LINE, y0 - _LINE, x1 + _LINE, y1 + _LINE)
    inside = [r for r in numeric_runs(page) if area[0] <= r[1] <= area[2] and area[1] <= r[2] <= area[3]]
    old = [[""] * data.num_cols for _ in range(data.num_rows)]
    for c in data.table_cells:
        old[c.start_row_offset_idx][c.start_col_offset_idx] = c.text
    if not numbers("\n".join(r[0] for r in inside)) or _passes(old, inside):
        return False
    boxes = [[rect(c.bbox) for c in body if c.bbox and c.col_span == 1 and c.start_col_offset_idx == n]
             for n in range(data.num_cols)]
    if not heads or any(c.bbox is None for c in heads) or not all(boxes):
        return False
    columns = [(median(b[0] for b in col), median(b[2] for b in col)) for col in boxes]
    top = max(rect(c.bbox)[3] for c in heads)
    runs = numeric_runs(page, _JOINERS)
    heading = " ".join(c.text for c in heads)
    if any(w not in heading for _y, _x0, _x1, text in _items(page, runs, (area[0], y0, area[2], top))
           for w in re.findall(r"\w+", text)):
        return False  # a line above the first row that no heading cell holds would be lost
    lines = _lines(_items(page, runs, (area[0], top, area[2], area[3])))
    rows = [_row(line, columns) for _y, line in lines]
    if not rows or not _passes(old[:n_heads] + rows, inside):
        return False
    printed = [w for w in page.get_text("words") if area[0] <= (w[0] + w[2]) / 2 <= area[2]
               and top <= (w[1] + w[3]) / 2 <= area[3]]
    ys, height = [y for y, _line in lines], median(w[3] - w[1] for w in printed)
    if _torn(rows, ys, height):
        return False
    if _characters(w[4] for w in printed) != _characters(c for row in rows for c in row):
        return False  # something of the page is lost or there twice
    rows = _join_wrapped_labels(rows, ys, page, (area[0], top, area[2], area[3]), height)
    table.data = TableData(num_rows=n_heads + len(rows), num_cols=data.num_cols, table_cells=heads + [
        TableCell(text=text, start_row_offset_idx=n_heads + r, end_row_offset_idx=n_heads + r + 1,
                  start_col_offset_idx=c, end_col_offset_idx=c + 1)
        for r, row in enumerate(rows) for c, text in enumerate(row)])
    return True
