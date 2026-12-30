"""TableFormer runs without OpenCV: our resize stands in for cv2's, for it alone."""

import subprocess
import sys

import numpy as np
import pytest

from app.converters import table_image_resize as tir


def test_shrinking_averages_the_pixels_covered():
    img = np.array([[0, 100, 200, 40]], dtype=np.uint8)
    assert tir.resize(img, (2, 1), tir.INTER_AREA).tolist() == [[50, 120]]
    # 3 -> 2: each output pixel covers one and a half input pixels.
    assert tir.resize(np.array([[0, 90, 180]], dtype=np.uint8), (2, 1), tir.INTER_AREA).tolist() == [[30, 150]]


@pytest.mark.parametrize("mode", [tir.INTER_AREA, tir.INTER_LINEAR])
@pytest.mark.parametrize("dtype", [np.uint8, np.float32])
def test_shape_type_and_flat_colour_are_kept(mode, dtype):
    img = np.full((40, 30, 3), 77, dtype=dtype)
    for size in ((12, 17), (60, 95)):
        out = tir.resize(img, size, mode)
        assert out.shape == (size[1], size[0], 3) and out.dtype == dtype and np.allclose(out, 77)


def test_same_as_opencv_where_it_is_installed():
    cv2 = pytest.importorskip("cv2")
    img = np.random.default_rng(1).integers(0, 256, (211, 163, 3), dtype=np.uint8)
    for size, mode in (((71, 97), cv2.INTER_AREA), ((448, 448), cv2.INTER_LINEAR), ((60, 60), cv2.INTER_LINEAR)):
        diff = np.abs(cv2.resize(img, size, interpolation=mode).astype(int) - tir.resize(img, size, mode).astype(int))
        assert diff.max() <= 1


def test_an_interpolation_tableformer_does_not_use_is_refused():
    with pytest.raises(NotImplementedError):
        tir.resize(np.zeros((4, 4), np.uint8), (2, 2), tir.INTER_CUBIC)


def test_tableformer_loads_without_opencv_and_nothing_else_sees_the_stand_in():
    code = """
import importlib.util, sys
class NoCv2:
    def find_spec(self, name, path=None, target=None):
        if name.split('.')[0] == 'cv2':
            raise ModuleNotFoundError("No module named 'cv2'")
sys.meta_path.insert(0, NoCv2())
from app.converters.docling_options import pdf_converter
pdf_converter(do_ocr=False, do_table_structure=True, office=True)
from docling_ibm_models.tableformer.data_management import functional, tf_predictor
from docling_core.types.doc.common import reference
assert functional.cv2.__name__ == tf_predictor.cv2.__name__ == 'app.converters.table_image_resize'
assert 'cv2' not in sys.modules
assert reference.CV2_INSTALLED is False
"""
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=150)
    assert r.returncode == 0, r.stderr[-1500:]


def test_the_docling_hybrid_chunker_reads_a_pdf_without_opencv(tmp_path):
    """It builds its own docling converter; its own process, so no other test has loaded
    TableFormer for it."""
    code = f"""
import pymupdf
page = pymupdf.open().new_page()
page.insert_text((72, 72), 'Quarterly income by branch')
page.parent.save({str(tmp_path / "a.pdf")!r})
from app.chunkers.docling_hybrid import DoclingHybridChunkerImpl
chunks = DoclingHybridChunkerImpl().chunk({str(tmp_path / "a.pdf")!r}, {{
    "max_tokens": 200, "tokenizer": "minishlab/potion-multilingual-128M"}})
assert "Quarterly income" in chunks[0]["text"], chunks
"""
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=150)
    assert r.returncode == 0, r.stderr[-1500:]


def test_tableformer_uses_no_opencv_function_the_stand_in_lacks():
    """docling-ibm-models 4.0.6 called cv2.cvtColor: docling logged it and lost the page."""
    import importlib.util
    import re
    from pathlib import Path

    root = Path(importlib.util.find_spec("docling_ibm_models").submodule_search_locations[0])
    used = {name for f in (root / "tableformer").rglob("*.py")
            for name in re.findall(r"\bcv2\.(\w+)", f.read_text(encoding="utf-8"))}
    assert used, "TableFormer no longer uses cv2: the stand-in can go"
    assert sorted(n for n in used if not hasattr(tir, n)) == []
