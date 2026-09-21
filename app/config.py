from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    openai_api_key: str = Field(default="", repr=False)
    telegram_bot_token: str = Field(default="", repr=False)
    openai_model: str = "gpt-5.6"
    openai_transcription_model: str = "gpt-4o-mini-transcribe"
    openai_vector_store_id: str = ""
    data_dir: Path = Path("data")
    web_host: str = "127.0.0.1"
    web_port: int = Field(default=8000, ge=1, le=65535)
    max_document_mb: int = Field(default=25, ge=1, le=512)
    max_batch_files: int = Field(default=20, ge=1, le=100)
    max_documents: int = Field(default=100, ge=1, le=100)
    max_audio_mb: int = Field(default=10, ge=1, le=20)
    max_audio_seconds: int = Field(default=300, ge=1, le=600)
    questions_per_minute: int = Field(default=10, ge=1)
    history_pairs: int = Field(default=10, ge=1, le=20)
    max_question_chars: int = Field(default=4000, ge=1, le=10000)
    max_output_tokens: int = Field(default=1800, ge=100)
    openai_timeout_seconds: float = Field(default=90, gt=0)
    index_timeout_seconds: float = Field(default=900, gt=0)
    worker_poll_seconds: float = Field(default=2, gt=0)
    ffmpeg_binary: str = "ffmpeg"
    ffprobe_binary: str = "ffprobe"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir.resolve() / "uploads"

    def prepare(self) -> None:
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir.resolve() / "audio").mkdir(exist_ok=True)

    def require_openai(self) -> None:
        if not self.openai_api_key.strip():
            raise RuntimeError("Задайте OPENAI_API_KEY в .env.")
