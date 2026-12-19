FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates tzdata \
 && rm -rf /var/lib/apt/lists/*

# yt-dlp needs a JavaScript runtime for YouTube
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app

ENV PIP_ROOT_USER_ACTION=ignore PIP_DISABLE_PIP_VERSION_CHECK=1 PYTHONUNBUFFERED=1 LIBRARY_DIR=/library CONFIG_DIR=/config UPDATE_YTDLP=1
EXPOSE 8484
VOLUME ["/config", "/library"]

# YouTube changes often; update yt-dlp on every start unless UPDATE_YTDLP=0
CMD ["sh", "-c", "if [ \"$UPDATE_YTDLP\" = \"1\" ]; then pip install -q --no-cache-dir -U 'yt-dlp[default]' || true; fi; exec uvicorn app.main:app --host 0.0.0.0 --port 8484"]
