import asyncio
import json
import math
import sys
from array import array
from pathlib import Path

from app.config import Settings

SUPPORTED_AUDIO = {".mp3", ".m4a", ".wav", ".ogg", ".webm"}


class AudioError(Exception):
    pass


async def run_media(*args: str, timeout: float = 45) -> bytes:
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout)
        if process.returncode:
            raise AudioError("Не удалось прочитать аудиозапись. Повторите запись или напишите вопрос текстом.")
        return stdout
    except FileNotFoundError as exc:
        raise AudioError("Распознавание аудио пока недоступно: на сервере требуется FFmpeg.") from exc
    except TimeoutError as exc:
        raise AudioError("Обработка аудио заняла слишком много времени. Пришлите более короткую запись.") from exc
    finally:
        if process is not None and process.returncode is None:
            process.kill()
            await process.communicate()


async def normalize_audio(source: Path, destination: Path, settings: Settings) -> None:
    if source.stat().st_size == 0:
        raise AudioError("Аудиофайл пуст. Повторите запись или напишите вопрос текстом.")
    if source.stat().st_size > settings.max_audio_mb * 1024 * 1024:
        raise AudioError(f"Аудиозапись должна быть не больше {settings.max_audio_mb} МБ.")
    probe = await run_media(
        settings.ffprobe_binary, "-v", "error", "-protocol_whitelist", "file,pipe",
        "-show_entries", "format=duration:stream=codec_type", "-of", "json", str(source),
    )
    try:
        metadata = json.loads(probe)
        duration = float(metadata["format"]["duration"])
        has_audio = any(stream.get("codec_type") == "audio" for stream in metadata.get("streams", []))
        if not has_audio or not math.isfinite(duration) or duration <= 0:
            raise ValueError
    except (KeyError, ValueError, TypeError) as exc:
        raise AudioError("Не удалось определить длительность аудио. Повторите запись или отправьте MP3/WAV.") from exc
    if duration > settings.max_audio_seconds:
        raise AudioError(f"Аудиовопрос должен быть не длиннее {settings.max_audio_seconds} секунд.")
    await run_media(
        settings.ffmpeg_binary, "-nostdin", "-v", "error", "-y",
        "-protocol_whitelist", "file,pipe", "-i", str(source),
        "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le",
        "-t", str(settings.max_audio_seconds + 1), str(destination),
    )
    # Decode at most limit+1 seconds and use actual samples to catch misleading headers.
    import wave

    try:
        with wave.open(str(destination)) as recording:
            decoded_duration = recording.getnframes() / recording.getframerate()
            samples = array("h", recording.readframes(recording.getnframes()))
            if sys.byteorder != "little":
                samples.byteswap()
    except (wave.Error, EOFError) as exc:
        raise AudioError("Не удалось декодировать аудио. Повторите запись.") from exc
    if decoded_duration > settings.max_audio_seconds:
        raise AudioError(f"Аудиовопрос должен быть не длиннее {settings.max_audio_seconds} секунд.")
    if not samples or sum(int(sample) ** 2 for sample in samples) / len(samples) < 20 ** 2:
        raise AudioError("В записи не слышно речи. Повторите запись или напишите вопрос текстом.")
    if destination.stat().st_size > 25 * 1024 * 1024:
        raise AudioError("Аудио после преобразования слишком большое. Пришлите более короткую запись.")


class LimitedWriter:
    """Stop Telegram downloads even when the supplied file_size is absent/incorrect."""
    def __init__(self, handle, limit: int):
        self.handle, self.limit, self.size = handle, limit, 0

    def write(self, data: bytes):
        self.size += len(data)
        if self.size > self.limit:
            raise AudioError("Аудиофайл превышает допустимый размер. Пришлите более короткую запись.")
        return self.handle.write(data)

    def flush(self):
        return self.handle.flush()

    def seek(self, offset, whence=0):
        return self.handle.seek(offset, whence)
