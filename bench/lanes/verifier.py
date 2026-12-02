"""Deterministic checks on a structured page transcription.

- digit grounding: every number the model wrote must be on the page;
- table math: every total row must equal the sum of the rows above it (±1.0).
"""
from __future__ import annotations

import re

from .models import FinancialTable, PageExtraction

_NUMBER = re.compile(r"\d(?:[\d,.]*\d)?")
_GROUPED = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?")
TOLERANCE = 1.0


def digits(token: str) -> str:
    return re.sub(r"\D", "", token)


def groups(text: str) -> list[str]:
    """Each number in ``text`` as its digits: a date or range ('02/2025', '101-103') is
    two numbers, and a comma list that is not thousands grouping ('3038,3037') is split."""
    out = []
    for tok in _NUMBER.findall(text):
        parts = [tok] if "," not in tok or _GROUPED.fullmatch(tok) else tok.split(",")
        out += [d for part in parts if (d := digits(part))]
    return out


def reference_from_text(raw_text: str) -> set[str]:
    """The page's numbers, separators dropped ('1,234.5' -> '12345')."""
    return set(groups(raw_text))


def grounding_errors(numbers: list[str], reference: set[str]) -> list[str]:
    return [f"number not on page: {n}" for n in numbers if any(d not in reference for d in groups(n))]


def table_math_errors(table: FinancialTable) -> list[str]:
    errors, start = [], 0
    for i, row in enumerate(table.rows):
        if not row.is_total:
            continue
        body = [r for r in table.rows[start:i] if not r.is_total]
        for j, total in enumerate(row.values):
            parts = [r.values[j] for r in body if j < len(r.values) and r.values[j] is not None]
            if total is not None and len(parts) >= 2 and abs(sum(parts) - total) > TOLERANCE:
                errors.append(f"table '{table.title or table.headers[:1]}' row '{row.label}' "
                              f"column {j + 1}: sum {sum(parts):,.2f} != total {total:,.2f}")
        start = i + 1
    return errors


def verify_page(page_data: PageExtraction, raw_text: str, reference: set[str] | None = None) -> list[str]:
    """Errors for one page. ``reference``: the page's numbers from somewhere better than
    ``raw_text`` (glyph-rebuilt); otherwise taken from ``raw_text`` when it is a digital
    page (more than 50 characters)."""
    errors: list[str] = []
    if reference is None and len(raw_text.strip()) > 50:
        reference = reference_from_text(raw_text)
    if reference:
        errors += grounding_errors(page_data.extracted_numbers, reference)
    for table in page_data.tables:
        errors += table_math_errors(table)
    return errors
