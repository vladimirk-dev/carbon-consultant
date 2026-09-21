import asyncio
import logging
import time
from pathlib import Path

from openai import BadRequestError, PermissionDeniedError

from app.config import Settings
from app.db import Database
from app.locking import process_lock
from app.openai_gateway import InvalidDocument, OpenAIGateway

logger = logging.getLogger(__name__)


class Worker:
    def __init__(self, db: Database, gateway, store_id: str):
        self.db, self.gateway, self.store_id = db, gateway, store_id

    async def run_once(self) -> bool:
        job = self.db.claim_job()
        if job is None:
            return False
        try:
            doc = self.db.document(job["document_id"])
            if job["kind"] == "delete":
                # Search by our unique name too, covering an upload whose reply was lost.
                ids = set(await self.gateway.find_upload(doc["remote_name"]))
                if doc["file_id"]:
                    ids.add(doc["file_id"])
                for file_id in ids:
                    await self.gateway.detach(self.store_id, file_id)
                    await self.gateway.delete_file(file_id)
                Path(doc["path"]).unlink(missing_ok=True)
                self.db.mark_deleted(doc["id"])
            elif not doc["deleted"]:
                self.db.mark_processing(doc["id"])
                if not doc["file_id"]:
                    file_id = await self.gateway.upload(doc)
                    self.db.record_file(doc["id"], file_id)
                doc = self.db.document(doc["id"])
                if not doc["deleted"]:
                    await self.gateway.index(self.store_id, doc)
                    # Atomic guard prevents activation if deletion happened during indexing.
                    self.db.mark_ready(doc["id"])
            self.db.finish_job(job["id"])
        except Exception as exc:
            permanent = isinstance(exc, (InvalidDocument, BadRequestError, PermissionDeniedError, FileNotFoundError))
            if isinstance(exc, InvalidDocument):
                message = str(exc)
            elif permanent:
                message = "Не удалось обработать документ. Проверьте файл и настройки OpenAI, затем повторите попытку."
            else:
                message = "Сервис обработки временно недоступен. Повторная попытка выполняется автоматически."
            self.db.fail_job(job, message, permanent)
            logger.warning("Document job failed job_id=%s kind=%s error_type=%s", job["id"], job["kind"], type(exc).__name__)
        return True


async def run_worker(settings: Settings) -> None:
    settings.prepare()
    db = Database(settings.data_dir)
    with process_lock(settings.data_dir.resolve() / "worker.lock"):
        gateway = OpenAIGateway(settings)
        try:
            store_id = await gateway.ensure_store(db)
            db.recover_jobs()
            worker = Worker(db, gateway, store_id)
            logger.info("Document worker started")
            while True:
                db.set_meta("worker_heartbeat", str(time.time()))
                if not await worker.run_once():
                    await asyncio.sleep(settings.worker_poll_seconds)
        finally:
            await gateway.close()
