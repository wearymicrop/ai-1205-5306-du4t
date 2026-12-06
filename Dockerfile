FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    FERRY_DECK_HOST=0.0.0.0 \
    FERRY_DECK_PORT=8000 \
    FERRY_DECK_DB_PATH=/app/data/ferry_deck_index.db \
    FERRY_DECK_POLICY_PATH=/app/configs/strait_index_policy.json \
    FERRY_DECK_SEED_PATH=/app/sample_data/voyage_seed_deltas.json

WORKDIR /app

COPY pyproject.toml requirements.txt ./
COPY configs ./configs
COPY src ./src
COPY sample_data ./sample_data
COPY docs ./docs
COPY tests ./tests

RUN mkdir -p /app/data

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"

CMD ["python3", "-m", "ferry_deck_index.server", "--host", "0.0.0.0", "--port", "8000"]
