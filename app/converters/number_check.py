"""
Number check for VLM-transcribed pages: every number the VLM writes must be on the page.

Why: on a 20-page benchmark of Hebrew financial tables (Tempo / Amram filings),
gemini-3.5-flash changed a digit in the same cell on two runs, with a different wrong
value each time (1,536,691 -> 1,536,991 / 1,536,901). A plausible wrong figure is the
worst failure for a bank, and nothing downstream can see it.

The reference is the page's own text layer — but NOT ``page.get_text()``: in many
Hebrew PDFs the digit groups of a number are stored as separate RTL runs, so plain
extraction returns ``394,91`` for 91,394. Digits are always left-to-right on the page,
so rebuilding each number from its glyph boxes sorted by x recovers it exactly (it
matched gemini-3.8-flash on all 1,236 numbers of the benchmark).

Only numbers >= 1000 that are not years are compared: small numbers (note refs, list
items, percentages) carry little risk and are too often reformatted by the VLM.
"""
from __future__ import annotations

import re
from collections import Counter

_NUM = re.compile(r"\d[\d,]*(?:\.\d+)?")
_GROUPED = re.compile(r"\d{1,3}(,\d{3})+")
_NUMERIC_GLYPHS = "0123456789,.()"
_GAP = 2.5  # pt: a wider gap between glyphs on one line starts a new number


def numbers(text: str) -> Counter:
    """Values >= 1000 that are not years. A comma list ('3038,3037') is split."""
    out: Counter = Counter()
    for tok in _NUM.findall(text):
        tok = tok.strip(",")
        if "." in tok:
            continue
        parts = [tok] if ("," not in tok or _GROUPED.fullmatch(tok)) else tok.split(",")
        for p in parts:
            p = p.replace(",", "")
            if p.isdigit():
                v = int(p)
                if v >= 1000 and not 1990 <= v <= 2035:
                    out[v] += 1
    return out


def page_numbers(page) -> Counter:
    """The page's numbers, rebuilt from glyph boxes sorted left-to-right."""
    return numbers("\n".join(run for run, _x, _y in numeric_runs(page)))


def numeric_runs(page, joiners: str = "") -> list[tuple[str, float, float]]:
    """Each number on the page as (text, x centre, y centre), digits left-to-right.
    ``joiners``: glyphs that keep a number together when they stand inside it ("/" makes
    12/95 one run, not two); at its ends they are left out, as without them."""
    chars = []
    for block in page.get_text("rawdict")["blocks"]:
        for line in block.get("lines", []):
            for span in line["spans"]:
                for c in span["chars"]:
                    if not c["c"].isspace():
                        y = round((c["bbox"][1] + c["bbox"][3]) / 2)
                        chars.append((y, c["bbox"][0], c["bbox"][2], c["c"]))
    chars.sort(key=lambda c: (c[0], c[1]))
    runs, cur = [], []

    def close():
        while cur and cur[0][3] in joiners:
            cur.pop(0)
        while cur and cur[-1][3] in joiners:
            cur.pop()
        if not cur:
            return
        runs.append(("".join(x[3] for x in cur), (cur[0][1] + cur[-1][2]) / 2, cur[0][0]))

    for c in chars:
        numeric = c[3] in _NUMERIC_GLYPHS or c[3] in joiners
        # Split on a non-digit glyph (Hebrew 'ו' in '101 ו-103'), a new line, a gap,
        # or x moving backwards (two lines a couple of points apart sort together).
        if cur and (not numeric or abs(c[0] - cur[-1][0]) > 2
                    or c[1] - cur[-1][2] > _GAP or c[1] < cur[-1][1]):
            close()
            cur = []
        if numeric:
            cur.append(c)
    if cur:
        close()
    return runs


def not_on_page(markdown: str, reference: Counter) -> list[int]:
    """Numbers the transcription contains (by count) that the page does not."""
    return sorted((numbers(markdown) - reference).elements())


_DIGIT_RUN = re.compile(r"\d(?:[\d,.]*\d)?")
_THOUSANDS = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?")
_COMMENTS = re.compile(r"<!--.*?-->", re.S)
_SMALL_LOST = 5


def digit_groups(text: str) -> list[str]:
    """Each number in ``text`` as its digits: '1,234.5' -> '12345'; a date or range
    ('02/2025', '101-103') is two numbers; a comma list that is not thousands grouping
    ('3038,3037' — how a Hebrew text layer stores some lists) is split."""
    out = []
    for tok in _DIGIT_RUN.findall(text):
        parts = [tok] if "," not in tok or _THOUSANDS.fullmatch(tok) else tok.split(",")
        out += [d for part in parts if (d := re.sub(r"\D", "", part))]
    return out


def lost_digit(markdown: str, runs) -> list[str]:
    """Numbers in ``markdown``, as written, that are one of the page's numbers with a digit
    lost: '8,16' or '861' for 8,616. numbers() cannot see these (a broken comma group reads
    as a list, and what is left can be under 1,000). Listed only when the page's own number
    is missing from the text and the short one is written more often than the page has it."""
    page_text = "\n".join(text for text, _x, _y in runs)
    missing = [str(v) for v in (numbers(page_text) - numbers(markdown)).elements()]
    cut = {n[:i] + n[i + 1:] for n in missing for i in range(len(n))}
    listed = not_on_page(markdown, numbers(page_text))  # reported there already

    def tokens(text):
        return [t for t in _DIGIT_RUN.findall(text) if "." not in t]
    page = Counter(t.replace(",", "") for t in tokens(page_text))
    out = []
    for tok in tokens(_COMMENTS.sub("", markdown)):
        digits = tok.replace(",", "")
        if digits in cut and int(digits) not in listed:
            page[digits] -= 1
            if page[digits] < 0:
                out.append(tok)
    return out


def lost_numbers(markdown: str, runs) -> list[str]:
    """The page's numbers that ``markdown`` does not have: a table column, a row or a line
    the VLM left out. One number >= 1000 is enough. Smaller ones are often written another
    way (a note number, a date), so they count from _SMALL_LOST of them."""
    page_text, own = "\n".join(text for text, _x, _y in runs), _COMMENTS.sub("", markdown)

    def small(text):
        return Counter(d for d in digit_groups(text) if 2 <= len(d) <= 3)
    lost = [f"{v:,}" for v in (numbers(page_text) - numbers(own)).elements()]
    lost_small = list((small(page_text) - small(own)).elements())
    return lost + (lost_small if len(lost_small) >= _SMALL_LOST else [])


def not_verbatim(markdown: str, runs) -> list[str]:
    """Numbers (2+ digits) in markdown copied from the page that the page does not have,
    digit for digit (``runs``: numeric_runs). For text taken from the PDF itself any
    difference is a broken number — a reversed digit group ('4 201' for 2014), a number
    split at a table cell's edge ('53 720') — never a rewording, so there is no
    tolerance. HTML comments (image ids carry page/bbox numbers) are not read."""
    page = set(digit_groups("\n".join(text for text, _x, _y in runs)))
    return [d for d in digit_groups(_COMMENTS.sub("", markdown)) if len(d) >= 2 and d not in page]
