from pathlib import Path

import pytest

from app.db import Database
from app.worker import Worker
from tests.conftest import docx_bytes


@pytest.mark.parametrize("name,content", [
    ("notes.txt", "Привет".encode()),
    ("notes.txt", "Привет".encode("utf-16")),
    ("notes.txt", b"plain ASCII"),
    ("report.pdf", b"%PDF-1.7\ncontent"),
    ("report.doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1content"),
    ("report.docx", docx_bytes()),
], ids=["utf8", "utf16", "ascii", "pdf", "doc", "docx"])
def test_supported_uploads(web, settings, name, content):
    response = web.post("/api/documents", files={"files": (name, content)})
    assert response.status_code == 207
    result = response.json()["results"][0]
    assert result["ok"]
    doc = web.app.state.db.document(result["document"]["id"])
    assert doc["status"] == "queued" and not doc["active"]
    assert Path(doc["path"]).exists()
    if name.endswith(".txt"):
        assert Path(doc["path"]).read_text(encoding="utf-8") in {"Привет", "plain ASCII"}


@pytest.mark.parametrize("name,content", [
    ("bad.exe", b"content"), ("empty.txt", b""), ("fake.pdf", b"not PDF"),
    ("fake.doc", b"not DOC"), ("fake.docx", b"not ZIP"), ("binary.txt", b"\xff\x00"),
    ("empty.txt", b"  \n"), ("large.txt", b"x"*(1024*1024+1)),
], ids=["extension", "empty", "fake-pdf", "fake-doc", "fake-docx", "binary", "whitespace", "oversize"])
def test_invalid_uploads_leave_no_files(web, settings, name, content):
    result = web.post("/api/documents", files={"files": (name, content)}).json()["results"][0]
    assert not result["ok"]
    assert web.get("/api/documents").json()["documents"] == []
    assert list(settings.uploads_dir.iterdir()) == []


def test_batch_partial_success_and_safe_filename(web):
    response = web.post("/api/documents", files=[
        ("files", ("../../hello.txt", b"hello")),
        ("files", ("invalid.bin", b"hello")),
    ])
    results = response.json()["results"]
    assert results[0]["ok"] and not results[1]["ok"]
    assert results[0]["document"]["name"] == "hello.txt"


def test_count_and_body_limits(web, settings):
    assert web.post("/api/documents", files=[("files", (f"{i}.txt", b"a")) for i in range(21)]).status_code == 400
    assert web.post("/api/documents", content=b"x", headers={"Content-Length": str(22*1024*1024)}).status_code == 413
    settings.max_documents = 1
    assert web.post("/api/documents", files={"files": ("one.txt", b"a")}).json()["results"][0]["ok"]
    assert not web.post("/api/documents", files={"files": ("two.txt", b"a")}).json()["results"][0]["ok"]
    assert len(list(settings.uploads_dir.iterdir())) == 1


async def test_full_document_lifecycle(web, settings, gateway):
    doc_id = web.post("/api/documents", files={"files": ("guide.txt", b"hello")}).json()["results"][0]["document"]["id"]
    assert web.patch(f"/api/documents/{doc_id}", json={"active": True}).status_code == 409
    db = web.app.state.db
    worker = Worker(db, gateway, "vs-test")
    await worker.run_once()
    assert db.document(doc_id)["active"]
    revision, docs = db.snapshot()
    assert len(docs) == 1
    db.save_turn(1, revision, "hi", "hello", 10)
    assert web.patch(f"/api/documents/{doc_id}", json={"active": False}).status_code == 200
    assert db.snapshot()[1] == []
    assert db.history(1, revision) == []
    assert web.patch(f"/api/documents/{doc_id}", json={"active": True}).status_code == 200
    assert len(db.snapshot()[1]) == 1
    assert web.delete(f"/api/documents/{doc_id}").status_code == 202
    assert db.snapshot()[1] == []
    await worker.run_once()
    assert db.document(doc_id)["status"] == "deleted"
    assert not Path(db.document(doc_id)["path"]).exists()
    gateway.delete_file.assert_awaited_once_with("file-upload")
    assert web.delete(f"/api/documents/{doc_id}").status_code == 202
    assert not await worker.run_once()


def test_strict_activity_and_missing_document(web):
    assert web.patch("/api/documents/nope", json={"active": True}).status_code == 404
    assert web.patch("/api/documents/nope", json={"active": "false"}).status_code == 422
    assert web.post("/api/documents", data={"files": "not a file"}).status_code == 400


def test_page_health_and_state_survive_restart(web, settings):
    assert web.get("/").status_code == 200
    assert web.get("/static/app.js").status_code == 200
    assert web.get("/health").json()["status"] == "ok"
    doc_id = web.post("/api/documents", files={"files": ("guide.txt", b"hello")}).json()["results"][0]["document"]["id"]
    other = Database(settings.data_dir)
    assert other.document(doc_id)["status"] == "queued"
    job = other.claim_job()
    assert job is not None
    restarted = Database(settings.data_dir)
    restarted.recover_jobs()
    assert restarted.claim_job()["id"] == job["id"]


def test_data_directory_can_move_between_local_and_container(settings, db, tmp_path):
    import shutil
    import sqlite3

    from tests.conftest import new_doc

    doc = new_doc(db, settings)
    target = tmp_path / "moved-data"
    target.mkdir()
    with db.connect() as source, sqlite3.connect(target / "knowledge.sqlite3") as destination:
        source.backup(destination)
    shutil.copytree(settings.uploads_dir, target / "uploads")
    moved = Database(target)
    assert Path(moved.document(doc["id"])["path"]).exists()
    assert str(target) in moved.document(doc["id"])["path"]
