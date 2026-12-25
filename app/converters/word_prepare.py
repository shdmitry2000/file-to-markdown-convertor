"""Three things docling loses in a Word file, put right in a copy before it reads it.

- A superscript digit became part of the number before it: '5,678' with note mark 1 was
  written '5,6781', and 10 to the power 3 '103'. It is written as '5,678¹' and '10³'.
- Text moved with Track Changes on was dropped at its new place (docling reads w:ins,
  not w:moveTo).
- A number formatted in parts ('1,2' plain, '34' bold) was cut by the markdown marks:
  '1,2**34**'. The number takes the formatting of its first part.

A file with none of these is returned as it is.
"""
from __future__ import annotations

import re
import zipfile
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Iterator

from lxml import etree

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_PARTS = re.compile(r"word/(?:document|header\d*|footer\d*|footnotes|endnotes)\.xml")
_SUPERSCRIPT = str.maketrans("0123456789", "⁰¹²³⁴⁵⁶⁷⁸⁹")
_DIGITS = re.compile(r"[0-9]+")
_NUMBER_START = re.compile(r"[0-9]$|[0-9][,.]$")
_NUMBER_REST = re.compile(r"[,.]?[0-9]+(?:[,.][0-9]+)*")


def _vert_align(run) -> str | None:
    el = run.find(f"{_W}rPr/{_W}vertAlign")
    return None if el is None else el.get(f"{_W}val")


def _only_text(run):
    """The run's w:t when the run holds nothing else, else None."""
    content = [c for c in run if c.tag != f"{_W}rPr"]
    return content[0] if len(content) == 1 and content[0].tag == f"{_W}t" else None


def _fix(root) -> bool:
    changed = False
    for el in list(root.iter(f"{_W}moveTo")):
        el.tag, changed = f"{_W}ins", True
    for run in root.iter(f"{_W}r"):
        if _vert_align(run) == "superscript":
            for t in run.iter(f"{_W}t"):
                if _DIGITS.fullmatch((t.text or "").strip()):
                    t.text, changed = t.text.translate(_SUPERSCRIPT), True
    for run in root.iter(f"{_W}r"):
        head, following = _only_text(run), run.getnext()
        while (head is not None and following is not None and following.tag == f"{_W}r"
               and _vert_align(run) == _vert_align(following)):
            tail = _only_text(following)
            if tail is None or not _NUMBER_START.search(head.text or ""):
                break
            rest = _NUMBER_REST.match(tail.text or "")
            if not rest or (head.text[-1] in ",." and rest[0][0] in ",."):
                break
            head.text += rest[0]
            tail.text, changed = tail.text[rest.end():], True
            tail.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
            if tail.text:
                break
            following = following.getnext()
    return changed


@contextmanager
def prepared(path: str) -> Iterator[str]:
    """``path``, or a corrected temporary copy of it under the same file name."""
    fixed = {}
    try:
        with zipfile.ZipFile(path) as z:
            for name in filter(_PARTS.fullmatch, z.namelist()):
                root = etree.fromstring(z.read(name), etree.XMLParser(resolve_entities=False))
                if _fix(root):
                    fixed[name] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    except (zipfile.BadZipFile, etree.XMLSyntaxError, OSError):
        fixed = {}  # not a readable Word file: docling reports it
    if not fixed:
        yield path
        return
    with TemporaryDirectory() as tmp:
        copy = str(Path(tmp) / Path(path).name)
        with zipfile.ZipFile(path) as z, zipfile.ZipFile(copy, "w", zipfile.ZIP_DEFLATED) as out:
            for item in z.infolist():
                out.writestr(item, fixed.get(item.filename) or z.read(item))
        yield copy
