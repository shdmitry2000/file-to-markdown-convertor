"""A /debug/convert upload is one person's: the Conversion test and Space Lab's attached documents.

Found in the 1.7.7.4 security review: the upload was stored as debug_<file name>, so of two
people sending contract.docx at once, the first got the second's document; and any signed-in
person could read any result by the id the queue listed.
"""

import pytest
from fastapi.testclient import TestClient

ALICE, BOB = {"x-conversion-owner": "alice"}, {"x-conversion-owner": "bob"}


@pytest.fixture(autouse=True)
def mock_zmq(monkeypatch):
    from tests.zmq_fakes import FakeContext

    monkeypatch.setattr("zmq.Context", FakeContext)


@pytest.fixture
def api(tmp_path, monkeypatch):
    from app.api import main

    monkeypatch.setattr(main.settings, "CONVERTED_FILES_DIR", str(tmp_path))
    monkeypatch.setattr(main, "get_converted_files_dir", lambda: tmp_path)
    for name in ("conversion_status_db", "conversion_details_db", "pending_conversions_db",
                 "active_conversions_db", "conversion_waiters", "last_polled_at", "_output_readers"):
        monkeypatch.setattr(main, name, {})
    queued: list[dict] = []
    monkeypatch.setattr(main, "enqueue_task", queued.append)
    with TestClient(main.app) as c:
        yield c, main, tmp_path, queued


def _upload(client, body, headers=None, name="contract.docx"):
    return client.post("/debug/convert", files={"file": (name, body)}, headers=headers or {}).json()["conversion_id"]


def _finish(main, out, cid, text, output="a" * 32 + ".md"):
    (out / output).write_text(text, encoding="utf-8")
    main._apply_result({"conversion_id": cid, "status": "completed", "output_file": output})


def test_two_uploads_of_one_name_keep_their_own_bytes(api):
    client, _main, _out, queued = api
    _upload(client, b"alice's", ALICE)
    _upload(client, b"bob's", BOB)
    assert [open(t["file_path"], "rb").read() for t in queued] == [b"alice's", b"bob's"]
    assert [t["source_name"] for t in queued] == ["contract.docx"] * 2, "the output's header names the original"
    assert all(t["file_path"].endswith(".docx") for t in queued), "the converters choose by extension"


def test_only_the_owner_reads_the_status_and_the_result(api):
    client, main, out, _queued = api
    cid = _upload(client, b"x", ALICE)
    _finish(main, out, cid, "secret")
    for path in (f"/convert/{cid}", f"/debug/conversion/{cid}/result"):
        assert client.get(path, headers=BOB).status_code == 404, path
        assert client.get(path).status_code == 404, f"{path}: a caller that names nobody"
    assert client.get(f"/convert/{cid}", headers=ALICE).json()["status"] == "completed"
    assert client.get(f"/debug/conversion/{cid}/result", headers=ALICE).json()["markdown_content"] == "secret"


def test_a_person_cannot_read_an_ingest_and_the_service_still_can(api):
    client, main, out, _queued = api
    main.conversion_status_db["ingest"] = "pending"
    _finish(main, out, "ingest", "a space's document")
    for path in ("/convert/ingest", "/debug/conversion/ingest/result"):
        assert client.get(path, headers=BOB).status_code == 404, path
    assert client.get("/convert/ingest").json()["status"] == "completed"
    assert client.get("/convert/ingest/content").json()["content"] == "a space's document"


def test_a_result_is_deleted_once_it_is_read(api):
    client, main, out, _queued = api
    cid = _upload(client, b"x", ALICE)
    _finish(main, out, cid, "secret")
    assert client.get(f"/debug/conversion/{cid}/result", headers=ALICE).status_code == 200
    assert list(out.iterdir()) == [], "neither the upload nor the text stays"
    assert client.get(f"/debug/conversion/{cid}/result", headers=ALICE).status_code == 404


def test_the_same_bytes_in_two_jobs_share_a_file_until_both_have_read_it(api):
    client, main, out, _queued = api
    a, b = _upload(client, b"same", ALICE), _upload(client, b"same", BOB)
    for cid in (a, b):
        _finish(main, out, cid, "text")
    assert client.get(f"/debug/conversion/{a}/result", headers=ALICE).status_code == 200
    assert client.get(f"/debug/conversion/{a}/result", headers=ALICE).status_code == 404
    assert client.get(f"/debug/conversion/{b}/result", headers=BOB).json()["markdown_content"] == "text"
    assert list(out.iterdir()) == []


def test_a_result_is_never_looked_up_by_file_name(api):
    client, main, out, _queued = api
    cid = _upload(client, b"x", ALICE)
    (out / "contract.md").write_text("somebody else's", encoding="utf-8")
    main._apply_result({"conversion_id": cid, "status": "completed"})
    assert client.get(f"/debug/conversion/{cid}/result", headers=ALICE).status_code == 404
