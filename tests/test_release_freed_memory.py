"""After each document a warm child hands torch's cached GPU memory back on a Mac."""

import sys
import types

import pytest

from app.workers import worker


def _torch(mps: bool, calls: list):
    return types.SimpleNamespace(
        backends=types.SimpleNamespace(mps=types.SimpleNamespace(is_available=lambda: mps)),
        mps=types.SimpleNamespace(empty_cache=lambda: calls.append("emptied")))


@pytest.mark.parametrize("mps, want", [(True, ["emptied"]), (False, [])])
def test_gpu_cache_is_emptied_only_where_there_is_an_apple_gpu(monkeypatch, mps, want):
    calls = []
    monkeypatch.setitem(sys.modules, "torch", _torch(mps, calls))
    worker._release_freed_memory()
    assert calls == want


def test_torch_is_not_loaded_just_to_release_memory(monkeypatch):
    monkeypatch.delitem(sys.modules, "torch", raising=False)
    worker._release_freed_memory()
    assert "torch" not in sys.modules


def test_the_warm_up_releases_too(monkeypatch):
    calls = []
    monkeypatch.setattr(worker, "_available_memory_gb", lambda: None)
    monkeypatch.setattr(worker, "_write_warmup_pdf", lambda: "/nonexistent/warmup.pdf")
    monkeypatch.setattr(worker, "_release_freed_memory", lambda: calls.append("released"))
    worker._prewarm_convert(lambda path: calls.append("converted"), "docling")
    assert calls == ["converted", "released"]
