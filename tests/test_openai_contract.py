import json

import httpx
import pytest
from openai import AsyncOpenAI

from app.openai_gateway import InvalidDocument, OpenAIGateway
from tests.conftest import new_doc, result_response


def fake_client(handler):
    return AsyncOpenAI(api_key="test-key", base_url="https://api.test/v1", max_retries=0,
                       http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_response_and_transcription_use_real_sdk(settings, db, document, tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path == "/v1/responses":
            body = json.loads(request.content)
            assert body["model"] == "gpt-5.6"
            assert body["store"] is False
            assert body["tool_choice"] == {"type": "file_search"}
            assert body["include"] == ["file_search_call.results"]
            assert body["tools"][0]["filters"] == {"type": "in", "key": "document_id", "value": [document["id"]]}
            response = result_response(document["file_id"])
            response.update(id="resp-test", object="response", created_at=1, model="gpt-5.6")
            return httpx.Response(200, json=response)
        assert request.url.path == "/v1/audio/transcriptions"
        assert b"gpt-4o-mini-transcribe" in request.content
        assert b'filename="input.wav"' in request.content
        return httpx.Response(200, json={"text": "Вопрос по-русски"})

    gateway = OpenAIGateway(settings, fake_client(handler))
    try:
        result = await gateway.response("vs-test", [document], [], "Вопрос?")
        assert result["output"][0]["results"][0]["file_id"] == document["file_id"]
        audio = tmp_path / "input.wav"
        audio.write_bytes(b"test audio")
        assert await gateway.transcribe(audio) == "Вопрос по-русски"
    finally:
        await gateway.close()
    assert len(requests) == 2


async def test_store_upload_index_and_delete_contract(settings, db):
    doc = new_doc(db, settings)
    attachment = False
    uploaded = False
    requests = []

    def handler(request):
        nonlocal attachment, uploaded
        path = request.url.path
        requests.append((request.method, path))
        if path == "/v1/vector_stores":
            if request.method == "GET":
                return httpx.Response(200, json={"object": "list", "data": [], "has_more": False})
            assert json.loads(request.content)["metadata"]["installation_id"] == db.meta("installation_id")
            return httpx.Response(200, json={"id": "vs-created", "object": "vector_store", "created_at": 1})
        if path == "/v1/files":
            if request.method == "GET":
                return httpx.Response(200, json={"object": "list", "data": [], "has_more": False})
            assert not uploaded
            uploaded = True
            assert doc["remote_name"].encode() in request.content
            return httpx.Response(200, json={"id": "file-created", "object": "file", "bytes": 100, "created_at": 1, "filename": doc["remote_name"], "purpose": "assistants"})
        if path.endswith("/content"):
            return httpx.Response(200, json={"object": "list", "data": [{"type": "text", "text": "Извлечённый текст"}]})
        if path.endswith("/files") and request.method == "POST":
            assert json.loads(request.content)["attributes"] == {"document_id": doc["id"]}
            attachment = True
            return httpx.Response(200, json={"id": "file-created", "object": "vector_store.file", "created_at": 1, "status": "completed", "vector_store_id": "vs-created"})
        if request.method == "DELETE":
            return httpx.Response(200, json={"id": "file-created", "object": "file.deleted", "deleted": True})
        if attachment:
            return httpx.Response(200, json={"id": "file-created", "object": "vector_store.file", "created_at": 1, "status": "completed", "vector_store_id": "vs-created"})
        return httpx.Response(404, json={"error": {"message": "not found", "type": "invalid_request_error"}})

    gateway = OpenAIGateway(settings, fake_client(handler))
    try:
        store = await gateway.ensure_store(db)
        assert store == "vs-created"
        file_id = await gateway.upload(doc)
        db.record_file(doc["id"], file_id)
        await gateway.index(store, db.document(doc["id"]))
        await gateway.index(store, db.document(doc["id"]))
        await gateway.detach(store, file_id)
        await gateway.delete_file(file_id)
    finally:
        await gateway.close()
    assert requests.count(("POST", "/v1/vector_stores/vs-created/files")) == 1


async def test_empty_extracted_document_is_not_active(settings, db, document):
    def handler(request):
        if request.url.path.endswith("/content"):
            return httpx.Response(200, json={"object": "list", "data": []})
        return httpx.Response(200, json={"id": document["file_id"], "object": "vector_store.file", "status": "completed"})

    gateway = OpenAIGateway(settings, fake_client(handler))
    try:
        with pytest.raises(InvalidDocument, match="не найден текст"):
            await gateway.index("vs-test", document)
    finally:
        await gateway.close()


async def test_uncertain_upload_recovered_and_duplicates_removed(settings, db, document):
    deleted = []

    def handler(request):
        if request.method == "DELETE":
            deleted.append(request.url.path)
            return httpx.Response(200, json={"id": "file-duplicate", "object": "file.deleted", "deleted": True})
        assert request.method == "GET" and request.url.path == "/v1/files"
        return httpx.Response(200, json={"object": "list", "has_more": False, "data": [
            {"id": file_id, "filename": document["remote_name"], "object": "file", "bytes": 1, "created_at": 1, "purpose": "assistants"}
            for file_id in ["file-existing", "file-duplicate"]
        ]})

    gateway = OpenAIGateway(settings, fake_client(handler))
    try:
        assert await gateway.upload(document) == "file-existing"
        assert deleted == ["/v1/files/file-duplicate"]
    finally:
        await gateway.close()
