import logging
import re
from dataclasses import dataclass
from html import escape

from app.config import Settings
from app.db import Database

NOT_FOUND = "В активных документах не найден ответ на этот вопрос. Попробуйте перефразировать."
CHANGED = "База знаний изменилась во время подготовки ответа. Пожалуйста, повторите вопрос."
UNVERIFIED = "Не удалось получить завершённый ответ с проверенными источниками. Пожалуйста, повторите вопрос."
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Answer:
    text: str
    revision: int


@dataclass(frozen=True)
class Verification:
    text: str | None
    reason: str | None = None


def verify_response(response: dict, docs: list[dict]) -> Verification:
    """Validate evidence; failure reasons contain no provider text or document contents."""
    if response.get("status") != "completed":
        reason = (response.get("incomplete_details") or {}).get("reason")
        if response.get("status") == "incomplete" and reason in {"max_output_tokens", "content_filter"}:
            return Verification(None, f"response_incomplete_{reason}")
        return Verification(None, "response_not_completed")
    allowed = {doc["file_id"]: doc["name"] for doc in docs if doc["file_id"]}
    results = []
    citations = []
    text = []
    calls = []
    for item in response.get("output", []):
        if item.get("type") == "file_search_call":
            calls.append(item)
            results.extend(item.get("results") or [])
        elif item.get("type") == "message":
            for part in item.get("content", []):
                if part.get("type") == "output_text":
                    text.append(part.get("text", ""))
                    citations.extend(a["file_id"] for a in part.get("annotations", []) if a.get("type") == "file_citation")
    if any(result.get("file_id") not in allowed for result in results):
        return Verification(None, "excluded_search_source")
    if any(file_id not in allowed for file_id in citations):
        return Verification(None, "excluded_citation_source")
    if not calls:
        return Verification(None, "missing_search_call")
    if any(call.get("status") != "completed" for call in calls):
        return Verification(None, "search_not_completed")
    found_ids = {result.get("file_id") for result in results}
    if any(file_id not in found_ids for file_id in citations):
        return Verification(None, "citation_not_in_search_results")
    if not results or not citations or not any(t.strip() for t in text):
        return Verification(NOT_FOUND)
    body = re.sub(r"【[^】]*】|[^]*", "", "\n".join(text)).strip()
    sources = list(dict.fromkeys(allowed[file_id] for file_id in citations))
    return Verification(f"{body}\n\n<b>Источники:</b>\n" + "\n".join(f"• {escape(name)}" for name in sources))


def verified_answer(response: dict, docs: list[dict]) -> str | None:
    """None means unsafe results; a fixed not-found answer needs no model citations."""
    return verify_response(response, docs).text


class RagService:
    def __init__(self, settings: Settings, db: Database, gateway):
        self.settings, self.db, self.gateway = settings, db, gateway

    async def answer(self, user_id: int, question: str) -> Answer:
        failure = UNVERIFIED
        for attempt in range(1, 3):
            revision, docs = self.db.snapshot()
            if not docs:
                return Answer("База знаний пока пуста: загрузите документы на веб-странице и дождитесь обработки.", revision)
            store_id = self.db.meta("vector_store_id")
            if not store_id:
                return Answer("База знаний ещё запускается. Попробуйте немного позже.", revision)
            history = self.db.history(user_id, revision)
            response = await self.gateway.response(store_id, docs, history, question)
            current_revision = int(self.db.meta("revision"))
            if current_revision != revision:
                failure = CHANGED
                logger.warning("RAG answer rejected attempt=%s reason=revision_changed revision=%s current_revision=%s",
                               attempt, revision, current_revision)
                continue
            checked = verify_response(response, docs)
            if checked.text is None:
                failure = UNVERIFIED
                logger.warning("RAG answer rejected attempt=%s reason=%s revision=%s", attempt, checked.reason, revision)
                continue
            if self.db.save_turn(user_id, revision, question, checked.text, self.settings.history_pairs):
                return Answer(checked.text, revision)
            failure = CHANGED
            logger.warning("RAG answer rejected attempt=%s reason=revision_changed_during_save revision=%s", attempt, revision)
        return Answer(failure, int(self.db.meta("revision")))
