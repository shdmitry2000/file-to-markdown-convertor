"""The slide-deck check runs outside the worker process, with the same answers."""
import os
import subprocess
import sys

import pymupdf
import pytest

from app.cancellation import ConversionCancelled
from app.workers import worker
from tests import _warm_targets


def _pdf(path, size, creator="") -> str:
    doc = pymupdf.open()
    doc.new_page(width=size[0], height=size[1]).insert_text((40, 60), "text " * 60, fontsize=6)
    doc.set_metadata({"creator": creator})
    doc.save(str(path))
    return str(path)


@pytest.fixture
def files(tmp_path):
    (tmp_path / "broken.pdf").write_bytes(b"%PDF-1.7 broken")
    return [(_pdf(tmp_path / "deck.pdf", (960, 540), "Microsoft PowerPoint"), "metadata"),
            (_pdf(tmp_path / "wide.pdf", (960, 540)), "aspect"),
            (_pdf(tmp_path / "report.pdf", (595, 842)), None),
            (str(tmp_path / "broken.pdf"), None)]


@pytest.fixture
def child(monkeypatch):
    monkeypatch.setattr(worker, "_dbank_loop_test", _warm_targets.dbank_loop_without_models, raising=False)
    w = worker._WarmDbankWorker()
    monkeypatch.setattr(w, "_loop", "_dbank_loop_test")
    monkeypatch.setattr(worker, "_WARM_DBANK", w)
    yield w
    w._kill()


def test_a_running_dbank_child_answers_and_stays(child, files, monkeypatch):
    child._ensure()
    pid = child._proc.pid
    monkeypatch.setattr(worker, "_run_converter_with_timeout",
                        lambda *a, **k: pytest.fail("a subprocess was started"))
    for path, want in files:
        assert worker._slide_deck_reason(path, "cid", 60) == want
    assert child.running() and child._proc.pid == pid


def test_without_one_a_subprocess_answers_and_no_child_is_started(child, files):
    for path, want in files:
        assert worker._slide_deck_reason(path, "cid", 60) == want
    assert not child.running()


def test_a_cancel_during_the_check_cancels_the_conversion(child, monkeypatch):
    def cancelled(*_a, **_k):
        raise ConversionCancelled("cancelled")
    monkeypatch.setattr(worker, "_run_converter_with_timeout", cancelled)
    with pytest.raises(ConversionCancelled):
        worker._slide_deck_reason("a.pdf", "cid", 60)


def test_the_worker_does_not_load_the_pdf_library(files, tmp_path):
    code = ("import sys\nfrom app.workers import worker\n"
            "if __name__ == '__main__':\n"
            f"    assert worker._slide_deck_reason({files[0][0]!r}, 'cid', 60) == 'metadata'\n"
            "    print('LOADED', 'pymupdf' in sys.modules, flush=True)\n")
    script = tmp_path / "check.py"
    script.write_text(code)
    env = dict(os.environ, PYTHONPATH=os.getcwd(), CONVERTED_FILES_DIR=str(tmp_path), TRACING_BACKEND="none")
    out = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True, timeout=120)
    assert "LOADED False" in out.stdout, out.stdout[-500:] + out.stderr[-2000:]
