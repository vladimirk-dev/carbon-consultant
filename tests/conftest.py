import io
import time
import uuid
import zipfile
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Database
from app.web import create_app


@pytest.fixture
def settings(tmp_path):
    config = Settings(_env_file=None, data_dir=tmp_path, max_document_mb=1)
    config.prepare()
    return config


@pytest.fixture
def db(settings):
    return Database(settings.data_dir)


@pytest.fixture
def web(settings):
    with TestClient(create_app(settings)) as client:
        yield client


def new_doc(db, settings, name="guide.txt", ready=False):
    document_id = uuid.uuid4().hex
    path = settings.uploads_dir / f"{document_id}.txt"
    path.write_text("Ответ: сорок два.", encoding="utf-8")
    doc = {"id": document_id, "name": name, "size": path.stat().st_size,
           "path": str(path), "remote_name": f"{document_id}_{name}", "created_at": time.time()}
    db.add_document(doc, settings.max_documents)
    if ready:
        db.record_file(document_id, f"file-{document_id}")
        db.mark_ready(document_id)
        db.set_meta("vector_store_id", "vs-test")
    return db.document(document_id)


@pytest.fixture
def document(db, settings):
    return new_doc(db, settings, ready=True)


def result_response(file_id, text="Ответ: сорок два."):
    return {"status": "completed", "output": [
        {"type": "file_search_call", "status": "completed", "results": [{"file_id": file_id, "text": "Ответ: сорок два."}]},
        {"type": "message", "content": [{"type": "output_text", "text": text,
            "annotations": [{"type": "file_citation", "file_id": file_id}]}]},
    ]}


@pytest.fixture
def gateway():
    fake = AsyncMock()
    fake.find_upload.return_value = []
    fake.upload.return_value = "file-upload"
    fake.index.return_value = None
    fake.transcribe.return_value = "Какой ответ?"
    return fake


def docx_bytes():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", "<document><p>Ответ</p></document>")
    return buffer.getvalue()
