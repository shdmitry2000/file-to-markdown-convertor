"""
PDF-to-Markdown converter using Docling.
"""

from pathlib import Path
from app.registry import register_converter
from .base import PDFConverter

@register_converter(
    name="docling",
    label="Docling",
    description="Advanced document understanding with text extraction only. OCR disabled - use VLM for scanned PDFs or images.",
)
class DoclingConverter(PDFConverter):
    """Converter using IBM's Docling library.

    **OCR Policy: DISABLED**
    - Only extracts existing selectable text from PDFs
    - Does NOT perform OCR on scanned pages or images
    - Use VLM converter for scanned PDFs or image-based content

    Best suited for:
    - Digital PDFs with complex layouts
    - Documents with tables and figures (text-based)
    - Sophisticated document structure analysis
    
    Note: Slower but highest quality conversion for digital PDFs.

    Install:
        pip install docling
    """

    def convert(self, pdf_path: Path) -> str:
        from . import docling_run
        from .docling_options import pdf_converter

        self.validate_path(pdf_path)
        # OCR off: scanned pages and pictures are the VLM's (dbank / vlm converters).
        return docling_run.convert(pdf_converter(do_ocr=False, do_table_structure=True), pdf_path)[0]
