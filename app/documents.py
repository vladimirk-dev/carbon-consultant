import codecs
import time
import uuid
import zipfile
from pathlib import Path

from fastapi import UploadFile

from app.config import Settings
from app.db import Database, StateError

SUPPORTED_DOCUMENTS = {".pdf", ".txt", ".doc", ".docx"}


def safe_name(name: str) -> str:
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if c.isprintable() and c not in '<>:"|?*')
    if not name or len(name) > 160:
        raise StateError("Название файла должно содержать от 1 до 160 символов.", 422)
    return name


def validate_document(path: Path, extension: str) -> None:
    with path.open("rb") as handle:
        header = handle.read(1024)
    if extension == ".pdf" and b"%PDF-" not in header:
        raise StateError("Файл не похож на PDF.", 422)
    if extension == ".doc" and not header.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        raise StateError("Файл не похож на документ DOC.", 422)
    if extension == ".docx":
        try:
            with zipfile.ZipFile(path) as archive:
                if "word/document.xml" not in archive.namelist():
                    raise StateError("Файл не похож на документ DOCX.", 422)
        except (zipfile.BadZipFile, OSError) as exc:
            raise StateError("Не удалось прочитать DOCX.", 422) from exc
    if extension == ".txt":
        raw = path.read_bytes()
        try:
            encoding = "utf-16" if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig"
            text = raw.decode(encoding)
        except UnicodeError as exc:
            raise StateError("TXT должен быть в UTF-8, UTF-16 с BOM или ASCII.", 422) from exc
        if not text.strip() or "\x00" in text:
            raise StateError("TXT не содержит читаемого текста.", 422)
        path.write_bytes(text.encode("utf-8"))


async def accept_upload(upload: UploadFile, settings: Settings, db: Database) -> dict:
    name = safe_name(upload.filename or "")
    extension = Path(name).suffix.lower()
    if extension not in SUPPORTED_DOCUMENTS:
        raise StateError("Поддерживаются PDF, TXT, DOC и DOCX.", 422)
    document_id = uuid.uuid4().hex
    part = settings.uploads_dir / f"{document_id}.part"
    target = settings.uploads_dir / f"{document_id}{extension}"
    saved = False
    try:
        size = 0
        with part.open("xb") as handle:
            while chunk := await upload.read(1024 * 1024):
                size += len(chunk)
                if size > settings.max_document_mb * 1024 * 1024:
                    raise StateError(f"Файл превышает {settings.max_document_mb} МБ.", 413)
                handle.write(chunk)
        if size == 0:
            raise StateError("Нельзя загрузить пустой файл.", 422)
        validate_document(part, extension)
        if part.stat().st_size > settings.max_document_mb * 1024 * 1024:
            raise StateError("Файл после преобразования кодировки превышает допустимый размер.", 413)
        part.replace(target)
        doc = {
            "id": document_id, "name": name, "size": size, "path": str(target),
            "remote_name": f"{document_id}_{name}", "created_at": time.time(),
        }
        db.add_document(doc, settings.max_documents)
        saved = True
        return {"id": document_id, "name": name, "status": "queued", "active": False}
    finally:
        part.unlink(missing_ok=True)
        if not saved:
            target.unlink(missing_ok=True)
