# Hosted Dealership Reel Generator
FROM python:3.11-slim

# System deps: ffmpeg (video engine) + a default bold font for drawtext overlays
RUN apt-get update && apt-get install -y --no-install-recommends \
        ffmpeg fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
# static-ffmpeg is a local-dev fallback; the image already has ffmpeg on PATH,
# so skip its bulky download here.
RUN pip install --no-cache-dir Flask==3.0.3 requests==2.32.3 \
        Pillow==10.4.0 gunicorn==22.0.0

COPY . .

# Renders write here; mount a persistent disk at this path in production.
ENV DATA_DIR=/data
RUN mkdir -p /data
VOLUME ["/data"]

ENV PORT=8000
EXPOSE 8000

# -t 0 disables the worker timeout so long FFmpeg renders aren't killed.
CMD gunicorn -w 1 -k gthread --threads 8 -t 0 -b 0.0.0.0:${PORT} app:app
