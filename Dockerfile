FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --uid 10001 appuser \
    && mkdir /data && chown appuser:appuser /data
WORKDIR /srv/app
COPY pyproject.toml ./
COPY app ./app
RUN pip install .
USER appuser
ENV DATA_DIR=/data
EXPOSE 8000
CMD ["python", "-m", "app", "web", "--host", "0.0.0.0"]
