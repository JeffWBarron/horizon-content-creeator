# Horizon Content Engine: FFmpeg + faster-whisper + Playwright Chromium + HyperFrames (Node 22) in one image.
FROM node:22-bookworm-slim AS node

FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    HYPERFRAMES_NO_TELEMETRY=1 \
    HYPERFRAMES_NO_UPDATE_CHECK=1 \
    DO_NOT_TRACK=1

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core fonts-inter ca-certificates curl tzdata \
 && rm -rf /var/lib/apt/lists/*

# Node 22 for the HyperFrames CLI (animated end cards) and GSAP, which the compositions vendor locally.
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && PUPPETEER_SKIP_DOWNLOAD=1 npm install --prefix /opt/hce-node --omit=dev hyperframes gsap \
 && npm cache clean --force

WORKDIR /app
COPY engine /app/engine
RUN pip install "/app/engine[all]" \
 && playwright install --with-deps chromium \
 && ln -s "$(python -c 'from playwright.sync_api import sync_playwright as s; p = s().start(); print(p.chromium.executable_path); p.stop()')" \
          /usr/local/bin/hce-chromium

COPY config /app/config
COPY scripts /app/scripts

ENV HCE_CONFIG_DIR=/app/config \
    HCE_DATA_DIR=/data \
    HCE_CHROMIUM_PATH=/usr/local/bin/hce-chromium \
    HYPERFRAMES_CMD=/opt/hce-node/node_modules/.bin/hyperframes \
    HYPERFRAMES_BROWSER_PATH=/usr/local/bin/hce-chromium \
    HCE_GSAP_JS=/opt/hce-node/node_modules/gsap/dist/gsap.min.js

VOLUME ["/data"]
EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=5s CMD curl -fs http://127.0.0.1:8787/health || exit 1
CMD ["hce", "serve", "--host", "0.0.0.0", "--port", "8787"]
