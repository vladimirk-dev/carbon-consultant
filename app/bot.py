import asyncio
import logging
import tempfile
from pathlib import Path
from weakref import WeakValueDictionary

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import BotCommand, Message

from app.audio import SUPPORTED_AUDIO, AudioError, LimitedWriter, normalize_audio
from app.config import Settings
from app.db import Database
from app.locking import process_lock
from app.openai_gateway import OpenAIGateway
from app.rag import CHANGED, RagService
from app.telegram_formatting import chunks, formatted_chunks

logger = logging.getLogger(__name__)
HELP = (
    "Задайте вопрос текстом, голосовым сообщением или аудиозаписью. "
    "Я отвечаю только по активным документам общей базы и указываю источники.\n\n"
    "/reset — очистить историю диалога\n/help — помощь"
)


async def send_text(message: Message, text: str) -> None:
    for part in chunks(text):
        await message.answer(part, parse_mode=None)


async def send_formatted(message: Message, html: str) -> None:
    for part, entities in formatted_chunks(html):
        await message.answer(part, entities=entities, parse_mode=None)


class BotController:
    def __init__(self, settings: Settings, db: Database, gateway):
        self.settings, self.db, self.gateway = settings, db, gateway
        self.rag = RagService(settings, db, gateway)
        self.locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        self.inflight: set[int] = set()
        self.semaphore = asyncio.Semaphore(4)

    def lock(self, user_id: int) -> asyncio.Lock:
        return self.locks.setdefault(user_id, asyncio.Lock())

    async def reset(self, message: Message) -> None:
        user_id = message.from_user.id
        async with self.lock(user_id):
            self.db.reset(user_id)
        await message.answer("История диалога очищена.")

    async def ask(self, message: Message, bot: Bot) -> None:
        user_id = message.from_user.id
        if not self.db.allow_question(user_id, self.settings.questions_per_minute):
            await message.answer("Слишком много вопросов. Подождите минуту и попробуйте снова.")
            return
        if user_id in self.inflight:
            await message.answer("Предыдущий вопрос ещё обрабатывается. Дождитесь ответа.")
            return
        if len(self.inflight) >= 20:
            await message.answer("Бот сейчас занят. Попробуйте немного позже.")
            return
        self.inflight.add(user_id)
        try:
            async with self.lock(user_id), self.semaphore:
                question = message.text
                if question is None:
                    question = await self.audio_question(message, bot)
                    await send_text(message, f"Распознанный вопрос:\n{question}")
                if not question or not question.strip():
                    await message.answer("Напишите вопрос или отправьте голосовое сообщение.")
                    return
                if len(question) > self.settings.max_question_chars:
                    await message.answer(f"Вопрос должен быть не длиннее {self.settings.max_question_chars} символов.")
                    return
                await bot.send_chat_action(message.chat.id, "typing")
                answer = await self.rag.answer(user_id, question.strip())
                # Final check immediately before sending; stale responses never enter delivery.
                if answer.revision != int(self.db.meta("revision")):
                    await send_text(message, CHANGED)
                else:
                    await send_formatted(message, answer.text)
        except AudioError as exc:
            await message.answer(str(exc))
        except Exception as exc:
            logger.warning("Question failed error_type=%s", type(exc).__name__)
            await message.answer("Не удалось обработать вопрос. Попробуйте позже; для аудио можно повторить запись или написать вопрос текстом.")
        finally:
            self.inflight.discard(user_id)

    async def audio_question(self, message: Message, bot: Bot) -> str:
        media = message.voice or message.audio or message.document
        if media is None:
            raise AudioError("Пришлите голосовое сообщение или поддерживаемый аудиофайл.")
        suffix = ".ogg" if message.voice else Path(media.file_name or "").suffix.lower()
        if suffix not in SUPPORTED_AUDIO:
            raise AudioError("Поддерживаются голосовые сообщения и аудиофайлы MP3, M4A, WAV, OGG, WebM.")
        if (media.file_size or 0) > self.settings.max_audio_mb * 1024 * 1024:
            raise AudioError(f"Аудиозапись должна быть не больше {self.settings.max_audio_mb} МБ.")
        if (getattr(media, "duration", 0) or 0) > self.settings.max_audio_seconds:
            raise AudioError(f"Аудиовопрос должен быть не длиннее {self.settings.max_audio_seconds} секунд.")
        with tempfile.TemporaryDirectory(prefix="question-", dir=self.settings.data_dir.resolve() / "audio") as folder:
            source = Path(folder) / f"source{suffix}"
            normalized = Path(folder) / "normalized.wav"
            with source.open("wb") as handle:
                writer = LimitedWriter(handle, self.settings.max_audio_mb * 1024 * 1024)
                await bot.download(media.file_id, destination=writer)
            await normalize_audio(source, normalized, self.settings)
            question = await self.gateway.transcribe(normalized)
            if not question or not question.strip():
                raise AudioError("Не удалось распознать вопрос. Повторите запись или напишите вопрос текстом.")
            return question.strip()


def create_router(controller: BotController) -> Router:
    router = Router()
    router.message.filter(F.chat.type == "private", F.from_user)

    @router.message(CommandStart())
    async def start(message: Message):
        await message.answer("Здравствуйте! Я помогу найти ответы по практикам регенеративного земледелия.\n\n" + HELP)

    @router.message(Command("help"))
    async def help_command(message: Message):
        await message.answer(HELP + f"\n\nАудио: до {controller.settings.max_audio_seconds} секунд и {controller.settings.max_audio_mb} МБ.")

    @router.message(Command("reset"))
    async def reset_command(message: Message):
        await controller.reset(message)

    @router.message(F.text | F.voice | F.audio | F.document)
    async def question(message: Message, bot: Bot):
        await controller.ask(message, bot)

    @router.message()
    async def unsupported(message: Message):
        await message.answer("Отправьте вопрос текстом, голосовым сообщением или аудиофайлом. /help — помощь.")

    return router


async def run_bot(settings: Settings) -> None:
    settings.prepare()
    settings.require_openai()
    if not settings.telegram_bot_token.strip():
        raise RuntimeError("Задайте TELEGRAM_BOT_TOKEN в .env.")
    db = Database(settings.data_dir)
    with process_lock(settings.data_dir.resolve() / "bot.lock"):
        gateway = OpenAIGateway(settings)
        bot = Bot(settings.telegram_bot_token)
        try:
            # No pending questions are silently discarded.
            await bot.delete_webhook(drop_pending_updates=False)
            await bot.set_my_commands([
                BotCommand(command="start", description="Начать работу"),
                BotCommand(command="help", description="Помощь"),
                BotCommand(command="reset", description="Очистить историю"),
            ])
            dispatcher = Dispatcher()
            dispatcher.include_router(create_router(BotController(settings, db, gateway)))
            logger.info("Telegram bot started")
            await dispatcher.start_polling(bot, close_bot_session=False)
        finally:
            await bot.session.close()
            await gateway.close()
