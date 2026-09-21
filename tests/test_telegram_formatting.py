from html import escape
from unittest.mock import AsyncMock

import pytest

from app.bot import send_formatted, send_text
from app.rag import verified_answer
from app.telegram_formatting import formatted_chunks, utf16_length
from tests.conftest import result_response


def render(html):
    parts = list(formatted_chunks(html))
    assert len(parts) == 1
    text, entities = parts[0]
    return text, [(entity.type, entity.offset, entity.length) for entity in entities]


def test_native_telegram_styles_and_emoji_offsets():
    text, entities = render("😀 <b>Главное</b>\n<i>Курсив</i> <u>Линия</u> <s>Нет</s>\n<blockquote>Цитата</blockquote>")
    assert text == "😀 Главное\nКурсив Линия Нет\nЦитата"
    assert ("bold", 3, 7) in entities
    assert {entity[0] for entity in entities} == {"bold", "italic", "underline", "strikethrough", "blockquote"}


def test_code_and_html_entities_become_literal_content():
    text, entities = render("<pre><code>A &lt; B &amp;&amp; C &gt; D</code></pre>")
    assert text == "A < B && C > D"
    assert entities == [("pre", 0, utf16_length(text))]
    text, entities = render("<code>&lt;b&gt;текст&lt;/b&gt;</code>")
    assert text == "<b>текст</b>"
    assert entities == [("code", 0, utf16_length(text))]


@pytest.mark.parametrize("html,text", [
    ("<b>Один<i>два</b>три</i>", "Одиндватри"),
    ("<b>Открытый тег", "Открытый тег"),
    ("<b></b>Текст", "Текст"),
    ("<b onclick='run()'>Текст</b>", "Текст"),
    ("Один<br/>два", "Один\nдва"),
    ("1 < 2 & 3 > 2", "1 < 2 & 3 > 2"),
])
def test_malformed_or_extra_markup_is_safe(html, text):
    actual, entities = render(html)
    assert actual == text
    assert all(start >= 0 and length > 0 and start+length <= utf16_length(text) for _, start, length in entities)


def test_unknown_tags_are_not_sent_as_formatting():
    html = '<script>alert(1)</script><!--sample--><a href="https://example.com">ссылка</a>'
    text, entities = render(html)
    assert text == html
    assert entities == []


def test_blockquotes_are_not_nested_and_code_takes_priority():
    assert render("<blockquote>A<blockquote>B</blockquote>C</blockquote>")[1] == [("blockquote", 0, 3)]
    assert render("<b>ABC<code>код</code>DEF</b>")[1] == [("code", 3, 3)]


def test_long_styles_are_cropped_at_message_boundaries():
    original = "😀 & < > "*1600
    parts = list(formatted_chunks(f"<b>{escape(original)}</b>", limit=3500))
    assert "".join(part for part, _ in parts) == original
    assert len(parts) > 1
    for text, entities in parts:
        length = utf16_length(text)
        assert length <= 3500
        assert len(entities) == 1
        assert entities[0].type == "bold"
        assert entities[0].offset == 0 and entities[0].length == length


def test_filename_cannot_introduce_markup(document):
    name = "Инструкция <i>версия</i> & заметки.txt"
    document["name"] = name
    response = result_response(document["file_id"], "<b>Ответ</b>: сорок два.")
    html = verified_answer(response, [document])
    text, entities = render(html)
    assert text.endswith("• " + name)
    assert {entity[0] for entity in entities} == {"bold"}
    assert "&lt;" not in text


async def test_sending_uses_native_entities_and_plain_voice_text():
    message = AsyncMock()
    await send_formatted(message, "<b>Главное</b>\n• Пункт")
    assert message.answer.call_args.args[0] == "Главное\n• Пункт"
    assert message.answer.call_args.kwargs["parse_mode"] is None
    assert message.answer.call_args.kwargs["entities"][0].type == "bold"
    await send_text(message, "Распознанный вопрос: <b>буквально</b>")
    assert message.answer.call_args.args[0] == "Распознанный вопрос: <b>буквально</b>"
    assert "entities" not in message.answer.call_args.kwargs
