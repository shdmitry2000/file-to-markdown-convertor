"""Cut a picture out of an original PDF page, on request.

Every identified picture carries its page and box (``<!-- image page=3 n=2 id=p3-i2
bbox=l,t,r,b -->``, fractions of the page, top-left origin), and the original stays in
the space's storage, so nothing is stored at conversion: the platform asks for the box
and gets a PNG. This service is where the PDF library already is.
"""

from __future__ import annotations

import pymupdf as fitz

#: A crop is never rendered larger than this many pixels (a whole page at 600 dpi
#: would be ~35 MP); the dpi is lowered to fit.
MAX_PIXELS = 4_000_000
#: A box smaller than this share of the page is not a picture.
MIN_AREA_FRAC = 0.0005


class CropError(ValueError):
    """The page or the box does not describe a picture in this document."""


def parse_bbox(raw: str) -> tuple[float, float, float, float]:
    try:
        vals = tuple(float(v) for v in raw.split(","))
    except ValueError as exc:
        raise CropError(f"bbox must be four numbers, got {raw!r}") from exc
    if len(vals) != 4:
        raise CropError(f"bbox must be four numbers, got {raw!r}")
    return vals  # type: ignore[return-value]


def crop_png(pdf: bytes | str, page: int, bbox: tuple[float, float, float, float],
             dpi: int = 144) -> bytes:
    """The box on ``page`` (1-based) as PNG bytes. ``pdf`` is the file's bytes or path."""
    left, top, right, bottom = bbox
    if not all(0.0 <= v <= 1.0 for v in bbox) or right <= left or bottom <= top:
        raise CropError(f"bbox {bbox} is not a box on the page (fractions l<r, t<b)")
    if (right - left) * (bottom - top) < MIN_AREA_FRAC:
        raise CropError(f"bbox {bbox} is too small to be a picture")
    doc = fitz.open(stream=pdf, filetype="pdf") if isinstance(pdf, (bytes, bytearray)) else fitz.open(pdf)
    with doc:
        if not 1 <= page <= doc.page_count:
            raise CropError(f"page {page} is not in this document ({doc.page_count} pages)")
        p = doc[page - 1]
        w, h = p.rect.width, p.rect.height
        clip = fitz.Rect(left * w, top * h, right * w, bottom * h)
        # Points → pixels at `dpi`; lower it so the crop stays under MAX_PIXELS.
        scale = dpi / 72.0
        area = clip.width * clip.height * scale * scale
        if area > MAX_PIXELS:
            scale *= (0.99 * MAX_PIXELS / area) ** 0.5  # whole pixels round up
        pix = p.get_pixmap(clip=clip, matrix=fitz.Matrix(scale, scale), alpha=False)
        return pix.tobytes("png")
