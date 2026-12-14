FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg tini \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY marketcast ./marketcast
COPY tools ./tools
# Starter config, copied to /config/station.yaml on first start if none is there.
COPY config/station.yaml ./station.example.yaml

RUN groupadd -r -g 10001 marketcast && useradd -r -u 10001 -g 10001 marketcast && mkdir -p /media /data /hls /config \
 && chown -R marketcast:marketcast /media /data /hls /config
# The container starts as root only long enough to take ownership of the mounted
# folders (so host folders need no preparation), then runs as uid 10001
# (MARKETCAST_UID). Set `user: "10001"` in compose to skip that step entirely.

# The port the web/HLS server listens on inside the container. It overrides http.port in
# station.yaml, so a change in the web UI can't break the port mapping or the health check.
# Publish it on any host port you like (MARKETCAST_PORT in docker-compose.yml).
ENV PYTHONUNBUFFERED=1 CONFIG=/config/station.yaml MARKETCAST_HTTP_PORT=8080
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:%s/health' % __import__('os').environ.get('MARKETCAST_HTTP_PORT','8080'),timeout=2).status==200 else 1)"
ENTRYPOINT ["/usr/bin/tini", "--", "python", "-m", "marketcast"]
