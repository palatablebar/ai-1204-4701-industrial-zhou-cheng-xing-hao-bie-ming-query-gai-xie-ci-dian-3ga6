FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    BEARING_HUB_PORT=8000 \
    BEARING_HUB_DB=/app/data/bearing_lexicon.sqlite3 \
    BEARING_HUB_POLICY=/app/configs/lexicon_policy.json

WORKDIR /app

COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests
COPY docs ./docs
COPY README.md ./README.md

RUN mkdir -p /app/data

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).read()"

CMD ["python3", "-m", "bearing_query_hub.server", "--host", "0.0.0.0", "--port", "8000"]
