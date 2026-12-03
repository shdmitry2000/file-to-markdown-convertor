"""Give every image placeholder in docling's markdown an identity.

docling writes one ``<!-- image -->`` per picture and drops what it knows about
it. This replaces each placeholder, in reading order, with

    <!-- image page=3 n=2 id=p3-i2 bbox=0.12,0.40,0.88,0.71 -->

page  the original page (1-based). A caller exporting ONE page passes it: from a
      multi-page document only that page's pictures are matched; a one-page
      document (docling saw page 1) is labelled with the caller's page.
n     the picture's position among the pictures on that page (1-based).
id    ``p<page>-i<n>``: unique within the file, so ``<file>#<id>`` names one image
      anywhere in the space.
bbox  left, top, right, bottom as fractions of the page (top-left origin), when
      docling reports a box.

Placeholders and pictures are matched by order, which is how docling's exporter
emits them. If the counts disagree the markdown is returned unchanged: an
unidentified image is better than a wrongly identified one.
"""

from __future__ import annotations

import re
from typing import Any, Optional

PLACEHOLDER = "<!-- image -->"
IMAGE_TAG = re.compile(r"<!--\s*image\b([^>]*)-->")


def _pictures(doc: Any) -> list[Any]:
    try:
        from docling_core.types.doc import PictureItem
    except Exception:  # pragma: no cover - docling always present in the service
        return []
    return [item for item, _level in doc.iterate_items() if isinstance(item, PictureItem)]


def _bbox(prov: Any, doc: Any) -> Optional[str]:
    box = getattr(prov, "bbox", None)
    page = getattr(doc, "pages", {}).get(getattr(prov, "page_no", None)) if hasattr(doc, "pages") else None
    size = getattr(page, "size", None)
    if box is None or size is None or not getattr(size, "width", 0) or not getattr(size, "height", 0):
        return None
    try:
        tl = box.to_top_left_origin(page_height=size.height)
        vals = (tl.l / size.width, tl.t / size.height, tl.r / size.width, tl.b / size.height)
    except Exception:
        return None
    return ",".join(f"{max(0.0, min(1.0, v)):.2f}" for v in vals)


def annotate_images(markdown: str, doc: Any, page: Optional[int] = None) -> str:
    """Replace each ``<!-- image -->`` with an identified tag (see module doc)."""
    if PLACEHOLDER not in markdown:
        return markdown
    pictures = _pictures(doc)
    if page is not None and len(getattr(doc, "pages", {}) or {}) > 1:
        # One page exported from a multi-page document (dbank converts in batches):
        # that page's pictures only.
        pictures = [pic for pic in pictures
                    if getattr((getattr(pic, "prov", None) or [None])[0], "page_no", None) == page]
    if len(pictures) != markdown.count(PLACEHOLDER):
        return markdown
    per_page: dict[int, int] = {}
    tags = []
    for pic in pictures:
        prov = (getattr(pic, "prov", None) or [None])[0]
        p = page if page is not None else (getattr(prov, "page_no", None) or 0)
        per_page[p] = per_page.get(p, 0) + 1
        n = per_page[p]
        if not p:
            # No page (a .docx): the picture's order in the document names it, and is
            # how the crop route finds its embedded image (app/pictures.py).
            tags.append(f"<!-- image n={n} id=i{n} -->")
            continue
        parts = [f"page={p}", f"n={n}", f"id=p{p}-i{n}"]
        box = _bbox(prov, doc) if prov is not None else None
        if box:
            parts.append(f"bbox={box}")
        tags.append(f"<!-- image {' '.join(parts)} -->")
    out, rest = [], markdown
    for tag in tags:
        head, _, rest = rest.partition(PLACEHOLDER)
        out.append(head)
        out.append(tag)
    out.append(rest)
    return "".join(out)


#: A PDF image smaller than this share of the page is a logo or an icon, not a picture.
PAGE_IMAGE_MIN_AREA_FRAC = 0.02


def page_image_tags(page: Any, page_no: int,
                    min_area_frac: float = PAGE_IMAGE_MIN_AREA_FRAC) -> list[str]:
    """Identified tags for the pictures on a PyMuPDF ``page``, from the PDF's own
    embedded images — for pages the VLM transcribes, where docling identified nothing.

    Same tag as :func:`annotate_images`; reading order is top to bottom, then left to
    right; an image drawn twice in one place counts once. A chart drawn as vectors is
    no embedded image and gets no tag; a scanned page is one image, the whole page."""
    try:
        width, height = float(page.rect.width), float(page.rect.height)
        infos = page.get_image_info() or []
    except Exception:  # noqa: BLE001 — a page we cannot read has no pictures to name
        return []
    if width <= 0 or height <= 0:
        return []
    boxes: list[tuple[float, float, float, float]] = []
    for info in infos:
        bbox = info.get("bbox") if isinstance(info, dict) else None
        if not bbox:
            continue
        x0, y0, x1, y1 = (float(v) for v in bbox)
        frac = (max(0.0, min(1.0, x0 / width)), max(0.0, min(1.0, y0 / height)),
                max(0.0, min(1.0, x1 / width)), max(0.0, min(1.0, y1 / height)))
        if (frac[2] - frac[0]) * (frac[3] - frac[1]) < min_area_frac:
            continue
        rounded = tuple(round(v, 2) for v in frac)
        if rounded not in boxes:
            boxes.append(rounded)
    boxes.sort(key=lambda b: (b[1], b[0]))
    return [f"<!-- image page={page_no} n={n} id=p{page_no}-i{n} "
            f"bbox={','.join(f'{v:.2f}' for v in box)} -->"
            for n, box in enumerate(boxes, 1)]


def parse_image_tag(attrs: str) -> dict[str, str]:
    """``page=3 n=2 id=p3-i2`` -> {"page": "3", "n": "2", "id": "p3-i2"}."""
    return dict(m.groups() for m in re.finditer(r"([a-z]+)=(\S+)", attrs))
