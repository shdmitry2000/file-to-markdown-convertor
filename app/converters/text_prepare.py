"""A CSV or web page in the Hebrew Windows encoding (windows-1255), put into UTF-8 before docling.

Excel's plain "CSV" on a Hebrew computer writes it. docling reads a CSV that is not UTF-8 as
Western European, so 'שם' became 'ùí', and guesses for a web page that does not name its encoding.
Real letters, so nothing reported it. A file that is not Hebrew Windows is returned as it is.
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Iterator

SUFFIXES = (".csv", ".html", ".htm")
_BOMS = (b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")
_NAMES_ENCODING = re.compile(rb"charset\s*=|<\?xml[^>]*encoding", re.IGNORECASE)
#: Hebrew letters in windows-1255. In Western text the same bytes are accented letters: one at
#: a time, inside a word of plain ones.
_HEBREW_WORD = re.compile(rb"[\xe0-\xfa]{2,}")
_ACCENT = re.compile(rb"[A-Za-z][\xe0-\xfa]|[\xe0-\xfa][A-Za-z]")


def _utf8_text(raw: bytes, web_page: bool) -> str | None:
    """The text when docling would read it wrong, else None."""
    if raw.startswith(_BOMS) or b"\0" in raw or (web_page and _NAMES_ENCODING.search(raw[:4096])):
        return None
    try:
        raw.decode("utf-8")
        return None
    except UnicodeDecodeError:
        text = raw.decode("utf-8", errors="replace")
    bad = text.count("\ufffd")
    if sum(c > "\x7f" for c in text) > 2 * bad:
        return text     # UTF-8 with a few damaged characters
    if len(_HEBREW_WORD.findall(raw)) <= len(_ACCENT.findall(raw)):
        return None
    try:
        return raw.decode("cp1255")
    except UnicodeDecodeError:
        return None


@contextmanager
def prepared(path: str) -> Iterator[str]:
    """``path``, or a UTF-8 temporary copy of it under the same file name."""
    text = _utf8_text(Path(path).read_bytes(), not path.lower().endswith(".csv"))
    if text is None:
        yield path
        return
    with TemporaryDirectory() as tmp:
        copy = Path(tmp) / Path(path).name
        copy.write_bytes(text.encode("utf-8-sig"))      # the mark: no guessing
        yield str(copy)
