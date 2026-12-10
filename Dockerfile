FROM python:3.12-slim

LABEL org.opencontainers.image.title="Unofficial DroppedNeedle Requester" \
      org.opencontainers.image.description="Unofficial helper, not part of DroppedNeedle. Bulk-request songs from a CSV or Spotify export in DroppedNeedle, a few at a time." \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    APP_HOST=0.0.0.0 \
    APP_PORT=8690 \
    DATA_DIR=/data

WORKDIR /app
COPY app.py dn_config.py dn_request.py csv_to_plan.py playlist_to_csv.py library.py ./
COPY web ./web

# Runs as an unprivileged user. Override with "user:" in docker-compose.yml
# if your data folder belongs to a different user id.
RUN useradd --uid 1000 --create-home app && mkdir -p /data && chown app:app /data
USER 1000:1000

VOLUME /data
EXPOSE 8690

HEALTHCHECK --interval=60s --timeout=5s --start-period=10s \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('APP_PORT','8690') + '/api/health', timeout=4)"

STOPSIGNAL SIGTERM
CMD ["python", "app.py"]
