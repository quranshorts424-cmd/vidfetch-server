FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

WORKDIR /app

# ffmpeg is needed to merge best video + best audio into one mp4.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Latest standalone yt-dlp binary (no Python packages needed).
RUN curl -L https://github.com/yt-dlp/yt-dlp/releases/latest/download/yt-dlp \
        -o /usr/local/bin/yt-dlp \
    && chmod +x /usr/local/bin/yt-dlp

COPY server.py .

# Render sets $PORT at run time; the server reads it. EXPOSE is documentary.
EXPOSE 10000

CMD ["python3", "server.py"]
