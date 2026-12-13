# ClassicTube server.
#
#   docker build -t classictube server
#   docker run -d --name classictube -p 8080:8080 -v classictube-data:/data \
#     --env-file server/classictube.env --restart unless-stopped classictube
#
# Add --build-arg WITH_FFMPEG=1 to the build for 720p (--hd).

# yt-dlp runs YouTube's player code with Node.js 22 or newer. Debian's own
# package is older, so take the binary from the official image (same Debian).
FROM node:24-trixie-slim AS node

FROM python:3.13-slim-trixie
COPY --from=node /usr/local/bin/node /usr/local/bin/node
ARG WITH_FFMPEG=0
RUN apt-get update \
 && apt-get install -y --no-install-recommends libstdc++6 $([ "$WITH_FFMPEG" = 1 ] && echo ffmpeg) \
 && rm -rf /var/lib/apt/lists/* \
 && node --version

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --root-user-action=ignore -r requirements.txt
COPY classictube ./classictube

RUN useradd --system --home-dir /data --shell /usr/sbin/nologin classictube \
 && mkdir -p /data \
 && chown classictube /data
USER classictube

ENV CLASSICTUBE_HOST=0.0.0.0 \
    CLASSICTUBE_PORT=8080 \
    CLASSICTUBE_DATA=/data \
    CLASSICTUBE_CONTAINER=1 \
    PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s \
  CMD python -c 'import os, urllib.request as u; u.urlopen("http://127.0.0.1:%s/" % os.environ.get("CLASSICTUBE_PORT", "8080"), timeout=4)'

ENTRYPOINT ["python", "-m", "classictube"]
