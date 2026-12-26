FROM python:3.12-slim

WORKDIR /app

# Install Python dependencies first for layer caching.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY pipeline ./pipeline
COPY webapp ./webapp

# Run as non-root user; create writable ephemeral scratch paths under /tmp/storyteller
# (Cloud Run Service & Jobs use GCS + Firestore for durable state and /tmp for scratch).
RUN useradd --create-home --shell /usr/sbin/nologin appuser && \
    mkdir -p /tmp/storyteller/work /tmp/storyteller/logs /tmp/storyteller/scratch /tmp/storyteller/agent_sessions && \
    chown -R appuser:appuser /app /tmp/storyteller

USER appuser

ENV STORY_APP_DB=/tmp/storyteller/storyteller.db \
    STORY_COST_DB=/tmp/storyteller/costs.db \
    STORY_OUT=/tmp/storyteller/scratch \
    STORY_WORK=/tmp/storyteller/work \
    STORY_LOGS=/tmp/storyteller/logs \
    STORY_AGENT_SESSIONS=/tmp/storyteller/agent_sessions \
    STORY_PREFETCH=4 \
    STORY_WARM_PAGES=2 \
    PYTHONUNBUFFERED=1 \
    PORT=8000

EXPOSE 8000

# Default command starts the FastAPI web server respecting Cloud Run's $PORT.
# Cloud Run Jobs (storyteller-process / storyteller-bake / storyteller-epub)
# override command/args to run `python -m webapp.<worker> <book_id>`.
CMD ["sh", "-c", "exec uvicorn webapp.server:app --host 0.0.0.0 --port ${PORT:-8000}"]
