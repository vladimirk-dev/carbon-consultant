from pathlib import Path

from app.openai_gateway import InvalidDocument
from app.worker import Worker
from tests.conftest import new_doc


async def test_delete_during_upload_never_activates(db, settings, gateway):
    doc = new_doc(db, settings)

    async def upload(_):
        db.delete_document(doc["id"])
        return "file-racing"

    gateway.upload.side_effect = upload
    worker = Worker(db, gateway, "vs-test")
    await worker.run_once()
    assert not db.document(doc["id"])["active"]
    gateway.index.assert_not_awaited()
    await worker.run_once()
    gateway.delete_file.assert_awaited_once_with("file-racing")


async def test_delete_during_indexing_never_activates(db, settings, gateway):
    doc = new_doc(db, settings)
    gateway.index.side_effect = lambda *_: db.delete_document(doc["id"])
    worker = Worker(db, gateway, "vs-test")
    await worker.run_once()
    assert db.document(doc["id"])["status"] == "deleting"
    assert db.snapshot()[1] == []
    await worker.run_once()
    assert db.document(doc["id"])["status"] == "deleted"


async def test_retry_reuses_remote_upload(db, settings, gateway):
    doc = new_doc(db, settings)
    gateway.index.side_effect = InvalidDocument("Нет текста")
    worker = Worker(db, gateway, "vs-test")
    await worker.run_once()
    assert db.document(doc["id"])["status"] == "error"
    db.retry_document(doc["id"])
    gateway.index.side_effect = None
    await worker.run_once()
    gateway.upload.assert_awaited_once()
    assert db.document(doc["id"])["status"] == "ready"


async def test_transient_errors_and_cleanup_retry(db, settings, gateway):
    doc = new_doc(db, settings)
    gateway.upload.side_effect = ConnectionError("secret provider body")
    worker = Worker(db, gateway, "vs-test")
    for _ in range(3):
        await worker.run_once()
        with db.connect() as conn:
            conn.execute("UPDATE jobs SET available_at=0")
    assert db.document(doc["id"])["status"] == "error"
    assert "secret" not in db.document(doc["id"])["error"]
    db.record_file(doc["id"], "file-cleanup")
    db.delete_document(doc["id"])
    gateway.delete_file.side_effect = ConnectionError()
    await worker.run_once()
    assert db.document(doc["id"])["status"] == "deleting"
    assert Path(doc["path"]).exists()
    with db.connect() as conn:
        conn.execute("UPDATE jobs SET available_at=0")
    gateway.delete_file.side_effect = None
    await worker.run_once()
    assert db.document(doc["id"])["status"] == "deleted"


async def test_delete_queued_file_does_not_upload(db, settings, gateway):
    doc = new_doc(db, settings)
    db.delete_document(doc["id"])
    await Worker(db, gateway, "vs-test").run_once()
    gateway.upload.assert_not_awaited()
    assert db.document(doc["id"])["status"] == "deleted"
