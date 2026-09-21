import argparse
import asyncio
import logging
import sys


def main() -> None:
    if sys.version_info[:2] != (3, 12):
        raise SystemExit(
            "Приложению нужен Python 3.12. Текущая версия: "
            f"{sys.version_info.major}.{sys.version_info.minor}. "
            "Создайте отдельное окружение через py -3.12 -m venv .venv."
        )

    import uvicorn

    from app.config import Settings

    parser = argparse.ArgumentParser(description="Общая база знаний Telegram")
    parser.add_argument("service", choices=["web", "worker", "bot"])
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # Provider and HTTP debug logs can contain request bodies and credential-bearing URLs.
    for name in ("httpx", "httpcore", "openai", "aiogram"):
        logging.getLogger(name).setLevel(logging.WARNING)
    settings = Settings()
    try:
        if args.service == "web":
            from app.web import create_app

            uvicorn.run(create_app(settings), host=args.host or settings.web_host, port=args.port or settings.web_port)
        elif args.service == "worker":
            from app.worker import run_worker

            asyncio.run(run_worker(settings))
        else:
            from app.bot import run_bot

            asyncio.run(run_bot(settings))
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        # No provider exception bodies/URLs in logs.
        message = str(exc) if isinstance(exc, RuntimeError) else "Проверьте настройки сервиса и доступ к API."
        logging.getLogger(__name__).error("Startup failed error_type=%s: %s", type(exc).__name__, message)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
