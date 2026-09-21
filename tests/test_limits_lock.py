import httpx
import pytest
import starlette.formparsers

from app.locking import process_lock
from app.web import create_app


async def test_chunked_body_limit_closes_parser_files(settings, monkeypatch):
    settings.max_batch_files = 1
    app = create_app(settings)
    opened = []
    original = starlette.formparsers.SpooledTemporaryFile

    def spooled(*args, **kwargs):
        file = original(*args, **kwargs)
        opened.append(file)
        return file

    monkeypatch.setattr(starlette.formparsers, "SpooledTemporaryFile", spooled)

    async def body():
        yield b'--boundary\r\nContent-Disposition: form-data; name="files"; filename="large.txt"\r\nContent-Type: text/plain\r\n\r\n'
        for _ in range(3):
            yield b"x"*(1024*1024)
        yield b"\r\n--boundary--\r\n"

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        result = await client.post("/api/documents", content=body(), headers={"Content-Type": "multipart/form-data; boundary=boundary"})
    assert result.status_code == 413
    assert opened and all(file.closed for file in opened)
    assert app.state.db.documents() == []


def test_exclusive_process_lock_is_released(tmp_path):
    path = tmp_path / "worker.lock"
    with process_lock(path), pytest.raises(RuntimeError, match="уже запущен"), process_lock(path):
        pass
    with process_lock(path):
        pass
