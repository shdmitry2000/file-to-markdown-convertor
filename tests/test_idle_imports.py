"""The API and an idle worker do not load the PDF library (~100 MB each)."""
import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize("module", ["app.api.main", "app.workers.worker", "app.converters"])
def test_the_pdf_library_is_not_loaded_at_start(module, tmp_path):
    code = (f"import sys, {module}\n"
            "from app.registry import registry\n"
            "import app.converters\n"
            "assert {'pymupdf', 'dbank', 'slides'} <= set(registry._converters), registry._converters\n"
            "print('LOADED', [m for m in ('pymupdf', 'pymupdf4llm', 'onnxruntime') if m in sys.modules], flush=True)\n"
            "import os; os._exit(0)")
    env = dict(os.environ, ZMQ_TASK_PORT="35555", ZMQ_RESULT_PORT="35556", ZMQ_CHUNK_PORT="35557",
               CONVERTED_FILES_DIR=str(tmp_path), TRACING_BACKEND="none")
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=120)
    assert "LOADED []" in out.stdout, out.stdout[-500:] + out.stderr[-2000:]
