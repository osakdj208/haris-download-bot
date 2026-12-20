FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
# ffmpeg: merge streams, MP3/OGG extraction, GIF, frames, compression.
# yt-dlp arrives via requirements.txt (newest release at build time,
# with deno + curl-cffi extras for YouTube JS challenges / TLS
# impersonation on TikTok/Instagram/Facebook).
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py downloader.py ./
RUN useradd --create-home --uid 10001 runner \
 && mkdir -p /srv/data && chown runner:runner /srv/data
USER runner
ENV DATA_DIR=/srv/data PORT=10000
EXPOSE 10000
CMD ["python", "bot.py"]
