# Stateless Sophios 0.2.0 `.wic` compiler REST service (no execution, no WFB/ICT).
# Build from the repo root:
#   docker build -f src/sophios/contrib/rest/Dockerfile -t sophios-rest .
# Run:
#   docker run --rm -p 8000:8000 sophios-rest
FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends graphviz \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir '.[rest]' \
    && useradd --create-home --uid 10001 sophios

USER sophios
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"

CMD ["uvicorn", "sophios.contrib.rest:app", "--host", "0.0.0.0", "--port", "8000"]
