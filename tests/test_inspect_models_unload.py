"""The dbank child drops the Inspect overlay's second model set when a conversion starts."""
import queue
import weakref

import pytest

from app.converters import dbank
from app.workers import worker


@pytest.fixture
def run_loop(monkeypatch):
    """Runs the child's loop in this process; returns what it built and saw."""
    state = {"layout": [], "alive_at_convert": []}

    class Fake:
        def __init__(self, table_structure=None):
            self.cycle = self  # like docling's pipeline: freed by the collector only
            if table_structure:
                state["layout"].append(weakref.ref(self))

        def _docling_convert(self, path):
            pass

        def page_layout(self, path, page):
            return {"page": page}

        def convert(self, path):
            state["alive_at_convert"].append(sum(ref() is not None for ref in state["layout"]))
            return "text"

    monkeypatch.setattr(dbank, "DbankConverter", Fake)
    monkeypatch.setattr(worker, "_prewarm_convert", lambda *_: None)
    monkeypatch.setattr(worker, "_die_with_parent", lambda: None)

    def run(*jobs):
        in_q, out_q = queue.Queue(), queue.Queue()
        for job in (*jobs, None):
            in_q.put(job)
        worker._warm_dbank_loop(in_q, out_q)
        return state, [out_q.get_nowait() for _ in range(len(jobs) + 1)]
    return run


INSPECT, CONVERT = ("layout", "a.pdf", 3), ("a.pdf", None)


def test_the_models_are_gone_before_a_conversion_and_load_again_after(run_loop):
    state, replies = run_loop(INSPECT, CONVERT, INSPECT)
    assert state["alive_at_convert"] == [0]
    assert len(state["layout"]) == 2
    assert [r[0] for r in replies] == ["ready", "success", "success", "success"]
    assert replies[1][1] == replies[3][1] == {"page": 3}


def test_paging_through_inspect_keeps_them(run_loop):
    state, _ = run_loop(INSPECT, INSPECT, INSPECT)
    assert len(state["layout"]) == 1


def test_a_conversion_without_inspect_collects_nothing(run_loop, monkeypatch):
    calls = []
    monkeypatch.setattr(worker.gc, "collect", lambda: calls.append(1))
    run_loop(CONVERT, CONVERT)
    assert calls == []
