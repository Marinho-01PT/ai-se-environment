# Rendered by the AI-SE environment (P6) from deploy.json. Edits are checked statically.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app

# Dependencies first, so the layer is cached while only the code changes.
COPY src/requirements.txt ./requirements.txt
RUN pip install -r requirements.txt

COPY src/ ./

# Run as an unprivileged user that owns the data directory.
RUN useradd --create-home --uid 10001 appuser && mkdir -p /data && chown appuser:appuser /data
USER appuser

ENV CALENDAR_HOST="0.0.0.0" \
    CALENDAR_PORT="8000" \
    CALENDAR_DB_PATH="/data/calendar.db"
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/', timeout=4)" || exit 1

CMD ["python", "-m", "calendar_app"]
