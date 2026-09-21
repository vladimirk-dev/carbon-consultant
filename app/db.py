import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


class StateError(Exception):
    def __init__(self, message: str, status_code: int = 409):
        super().__init__(message)
        self.status_code = status_code


class Database:
    def __init__(self, data_dir: Path):
        self.path = data_dir.resolve() / "knowledge.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                INSERT OR IGNORE INTO meta VALUES ('revision', '0');
                CREATE TABLE IF NOT EXISTS documents (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, size INTEGER NOT NULL,
                    path TEXT NOT NULL, remote_name TEXT NOT NULL,
                    created_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
                    active INTEGER NOT NULL DEFAULT 0, file_id TEXT,
                    error TEXT, deleted INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    document_id TEXT NOT NULL REFERENCES documents(id), kind TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued', attempts INTEGER NOT NULL DEFAULT 0,
                    available_at REAL NOT NULL DEFAULT 0,
                    UNIQUE(document_id, kind)
                );
                CREATE TABLE IF NOT EXISTS history (
                    user_id INTEGER PRIMARY KEY, revision INTEGER NOT NULL, messages TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS requests (user_id INTEGER NOT NULL, created_at REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS requests_time ON requests(created_at);
            """)
            conn.execute("INSERT OR IGNORE INTO meta VALUES ('installation_id', ?)", (uuid.uuid4().hex,))

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    @contextmanager
    def transaction(self):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def meta(self, key: str) -> str | None:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self.connect() as conn:
            conn.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    @staticmethod
    def bump(conn) -> None:
        conn.execute("UPDATE meta SET value=CAST(value AS INTEGER)+1 WHERE key='revision'")
        conn.execute("DELETE FROM history")

    @staticmethod
    def enqueue(conn, document_id: str, kind: str) -> None:
        conn.execute("""INSERT INTO jobs(document_id, kind) VALUES (?, ?)
            ON CONFLICT(document_id, kind) DO UPDATE SET
            status='queued', attempts=0, available_at=0""", (document_id, kind))

    def add_document(self, doc: dict, limit: int) -> None:
        # Keep the DB portable between local runs and Docker's /data mount.
        doc = {**doc, "path": Path(doc["path"]).resolve().relative_to(self.path.parent).as_posix()}
        with self.transaction() as conn:
            count = conn.execute("SELECT COUNT(*) FROM documents WHERE deleted=0").fetchone()[0]
            if count >= limit:
                raise StateError(f"В базе уже {limit} документов. Удалите лишние.")
            conn.execute("""INSERT INTO documents(id, name, size, path, remote_name, created_at)
                VALUES (:id, :name, :size, :path, :remote_name, :created_at)""", doc)
            self.enqueue(conn, doc["id"], "index")

    def documents(self) -> list[dict]:
        with self.connect() as conn:
            return [dict(r) for r in conn.execute("""SELECT id, name, size, created_at,
                status, active, error FROM documents WHERE status!='deleted' ORDER BY created_at DESC""")]

    def document(self, document_id: str) -> dict:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()
            if not row:
                raise StateError("Документ не найден.", 404)
            doc = dict(row)
            doc["path"] = str(self.path.parent / doc["path"])
            return doc

    def set_active(self, document_id: str, active: bool) -> None:
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()
            if not row or row["deleted"]:
                raise StateError("Документ не найден.", 404)
            if row["status"] != "ready":
                raise StateError("Сначала дождитесь успешной обработки документа.")
            if bool(row["active"]) != active:
                conn.execute("UPDATE documents SET active=? WHERE id=?", (active, document_id))
                self.bump(conn)

    def delete_document(self, document_id: str) -> None:
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()
            if not row:
                raise StateError("Документ не найден.", 404)
            if row["deleted"]:
                return
            conn.execute("UPDATE documents SET active=0, deleted=1, status='deleting', error=NULL WHERE id=?", (document_id,))
            conn.execute("UPDATE jobs SET status='done' WHERE document_id=? AND kind='index' AND status='queued'", (document_id,))
            self.enqueue(conn, document_id, "delete")
            self.bump(conn)

    def retry_document(self, document_id: str) -> None:
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()
            if not row or row["deleted"]:
                raise StateError("Документ не найден.", 404)
            if row["status"] != "error":
                raise StateError("Повторная обработка доступна только после ошибки.")
            conn.execute("UPDATE documents SET status='queued', error=NULL WHERE id=?", (document_id,))
            self.enqueue(conn, document_id, "index")

    def record_file(self, document_id: str, file_id: str) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE documents SET file_id=? WHERE id=?", (file_id, document_id))

    def mark_processing(self, document_id: str) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE documents SET status='processing', error=NULL WHERE id=? AND deleted=0", (document_id,))

    def mark_ready(self, document_id: str) -> bool:
        with self.transaction() as conn:
            updated = conn.execute("UPDATE documents SET status='ready', active=1, error=NULL WHERE id=? AND deleted=0 AND status!='ready'", (document_id,)).rowcount
            if updated:
                self.bump(conn)
            return bool(updated)

    def mark_deleted(self, document_id: str) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE documents SET status='deleted', error=NULL WHERE id=?", (document_id,))

    def snapshot(self) -> tuple[int, list[dict]]:
        with self.connect() as conn:
            conn.execute("BEGIN")
            revision = int(conn.execute("SELECT value FROM meta WHERE key='revision'").fetchone()[0])
            docs = [dict(r) for r in conn.execute("SELECT id, file_id, name FROM documents WHERE active=1 AND status='ready' AND deleted=0")]
            return revision, docs

    def history(self, user_id: int, revision: int) -> list[dict]:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM history WHERE user_id=? AND revision=?", (user_id, revision)).fetchone()
            return json.loads(row["messages"]) if row else []

    def save_turn(self, user_id: int, revision: int, question: str, answer: str, pairs: int) -> bool:
        with self.transaction() as conn:
            current = int(conn.execute("SELECT value FROM meta WHERE key='revision'").fetchone()[0])
            if current != revision:
                return False
            row = conn.execute("SELECT messages FROM history WHERE user_id=? AND revision=?", (user_id, revision)).fetchone()
            messages = json.loads(row[0]) if row else []
            messages.extend([{"role": "user", "content": question}, {"role": "assistant", "content": answer}])
            conn.execute("INSERT OR REPLACE INTO history VALUES (?, ?, ?)", (user_id, revision, json.dumps(messages[-2*pairs:], ensure_ascii=False)))
            return True

    def reset(self, user_id: int) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM history WHERE user_id=?", (user_id,))

    def allow_question(self, user_id: int, limit: int, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self.transaction() as conn:
            conn.execute("DELETE FROM requests WHERE created_at<=?", (now - 60,))
            count = conn.execute("SELECT COUNT(*) FROM requests WHERE user_id=?", (user_id,)).fetchone()[0]
            if count >= limit:
                return False
            conn.execute("INSERT INTO requests VALUES (?, ?)", (user_id, now))
            return True

    def recover_jobs(self) -> None:
        # Only called while holding the exclusive worker process lock.
        with self.connect() as conn:
            conn.execute("UPDATE jobs SET status='queued' WHERE status='running'")

    def claim_job(self) -> dict | None:
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE status='queued' AND available_at<=? ORDER BY CASE kind WHEN 'delete' THEN 0 ELSE 1 END, id LIMIT 1", (time.time(),)).fetchone()
            if not row:
                return None
            conn.execute("UPDATE jobs SET status='running' WHERE id=?", (row["id"],))
            return dict(row)

    def finish_job(self, job_id: int) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE jobs SET status='done' WHERE id=?", (job_id,))

    def fail_job(self, job: dict, error: str, permanent: bool = False) -> None:
        attempts = job["attempts"] + 1
        stop = job["kind"] == "index" and (permanent or attempts >= 3)
        with self.transaction() as conn:
            conn.execute("UPDATE jobs SET status=?, attempts=?, available_at=? WHERE id=?", ("done" if stop else "queued", attempts, time.time() + min(300, 5 * 2 ** min(attempts, 6)), job["id"]))
            conn.execute("UPDATE documents SET error=?, status=CASE WHEN deleted=1 THEN 'deleting' ELSE ? END WHERE id=?", (error, "error" if stop else "queued", job["document_id"]))
