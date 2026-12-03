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


# -- Word / PowerPoint: the embedded image itself ---------------------------------------
# A .docx or .pptx carries its pictures as files (word/media, ppt/media); the converter
# names them by order (``<!-- image n=2 id=i2 -->``; on a slide ``page=<slide>``), so
# getting one back needs no rendering: the n-th picture reference in document (slide)
# order, resolved through the part's relationships.

_WEB_IMAGES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
               "webp": "image/webp", "bmp": "image/bmp"}
_NS_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_NS_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_NS_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_NS_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"


def _rels(zf, part: str) -> dict[str, str]:
    """Relationship id -> zip path of the target, for ``part`` (e.g. word/document.xml)."""
    import posixpath
    from xml.etree import ElementTree as ET

    folder, name = posixpath.split(part)
    rels_path = posixpath.join(folder, "_rels", name + ".rels")
    try:
        root = ET.fromstring(zf.read(rels_path))
    except KeyError:
        return {}
    out = {}
    for rel in root.iter(f"{_NS_REL}Relationship"):
        target = rel.get("Target", "")
        if rel.get("TargetMode") == "External":
            continue
        out[rel.get("Id")] = posixpath.normpath(posixpath.join(folder, target)).lstrip("/")
    return out


def _nth_blip(zf, part: str, n: int) -> str:
    from xml.etree import ElementTree as ET

    root = ET.fromstring(zf.read(part))
    embeds = [b.get(f"{_NS_R}embed") for b in root.iter(f"{_NS_A}blip") if b.get(f"{_NS_R}embed")]
    if not 1 <= n <= len(embeds):
        raise CropError(f"picture {n} is not in this part ({len(embeds)} pictures)")
    target = _rels(zf, part).get(embeds[n - 1])
    if not target:
        raise CropError(f"picture {n} has no embedded image")
    return target


def office_image(data: bytes, ext: str, n: int, page: int | None = None) -> tuple[bytes, str]:
    """The n-th picture (1-based) of a .docx, or of slide ``page`` of a .pptx, as stored
    in the file: (bytes, media type). Only images a browser shows are served."""
    import io
    import zipfile

    ext = ext.lower().lstrip(".")
    if n is None or n < 1:
        raise CropError("n (the picture's order, 1-based) is required")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise CropError(f"not a {ext} file") from exc
    with zf:
        if ext == "docx":
            target = _nth_blip(zf, "word/document.xml", n)
        elif ext == "pptx":
            from xml.etree import ElementTree as ET

            if page is None or page < 1:
                raise CropError("page (the slide, 1-based) is required for a .pptx picture")
            pres = ET.fromstring(zf.read("ppt/presentation.xml"))
            slide_ids = [s.get(f"{_NS_R}id") for s in pres.iter(f"{_NS_P}sldId")]
            if page > len(slide_ids):
                raise CropError(f"slide {page} is not in this deck ({len(slide_ids)} slides)")
            slide = _rels(zf, "ppt/presentation.xml").get(slide_ids[page - 1])
            if not slide:
                raise CropError(f"slide {page} cannot be found in the deck")
            target = _nth_blip(zf, slide, n)
        else:
            raise CropError(f"pictures are taken from .docx and .pptx files, not .{ext}")
        media = _WEB_IMAGES.get(target.rsplit(".", 1)[-1].lower())
        if media is None:
            raise CropError(f"picture {n} is a .{target.rsplit('.', 1)[-1]} image, which a browser cannot show")
        return zf.read(target), media
