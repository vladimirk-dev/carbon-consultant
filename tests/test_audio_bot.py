import asyncio
import json
import math
import os
import shutil
import struct
import wave
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.audio import AudioError, LimitedWriter, normalize_audio, run_media
from app.bot import BotController, chunks
from tests.conftest import result_response


def write_wav(path, seconds=0.1, silent=False):
    with wave.open(str(path), "wb") as handle:
        handle.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        handle.writeframes(b"".join(struct.pack("<h", 0 if silent else int(6000*math.sin(2*math.pi*440*i/16000))) for i in range(int(16000*seconds))))


def message(text=None, media="voice", user=1):
    item = SimpleNamespace(file_id="telegram-file", file_name="question.mp3", file_size=100, duration=1)
    return SimpleNamespace(
        from_user=SimpleNamespace(id=user), chat=SimpleNamespace(id=user), text=text,
        voice=item if text is None and media == "voice" else None,
        audio=item if text is None and media == "audio" else None,
        document=item if text is None and media == "document" else None,
        answer=AsyncMock(),
    )


@pytest.fixture
def fake_media(monkeypatch):
    async def normalize(_source, destination, _settings):
        write_wav(destination)
    monkeypatch.setattr("app.bot.normalize_audio", normalize)


@pytest.mark.parametrize("media", ["voice", "audio", "document"])
async def test_audio_question_cleanup_and_followup(settings, db, document, gateway, fake_media, media):
    controller = BotController(settings, db, gateway)
    bot = AsyncMock()
    bot.download.side_effect = lambda _id, destination: destination.write(b"audio bytes")
    gateway.response.return_value = result_response(document["file_id"])
    await controller.ask(message("Какой ответ?"), bot)
    voice = message(media=media)
    await controller.ask(voice, bot)
    replies = [call.args[0] for call in voice.answer.call_args_list]
    assert replies[0] == "Распознанный вопрос:\nКакой ответ?"
    assert "guide.txt" in replies[1]
    assert len(gateway.response.call_args.args[2]) == 2
    assert list((settings.data_dir / "audio").iterdir()) == []
    path = gateway.transcribe.call_args.args[0]
    assert not path.exists()


@pytest.mark.parametrize("failure", ["empty", "provider", "decode", "download", "cancel"])
async def test_temporary_audio_removed_on_all_failures(settings, db, gateway, fake_media, monkeypatch, failure):
    controller = BotController(settings, db, gateway)
    bot = AsyncMock()
    bot.download.side_effect = lambda _id, destination: destination.write(b"audio")
    if failure == "empty":
        gateway.transcribe.return_value = " "
    elif failure == "provider":
        gateway.transcribe.side_effect = ConnectionError("secret")
    elif failure == "decode":
        monkeypatch.setattr("app.bot.normalize_audio", AsyncMock(side_effect=AudioError("Повторите запись")))
    elif failure == "download":
        bot.download.side_effect = ConnectionError()
    else:
        gateway.transcribe.side_effect = asyncio.CancelledError()
    audio = message()
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await controller.ask(audio, bot)
    else:
        await controller.ask(audio, bot)
        assert audio.answer.await_count == 1
    gateway.response.assert_not_awaited()
    assert list((settings.data_dir / "audio").iterdir()) == []
    assert not controller.inflight


async def test_audio_limits_before_download(settings, db, gateway):
    controller = BotController(settings, db, gateway)
    bot = AsyncMock()
    for attribute, value in [("file_size", 11*1024*1024), ("duration", 301)]:
        audio = message()
        setattr(audio.voice, attribute, value)
        await controller.ask(audio, bot)
    bot.download.assert_not_awaited()
    gateway.transcribe.assert_not_awaited()


async def test_shared_text_voice_rate_limit(settings, db, gateway):
    settings.questions_per_minute = 1
    controller = BotController(settings, db, gateway)
    bot = AsyncMock()
    await controller.ask(message("Первый"), bot)
    second = message()
    await controller.ask(second, bot)
    assert "много вопросов" in second.answer.call_args.args[0]
    bot.download.assert_not_awaited()


async def test_actual_duration_checked_before_transcription(settings, monkeypatch, tmp_path):
    source, output = tmp_path / "audio.ogg", tmp_path / "out.wav"
    source.write_bytes(b"not really audio")
    media = AsyncMock(return_value=json.dumps({"format": {"duration": 301}, "streams": [{"codec_type": "audio"}]}).encode())
    monkeypatch.setattr("app.audio.run_media", media)
    with pytest.raises(AudioError, match="300"):
        await normalize_audio(source, output, settings)
    assert media.await_count == 1


@pytest.mark.parametrize("kind", ["silence", "bad_duration", "bad_json", "no_audio", "decoded_overlong"])
async def test_bad_audio_and_silence(settings, monkeypatch, tmp_path, kind):
    source, output = tmp_path / "audio.ogg", tmp_path / "out.wav"
    source.write_bytes(b"audio")
    metadata = {"format": {"duration": 0.1}, "streams": [{"codec_type": "audio"}]}
    if kind == "bad_duration":
        metadata["format"]["duration"] = "nan"
    if kind == "no_audio":
        metadata["streams"] = []

    async def media(*args, **_kwargs):
        if args[0] == settings.ffprobe_binary:
            return b"bad JSON" if kind == "bad_json" else json.dumps(metadata).encode()
        write_wav(output, seconds=2 if kind == "decoded_overlong" else 0.1, silent=kind == "silence")
        return b""

    if kind == "decoded_overlong":
        settings.max_audio_seconds = 1
    monkeypatch.setattr("app.audio.run_media", media)
    with pytest.raises(AudioError):
        await normalize_audio(source, output, settings)


def test_download_limit_works_without_metadata(tmp_path):
    with (tmp_path / "download").open("wb") as handle:
        writer = LimitedWriter(handle, 5)
        writer.write(b"1234")
        with pytest.raises(AudioError):
            writer.write(b"56")


def test_long_telegram_messages_account_for_utf16():
    text = "😀"*6000 + "\nТекст"*1000
    parts = list(chunks(text))
    assert "".join(parts) == text
    assert all(len(part.encode("utf-16-le"))//2 <= 3500 for part in parts)


@pytest.fixture
def real_media(settings):
    ffmpeg = shutil.which(settings.ffmpeg_binary) or os.environ.get("TEST_FFMPEG_BINARY")
    ffprobe = shutil.which(settings.ffprobe_binary) or os.environ.get("TEST_FFPROBE_BINARY")
    if not ffmpeg or not ffprobe:
        pytest.skip("FFmpeg/ffprobe are not installed")
    settings.ffmpeg_binary, settings.ffprobe_binary = ffmpeg, ffprobe
    return settings


@pytest.mark.parametrize("extension", ["wav", "mp3", "m4a", "ogg", "webm"])
async def test_real_audio_decoding(real_media, tmp_path, extension):
    original = tmp_path / "original.wav"
    write_wav(original, seconds=0.5)
    source = tmp_path / f"source.{extension}"
    await run_media(real_media.ffmpeg_binary, "-nostdin", "-v", "error", "-y", "-i", str(original), str(source))
    normalized = tmp_path / "normalized.wav"
    await normalize_audio(source, normalized, real_media)
    with wave.open(str(normalized)) as handle:
        assert handle.getnchannels() == 1 and handle.getframerate() == 16000


async def test_real_corrupt_audio_and_silence(real_media, tmp_path):
    source = tmp_path / "corrupt.wav"
    source.write_bytes(b"not audio")
    with pytest.raises(AudioError):
        await normalize_audio(source, tmp_path / "out.wav", real_media)
    write_wav(source, silent=True)
    with pytest.raises(AudioError, match="не слышно речи"):
        await normalize_audio(source, tmp_path / "out.wav", real_media)
