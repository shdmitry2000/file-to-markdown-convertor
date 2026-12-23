"""One trace from the caller, through the API, over ZeroMQ, into the worker."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from tests.zmq_fakes import FakeContext

with patch("zmq.Context", return_value=FakeContext()):
    from app.api import main

from fastapi.testclient import TestClient

TRACE = "0af7651916cd43dd8448eb211c80319c"
HEADERS = {"traceparent": f"00-{TRACE}-b7ad6b7169203331-01"}


@pytest.fixture()
def spans():
    exporter = InMemorySpanExporter()
    trace.get_tracer_provider().add_span_processor(SimpleSpanProcessor(exporter))
    yield exporter
    exporter.shutdown()


def _trace_ids(exporter):
    return {format(s.context.trace_id, "032x") for s in exporter.get_finished_spans()}


def test_the_callers_trace_is_recorded_and_travels_with_the_task(spans, monkeypatch, tmp_path):
    sent = []
    monkeypatch.setattr(main.dispatcher, "has_live_worker", lambda: True)
    monkeypatch.setattr(main.dispatcher, "submit", lambda task, front=False: sent.append(task))
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-1.4")

    r = TestClient(main.app).post("/convert", json={"file_path": str(pdf)}, headers=HEADERS)

    assert r.status_code == 200, r.text
    assert TRACE in _trace_ids(spans)
    assert sent[0]["trace"]["traceparent"].split("-")[1] == TRACE


@pytest.mark.parametrize("path", ["/health/live", "/convert/some-id", "/layout/some-id", "/chunk-status/some-id"])
def test_probes_and_status_polls_are_not_traced(spans, path):
    TestClient(main.app).get(path, headers=HEADERS)
    assert spans.get_finished_spans() == ()


def test_the_worker_continues_the_tasks_trace_and_only_that_one(spans, monkeypatch):
    from app.workers import worker

    seen = []

    def convert(file_path, conversion_id, socket, converter_type="docling"):
        with trace.get_tracer("t").start_as_current_span("convert_file") as span:
            seen.append(format(span.get_span_context().trace_id, "032x"))

    class Stop(BaseException):
        pass

    class Tasks:
        queue = [{"conversion_id": "a", "file_path": "/tmp/a.pdf", "trace": HEADERS},
                 {"conversion_id": "b", "file_path": "/tmp/b.pdf"}]

        def send_string(self, data): pass
        def poll(self, ms): return 1

        def recv_string(self):
            if not self.queue:
                raise Stop
            return json.dumps(self.queue.pop(0))

    monkeypatch.setattr(worker, "convert_file_to_markdown", convert)
    monkeypatch.setattr(worker, "_Heartbeat", lambda *a: type("H", (), {"start": lambda s: None, "stop": lambda s: None})())
    with pytest.raises(Stop):
        worker._serve(None, Tasks(), None, "", "w1", [None])

    assert seen[0] == TRACE
    assert seen[1] != TRACE          # no trace on the task: its own, not the previous one's
