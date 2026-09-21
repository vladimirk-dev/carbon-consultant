import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, StrictBool
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException

from app.config import Settings
from app.db import Database, StateError
from app.documents import accept_upload

STATIC = Path(__file__).parent / "static"


class BodyTooLarge(MultiPartException):
    pass


class UploadSizeLimit:
    def __init__(self, app, max_bytes: int):
        self.app, self.max_bytes = app, max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != "/api/documents":
            return await self.app(scope, receive, send)
        consumed = 0

        async def limited_receive():
            nonlocal consumed
            message = await receive()
            consumed += len(message.get("body", b""))
            if consumed > self.max_bytes:
                scope["upload_too_large"] = True
                # MultiPartParser closes spooled files when this exception is raised.
                raise BodyTooLarge("Слишком большой объём загрузки.")
            return message

        try:
            headers = dict(scope.get("headers", []))
            if int(headers.get(b"content-length", b"0")) > self.max_bytes:
                raise BodyTooLarge("Слишком большой объём загрузки.")
            await self.app(scope, limited_receive, send)
        except BodyTooLarge:
            await JSONResponse({"detail": "Слишком большой объём загрузки."}, status_code=413)(scope, receive, send)


class Activity(BaseModel):
    model_config = ConfigDict(extra="forbid")
    active: StrictBool


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    settings.prepare()
    db = Database(settings.data_dir)

    @asynccontextmanager
    async def lifespan(app):
        yield

    app = FastAPI(title="Общая база знаний", lifespan=lifespan)
    app.state.db, app.state.settings = db, settings
    app.add_middleware(UploadSizeLimit, max_bytes=(settings.max_document_mb * settings.max_batch_files + 1) * 1024 * 1024)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.exception_handler(StateError)
    async def state_error(request: Request, exc: StateError):
        return JSONResponse({"detail": str(exc)}, status_code=exc.status_code)

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/health")
    def health():
        revision = db.meta("revision")
        heartbeat = float(db.meta("worker_heartbeat") or 0)
        return {
            "status": "ok", "revision": int(revision),
            "openai_configured": bool(settings.openai_api_key.strip()),
            "telegram_configured": bool(settings.telegram_bot_token.strip()),
            "vector_store_ready": bool(db.meta("vector_store_id")),
            "worker_recent": time.time() - heartbeat < settings.index_timeout_seconds + 120,
        }

    @app.get("/api/config")
    def public_config():
        return {
            "max_document_mb": settings.max_document_mb,
            "max_batch_files": settings.max_batch_files,
            "max_documents": settings.max_documents,
        }

    @app.get("/api/documents")
    def list_documents():
        return {"documents": [{**doc, "active": bool(doc["active"])} for doc in db.documents()]}

    @app.post("/api/documents", status_code=207, openapi_extra={
        "requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
            "type": "object", "required": ["files"], "properties": {
                "files": {"type": "array", "items": {"type": "string", "format": "binary"}},
            },
        }}}},
    })
    async def upload_documents(request: Request):
        # Parse the multipart ourselves to cap part count and close every temporary file.
        try:
            async with request.form(max_files=settings.max_batch_files, max_fields=0) as form:
                files = form.getlist("files")
                if not files or any(key != "files" for key in form):
                    raise HTTPException(422, "Передайте файлы в поле files.")
                if any(not isinstance(file, UploadFile) for file in files):
                    raise HTTPException(422, "Поле files должно содержать файлы.")
                results = []
                for file in files:
                    try:
                        results.append({"ok": True, "document": await accept_upload(file, settings, db)})
                    except StateError as exc:
                        results.append({"ok": False, "name": file.filename, "error": str(exc), "status_code": exc.status_code})
                return {"results": results}
        except BodyTooLarge:
            raise HTTPException(413, "Слишком большой объём загрузки.") from None
        except StarletteHTTPException as exc:
            if request.scope.get("upload_too_large"):
                raise HTTPException(413, "Слишком большой объём загрузки.") from None
            if exc.status_code == 400:
                raise HTTPException(400, f"Некорректная загрузка: не более {settings.max_batch_files} файлов, только поле files.") from None
            raise

    @app.patch("/api/documents/{document_id}")
    def set_activity(document_id: str, body: Activity):
        db.set_active(document_id, body.active)
        return {"id": document_id, "active": body.active}

    @app.delete("/api/documents/{document_id}", status_code=202)
    def delete_document(document_id: str):
        db.delete_document(document_id)
        return {"id": document_id, "status": "deleting"}

    @app.post("/api/documents/{document_id}/retry", status_code=202)
    def retry_document(document_id: str):
        db.retry_document(document_id)
        return {"id": document_id, "status": "queued"}

    return app
