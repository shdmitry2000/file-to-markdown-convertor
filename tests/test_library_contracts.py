"""The library APIs the converter depends on, pinned — so a docling / docling-core /
litellm upgrade fails here, not in a conversion job.

Each test names what breaks when it fails. Found the hard way (2026-12 Hebrew bench):
docling 2.151 changed how a layout model is chosen, and a converter built with
default network settings waited ~17 minutes on the Hugging Face Hub before its first
page (the image reads baked models through DOCLING_ARTIFACTS_PATH instead).
"""
import tempfile
from pathlib import Path

import pymupdf
import pytest

from app.converters.docling_options import pdf_converter, pdf_pipeline_options


# --- docling pipeline options ------------------------------------------------------

def test_tableformer_runs_fast_whenever_table_structure_is_on():
    """table_rebuild.py re-reads every cell, so ACCURATE's slower text has nothing to add."""
    from docling.datamodel.pipeline_options import TableFormerMode
    opts = pdf_pipeline_options(do_ocr=False, do_table_structure=True)
    assert opts.table_structure_options.mode == TableFormerMode.FAST
    assert hasattr(opts.table_structure_options, "do_cell_matching")


def test_the_layout_model_is_heron_and_presets_are_how_to_switch_it():
    """Switching the layout model in docling 2.151 takes a NEW options object from a
    preset; assigning a spec onto the pipeline's object fails at convert time
    ("'LayoutModelConfig' object has no attribute 'get_engine_config')."""
    from docling.datamodel.pipeline_options import LayoutObjectDetectionOptions
    opts = pdf_pipeline_options(do_ocr=False, do_table_structure=False)
    assert "heron" in opts.layout_options.model_spec.name
    assert "egret" in LayoutObjectDetectionOptions.from_preset("layout_egret_medium").model_spec.name


# --- a converted table: what table_rebuild.py reads and writes ----------------------

def _table_pdf() -> Path:
    doc = pymupdf.open()
    page = doc.new_page()
    for r in range(4):
        for c in range(3):
            rect = pymupdf.Rect(72 + c * 120, 90 + r * 22, 192 + c * 120, 112 + r * 22)
            page.draw_rect(rect, color=(0, 0, 0), width=0.5)
            page.insert_text((rect.x0 + 6, rect.y1 - 7), f"{(r + 1) * (c + 3) * 111:,}", fontsize=10)
    path = Path(tempfile.mkdtemp()) / "table.pdf"
    doc.save(path)
    return path


@pytest.fixture(scope="module")
def converted():
    mp = pytest.MonkeyPatch()
    mp.setenv("HF_HUB_OFFLINE", "1")  # the cached models, no Hub round trips
    try:
        path = _table_pdf()
        return path, pdf_converter(do_ocr=False, do_table_structure=True).convert(str(path)).document
    finally:
        mp.undo()


def test_tables_carry_cells_with_boxes_offsets_and_spans(converted):
    from docling_core.types.doc import CoordOrigin
    _path, doc = converted
    assert doc.tables, "docling found no table on a ruled 4x3 grid"
    cell = doc.tables[0].data.table_cells[0]
    assert cell.bbox is not None and cell.bbox.coord_origin in (CoordOrigin.TOPLEFT, CoordOrigin.BOTTOMLEFT)
    for field in ("start_row_offset_idx", "start_col_offset_idx", "row_span", "col_span", "column_header"):
        assert hasattr(cell, field), field
    assert doc.pages[1].size.height > 0


def test_assigning_cell_text_changes_the_exported_markdown(converted):
    _path, doc = converted
    doc.tables[0].data.table_cells[0].text = "ZZ-REBUILT"
    assert "ZZ-REBUILT" in doc.export_to_markdown()


def test_the_rebuild_reads_the_cells_back_from_the_pdf(converted):
    from app.converters.table_rebuild import docling_markdown
    path, doc = converted
    md = docling_markdown(doc, path)
    assert "ZZ-REBUILT" not in md and "1,332" in md  # 4 * 3 * 111, from the page itself


# --- docling-core geometry ------------------------------------------------------------

def test_bounding_box_helpers():
    from docling_core.types.doc import BoundingBox, CoordOrigin
    b = BoundingBox(l=10, t=100, r=50, b=80, coord_origin=CoordOrigin.BOTTOMLEFT)
    top_left = b.to_top_left_origin(page_height=842)
    assert top_left.coord_origin == CoordOrigin.TOPLEFT and top_left.t == 742
    inner = BoundingBox(l=20, t=95, r=40, b=85, coord_origin=CoordOrigin.BOTTOMLEFT)
    assert inner.intersection_over_self(b) == pytest.approx(1.0)


# --- the LLM factory and litellm ------------------------------------------------------

def test_litellm_turns_image_detail_into_gemini_media_resolution():
    """VLM_MEDIA_RESOLUTION=high rides on the image's `detail`; litellm maps it."""
    from litellm.llms.vertex_ai.gemini.transformation import _convert_detail_to_media_resolution_enum
    assert _convert_detail_to_media_resolution_enum("high") == {"level": "MEDIA_RESOLUTION_HIGH"}


def test_vision_sync_sends_detail_on_every_image(monkeypatch):
    import litellm
    from shared.llm_factory.backends.litellm.litellm_client import LiteLLMClient
    seen = {}

    class _Resp:
        choices = [type("C", (), {"message": type("M", (), {"content": "ok"})()})()]

    def fake_completion(**kw):
        seen.update(kw)
        return _Resp()

    monkeypatch.setattr(litellm, "completion", fake_completion)
    client = LiteLLMClient.__new__(LiteLLMClient)
    client._model = "vertex_ai/gemini-3.8-flash"
    client.enable_thinking = False
    monkeypatch.setattr(client, "_call_kwargs", lambda: {}, raising=False)
    assert client.vision_sync("p", ["aW1n"], detail="high") == "ok"
    image = seen["messages"][-1]["content"][1]["image_url"]
    assert image["detail"] == "high"


def test_gemini_3_temperature_is_raised_to_one():
    """The factory raises a Gemini 3 temperature below 1.0 (the model loops below it):
    a request for 0.0 never reaches the model. A change here is a policy decision."""
    from shared.llm_factory.backends.litellm.litellm_client import generation_kwargs
    from shared.llm_factory.core.protocol import GenerationParams
    kw = generation_kwargs(GenerationParams(temperature=0.0), "vertex_ai/gemini-3.8-flash", thinking=False)
    assert kw["temperature"] == 1.0
