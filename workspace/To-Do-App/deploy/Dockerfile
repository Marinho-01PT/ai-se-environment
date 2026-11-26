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

ENV TODO_FILE="/data/todo.json"
VOLUME ["/data"]

# Command-line tool: arguments of `docker run` / `docker compose run` are appended.
ENTRYPOINT ["python", "-m", "todo"]
