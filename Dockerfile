FROM python:3.12-slim

LABEL org.opencontainers.image.title="Downsort" \
      org.opencontainers.image.description="Telegram media downloader that names, sorts and subtitles movies and series for Jellyfin/Plex" \
      org.opencontainers.image.source="https://github.com/avishai0258/telegram-downsort" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tzdata \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY downsort ./downsort
RUN chmod -R a+rX /app

VOLUME ["/config"]
# setup page (first start, and /setup in Telegram)
EXPOSE 8765
CMD ["python", "-m", "downsort"]
