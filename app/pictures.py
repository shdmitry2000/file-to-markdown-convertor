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
    try:
        doc = fitz.open(stream=pdf, filetype="pdf") if isinstance(pdf, (bytes, bytearray)) else fitz.open(pdf)
    except Exception as exc:  # noqa: BLE001 — a corrupt or encrypted original
        raise CropError("not a readable PDF") from exc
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
# A .docx or .pptx carries its pictures as files (word/media, ppt/media). The converter
# tags each picture with ``px``, a fingerprint of its pixels (image_ids.picture_fingerprint),
# so getting one back needs neither docling nor its reading order: decode the file's media
# with Pillow and return the one whose pixels match. Sizes are checked before anything is
# decompressed: this runs in the API process, not under a worker's memory guard.

_WEB_IMAGES = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
               "webp": "image/webp", "bmp": "image/bmp"}
_MEDIA_DIRS = {"docx": "word/media/", "pptx": "ppt/media/"}
#: Uncompressed limits for the media a crop may decode.
MAX_MEDIA_BYTES = 50 * 1024 * 1024
MAX_MEDIA_TOTAL = 300 * 1024 * 1024
MAX_MEDIA_PIXELS = 50_000_000


def office_image(data: bytes, ext: str, px: str | None) -> tuple[bytes, str]:
    """The embedded picture of a .docx / .pptx whose pixels have fingerprint ``px``:
    (bytes, media type) — as stored when a browser shows that format, else as PNG."""
    import io
    import re
    import zipfile

    from PIL import Image

    from app.converters.image_ids import picture_fingerprint

    ext = ext.lower().lstrip(".")
    if ext not in _MEDIA_DIRS:
        raise CropError(f"pictures are taken from .docx and .pptx files, not .{ext}")
    if not px or not re.fullmatch(r"[0-9a-f]{12}", px):
        raise CropError("px (the picture's fingerprint from its image tag) is required")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise CropError(f"not a readable .{ext} file") from exc
    with zf:
        media = [i for i in zf.infolist() if i.filename.startswith(_MEDIA_DIRS[ext]) and not i.is_dir()]
        if sum(i.file_size for i in media) > MAX_MEDIA_TOTAL:
            raise CropError("the file's pictures are too large to read")
        for info in media:
            if info.file_size > MAX_MEDIA_BYTES:
                continue
            try:
                blob = zf.read(info)
                with Image.open(io.BytesIO(blob)) as im:
                    if im.width * im.height > MAX_MEDIA_PIXELS:
                        continue
                    if picture_fingerprint(im) != px:
                        continue
                    kind = info.filename.rsplit(".", 1)[-1].lower()
                    if kind in _WEB_IMAGES:
                        return blob, _WEB_IMAGES[kind]
                    out = io.BytesIO()
                    im.convert("RGBA").save(out, "PNG")
                    return out.getvalue(), "image/png"
            except CropError:
                raise
            except Exception:  # noqa: BLE001 — a picture Pillow cannot read (EMF/WMF, corrupt)
                continue
    raise CropError("no picture in this file matches px (re-ingest the file if it changed)")
