"""Tests for markdown-api service endpoints."""

import pytest
import json
from pathlib import Path
from fastapi.testclient import TestClient
import tempfile
import shutil


# Mock the ZMQ setup to avoid actual socket binding in tests
@pytest.fixture(autouse=True)
def mock_zmq(monkeypatch):
    """Mock ZMQ context and sockets for testing."""
    from tests.zmq_fakes import FakeContext

    monkeypatch.setattr("zmq.Context", FakeContext)


@pytest.fixture
def test_file(tmp_path):
    """Create a temporary test file."""
    test_file = tmp_path / "test_document.pdf"
    test_file.write_bytes(b"PDF content here")
    return test_file


@pytest.fixture
def client():
    """Create test client."""
    # Import here to avoid ZMQ binding on module load
    from app.api.main import app
    # Entered, so the lifespan starts the listener and dispatcher threads — /health
    # reports 503 without them, as it should for a real pod.
    with TestClient(app) as c:
        yield c


def test_health_endpoint(client):
    """Test /health endpoint returns healthy status."""
    response = client.get("/health")
    
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "healthy"
    assert data["service"] == "markdown-api"


def test_build_id_reports_candidate_exactly_when_set(client, monkeypatch):
    monkeypatch.setenv("FACTORY_RUNTIME_CANDIDATE", "cand-123")
    response = client.get("/build-id")
    assert response.status_code == 200
    assert response.text == "cand-123"


def test_build_id_falls_back_to_commit(client, monkeypatch):
    monkeypatch.delenv("FACTORY_RUNTIME_CANDIDATE", raising=False)
    response = client.get("/build-id")
    assert response.status_code == 200
    assert response.text.strip() and response.text != "cand-123"


def test_convert_endpoint_success(client, test_file):
    """Test /convert endpoint with valid file."""
    response = client.post(
        "/convert",
        json={"file_path": str(test_file)}
    )
    
    assert response.status_code == 200
    data = response.json()
    assert "conversion_id" in data
    assert isinstance(data["conversion_id"], str)
    assert len(data["conversion_id"]) > 0


def test_convert_endpoint_file_not_found(client):
    """Test /convert endpoint with non-existent file."""
    response = client.post(
        "/convert",
        json={"file_path": "/nonexistent/file.pdf"}
    )
    
    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()


def test_get_status_endpoint(client, monkeypatch):
    """Test /convert/{conversion_id} status endpoint."""
    # Mock the status database
    from app.api import main
    test_id = "test-conversion-123"
    main.conversion_status_db[test_id] = "completed"
    
    response = client.get(f"/convert/{test_id}")
    
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "completed"


def test_get_status_not_found(client):
    """Test /convert/{conversion_id} with non-existent ID."""
    response = client.get("/convert/nonexistent-id")
    
    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()


def test_get_converted_file_success(client, tmp_path, monkeypatch):
    """Test /converted/{file_path} endpoint."""
    # Create a mock converted file
    converted_dir = tmp_path / "converted_files"
    converted_dir.mkdir()
    test_file = converted_dir / "test_doc.md"
    test_content = "# Test Document\n\nThis is converted markdown."
    test_file.write_text(test_content)
    
    # Mock os.path.exists and file reading
    monkeypatch.setattr("os.path.exists", lambda p: True)
    monkeypatch.setattr("builtins.open", lambda p, mode, **kwargs: test_file.open(mode, **kwargs))
    
    response = client.get("/converted/test_doc.md")
    
    assert response.status_code == 200
    data = response.json()
    assert "content" in data
    assert data["content"] == test_content


def test_get_converted_file_not_found(client):
    """Test /converted/{file_path} with non-existent file."""
    response = client.get("/converted/nonexistent.md")
    
    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()


def test_conversion_request_validation(client):
    """Test request validation for /convert endpoint."""
    # Neither file_key nor file_path. Both are Optional in the model because the
    # request must carry exactly one, which pydantic cannot express — so this is a
    # 400 from the explicit check rather than a 422 from field validation.
    response = client.post("/convert", json={})
    assert response.status_code == 400
    assert "exactly one" in response.json()["detail"]

    # Both is equally wrong, and for the same reason.
    response = client.post(
        "/convert", json={"file_path": "/tmp/a.pdf", "file_key": "s/raw/a.pdf"}
    )
    assert response.status_code == 400
    
    # Invalid JSON
    response = client.post(
        "/convert",
        data="invalid json",
        headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_conversion_flow_integration(client, test_file, monkeypatch):
    """Test full conversion flow: submit -> poll -> retrieve."""
    # Step 1: Submit conversion
    response = client.post(
        "/convert",
        json={"file_path": str(test_file)}
    )
    assert response.status_code == 200
    conversion_id = response.json()["conversion_id"]
    
    # Step 2: Mock status as completed
    from app.api import main
    main.conversion_status_db[conversion_id] = "completed"
    
    # Check status
    status_response = client.get(f"/convert/{conversion_id}")
    assert status_response.status_code == 200
    assert status_response.json()["status"] == "completed"
    
    # Step 3: Mock converted file
    test_md_content = "# Converted Document"
    monkeypatch.setattr("os.path.exists", lambda p: True)
    
    def mock_open(path, mode, **kwargs):
        from io import StringIO
        return StringIO(test_md_content)
    
    monkeypatch.setattr("builtins.open", mock_open)
    
    # Retrieve converted content
    content_response = client.get(f"/converted/{test_file.name}")
    assert content_response.status_code == 200
    assert content_response.json()["content"] == test_md_content


def test_multiple_concurrent_conversions(client, tmp_path):
    """Test handling multiple conversion requests."""
    # Create multiple test files
    files = []
    for i in range(5):
        test_file = tmp_path / f"doc_{i}.pdf"
        test_file.write_bytes(f"PDF content {i}".encode())
        files.append(test_file)
    
    # Submit multiple conversions
    conversion_ids = []
    for test_file in files:
        response = client.post(
            "/convert",
            json={"file_path": str(test_file)}
        )
        assert response.status_code == 200
        conversion_ids.append(response.json()["conversion_id"])
    
    # Verify all IDs are unique
    assert len(conversion_ids) == len(set(conversion_ids))
    assert all(len(cid) > 0 for cid in conversion_ids)


def test_capabilities_endpoint(client):
    """Test /capabilities endpoint returns registered converters."""
    response = client.get("/capabilities")
    
    assert response.status_code == 200
    data = response.json()
    
    # Verify response structure
    assert "converters" in data
    converters = data["converters"]
    assert isinstance(converters, list)
    assert len(converters) > 0
    
    # Verify expected converters are present
    converter_names = [c["name"] for c in converters]
    assert "pymupdf" in converter_names
    assert "markitdown" in converter_names
    assert "vlm" in converter_names
    assert "docling" in converter_names
    
    # Verify each converter has required fields
    for converter in converters:
        assert "name" in converter
        assert "label" in converter
        assert "description" in converter
        assert isinstance(converter["name"], str)
        assert isinstance(converter["label"], str)
        assert isinstance(converter["description"], str)
        assert len(converter["name"]) > 0
        assert len(converter["label"]) > 0


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


def test_debug_convert_creates_a_missing_converted_dir(client, tmp_path, monkeypatch):
    """A fresh volume (OCP PVC) has no .cache/converted_files yet; only the worker used
    to create it, so /debug/convert raised FileNotFoundError writing the upload."""
    import app.api.main as main

    missing = tmp_path / "pvc" / ".cache" / "converted_files"
    monkeypatch.setattr(main.settings, "CONVERTED_FILES_DIR", str(missing))
    # Other tests clear the get_settings cache; pin the accessor to the object patched above.
    monkeypatch.setattr("app.config.get_settings", lambda: main.settings)

    def no_worker(task):  # stop right after the upload is written
        raise main.WorkerUnavailable()

    monkeypatch.setattr(main, "enqueue_task", no_worker)
    r = client.post("/debug/convert", files={"file": ("doc.pdf", b"%PDF-1.4 test", "application/pdf")})
    assert r.status_code != 500
    assert missing.is_dir()
    # No worker took it, so the temporary upload is not left behind.
    assert not (missing / "debug_doc.pdf").exists()


def test_debug_convert_without_waiting_returns_the_id_at_once(monkeypatch, tmp_path):
    """The UI polls instead of holding one request open for minutes (OCP Routes cut at 30 s)."""
    from fastapi.testclient import TestClient
    import app.api.main as m

    monkeypatch.setattr(m, "get_converted_files_dir", lambda: tmp_path)
    monkeypatch.setattr(m, "enqueue_task", lambda task: None)
    client = TestClient(m.app)
    r = client.post("/debug/convert", files={"file": ("big.pdf", b"%PDF-1.4 x")}, data={"wait": "false"})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "pending" and body["conversion_id"]
    s = client.get(f"/convert/{body['conversion_id']}").json()
    assert s["status"] == "pending" and "elapsed_seconds" in s


def test_debug_convert_does_not_wait_by_default(monkeypatch, tmp_path):
    """A caller that leaves `wait` out must not hold the request for the whole
    conversion — an OCP Route would cut it at 30 s."""
    from fastapi.testclient import TestClient
    import app.api.main as m

    monkeypatch.setattr(m, "get_converted_files_dir", lambda: tmp_path)
    monkeypatch.setattr(m, "enqueue_task", lambda task: None)

    async def no_polling(_seconds):  # the wait loop would sleep; fail instead of hanging
        raise AssertionError("/debug/convert waited although wait was not sent")

    monkeypatch.setattr(m.asyncio, "sleep", no_polling)
    r = TestClient(m.app).post("/debug/convert", files={"file": ("big.pdf", b"%PDF-1.4 x")})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "pending" and body["conversion_id"]


def test_worker_updates_keep_the_request_details():
    """A polling caller fetches the result after the worker reported: the filename and
    start time recorded at upload must survive the worker's status messages."""
    import app.api.main as m

    cid = "keep-1"
    m.conversion_details_db[cid] = {"filename": "big.pdf", "file_size": 3, "started_at": 1.0}
    m._apply_result({"conversion_id": cid, "status": "processing"})
    m._apply_result({"conversion_id": cid, "status": "completed"})
    d = m.conversion_details_db[cid]
    assert d["filename"] == "big.pdf" and d["started_at"] == 1.0 and d["status"] == "completed"


def test_health_live_answers_without_checking_anything(client):
    response = client.get("/health/live")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "alive" and body["service"] == "markdown-api" and "start" in body


def test_health_ready_follows_the_worker_threads(client, monkeypatch):
    import app.api.main as main
    assert client.get("/health/ready").status_code == 200
    monkeypatch.setattr(main, "_threads_alive", lambda: False)
    response = client.get("/health/ready")
    assert response.status_code == 503
    assert response.json()["status"] == "not_ready"
    assert response.json()["checks"] == {"dispatch": False}
    # liveness must not follow: a restart is not the fix for a probe that waits
    assert client.get("/health/live").status_code == 200


def test_old_health_is_unchanged_but_marked_deprecated(client):
    """Preprod probes still point at /health: same answer, plus the Deprecation header."""
    old = client.get("/health")
    assert old.status_code == 200
    assert old.headers["deprecation"] == "true"
    assert "deprecation" not in client.get("/health/ready").headers


def test_probe_paths_need_no_internal_token(client, monkeypatch):
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", "secret")
    for path in ("/health", "/health/live", "/health/ready"):
        assert client.get(path).status_code == 200, path
    assert client.get("/convert/x").status_code == 403
