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

RUN useradd -r -u 10001 marketcast && mkdir -p /media /data /hls /config \
 && chown -R marketcast /data /hls
USER marketcast

ENV PYTHONUNBUFFERED=1 CONFIG=/config/station.yaml
EXPOSE 8080
HEALTHCHECK --interval=15s --timeout=3s --start-period=20s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health',timeout=2).status==200 else 1)"
ENTRYPOINT ["/usr/bin/tini", "--", "python", "-m", "marketcast"]
