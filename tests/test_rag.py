import copy

import pytest

from app.rag import CHANGED, NOT_FOUND, UNVERIFIED, RagService, verified_answer
from tests.conftest import new_doc, result_response


async def test_answer_history_reset_and_isolation(settings, db, document, gateway):
    gateway.response.return_value = result_response(document["file_id"])
    service = RagService(settings, db, gateway)
    answer = await service.answer(1, "Какой ответ?")
    assert "сорок два" in answer.text and "guide.txt" in answer.text
    await service.answer(1, "А подробнее?")
    assert len(gateway.response.call_args.args[2]) == 2
    await service.answer(2, "Другой пользователь")
    assert gateway.response.call_args.args[2] == []
    db.reset(1)
    await service.answer(1, "Заново")
    assert gateway.response.call_args.args[2] == []


async def test_history_bounded(settings, db, document, gateway):
    gateway.response.return_value = result_response(document["file_id"])
    service = RagService(settings, db, gateway)
    for i in range(12):
        await service.answer(1, f"Вопрос {i}")
    messages = db.history(1, db.snapshot()[0])
    assert len(messages) == 20
    assert messages[0]["content"] == "Вопрос 2"


async def test_empty_database_does_not_call_openai(settings, db, gateway):
    assert "пуста" in (await RagService(settings, db, gateway).answer(1, "hi")).text
    gateway.response.assert_not_awaited()


async def test_deactivation_during_answer_retries_without_old_history(settings, db, document, gateway):
    other = new_doc(db, settings, "other.txt", ready=True)
    old_revision = db.snapshot()[0]
    db.save_turn(1, old_revision, "старый вопрос", "старый ответ", 10)

    async def respond(_store, docs, history, _question):
        if document["id"] in {d["id"] for d in docs}:
            db.set_active(document["id"], False)
            return result_response(document["file_id"])
        assert history == []
        return result_response(other["file_id"], "Новый ответ")

    gateway.response.side_effect = respond
    answer = await RagService(settings, db, gateway).answer(1, "hi")
    assert "Новый ответ" in answer.text and "guide.txt" not in answer.text
    assert gateway.response.await_count == 2


async def test_unsafe_source_rejected_twice(settings, db, document, gateway, caplog):
    gateway.response.return_value = result_response("file-deleted")
    answer = await RagService(settings, db, gateway).answer(1, "hi")
    assert answer.text == UNVERIFIED
    assert "reason=excluded_search_source" in caplog.text
    assert db.history(1, db.snapshot()[0]) == []


async def test_incomplete_response_does_not_claim_database_changed(settings, db, document, gateway, caplog):
    revision = db.snapshot()[0]
    gateway.response.return_value = {
        "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"}, "output": [],
    }
    answer = await RagService(settings, db, gateway).answer(1, "private question")
    assert answer.text == UNVERIFIED and answer.revision == revision
    assert gateway.response.await_count == 2
    assert "reason=response_incomplete_max_output_tokens" in caplog.text
    assert "private question" not in caplog.text
    assert db.history(1, revision) == []


async def test_invalid_evidence_retries_and_saves_only_verified_answer(settings, db, document, gateway):
    gateway.response.side_effect = [result_response("file-deleted"), result_response(document["file_id"])]
    answer = await RagService(settings, db, gateway).answer(1, "Вопрос")
    assert "сорок два" in answer.text
    assert gateway.response.await_count == 2
    assert len(db.history(1, answer.revision)) == 2


async def test_repeated_real_database_changes_still_report_changed(settings, db, document, gateway, caplog):
    other = new_doc(db, settings, "other.txt", ready=True)

    async def respond(_store, docs, _history, _question):
        db.set_active(other["id"], not bool(db.document(other["id"])["active"]))
        return result_response(document["file_id"])

    gateway.response.side_effect = respond
    answer = await RagService(settings, db, gateway).answer(1, "Вопрос")
    assert answer.text == CHANGED
    assert gateway.response.await_count == 2
    assert "reason=revision_changed" in caplog.text
    assert db.history(1, answer.revision) == []


async def test_verification_failure_after_revision_retry_reports_actual_final_failure(settings, db, document, gateway):
    other = new_doc(db, settings, "other.txt", ready=True)

    async def respond(_store, docs, _history, _question):
        if len(docs) == 2:
            db.set_active(other["id"], False)
            return result_response(document["file_id"])
        return result_response("file-excluded")

    gateway.response.side_effect = respond
    answer = await RagService(settings, db, gateway).answer(1, "Вопрос")
    assert answer.text == UNVERIFIED
    assert gateway.response.await_count == 2


@pytest.mark.parametrize("mutation", ["result", "citation", "missing_call", "incomplete", "citation_not_found"])
def test_invalid_evidence_is_never_delivered(document, mutation):
    response = copy.deepcopy(result_response(document["file_id"]))
    if mutation == "result":
        response["output"][0]["results"].append({"file_id": "file-other"})
    elif mutation == "citation":
        response["output"][1]["content"][0]["annotations"][0]["file_id"] = "file-other"
    elif mutation == "missing_call":
        response["output"].pop(0)
    elif mutation == "incomplete":
        response["status"] = "incomplete"
    else:
        response["output"][0]["results"] = []
    assert verified_answer(response, [document]) is None


def test_no_citations_means_no_generated_claims(document):
    response = result_response(document["file_id"])
    response["output"][1]["content"][0]["annotations"] = []
    assert verified_answer(response, [document]) == NOT_FOUND


def test_rate_limit_is_shared_persistent_and_per_user(settings, db):
    from app.db import Database

    for _ in range(10):
        assert db.allow_question(1, 10, now=100)
    assert not Database(settings.data_dir).allow_question(1, 10, now=101)
    assert db.allow_question(2, 10, now=101)
    assert db.allow_question(1, 10, now=161)
