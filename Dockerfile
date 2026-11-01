FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        tesseract-ocr tesseract-ocr-ara tesseract-ocr-eng poppler-utils fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.13.4 /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-install-project --no-dev
COPY src ./src
COPY evals ./evals
COPY data ./data
RUN uv sync --frozen --no-dev

ENV TENDERLENS_OFFLINE=1 \
    TENDERLENS_DATA_DIR=/data
VOLUME /data
EXPOSE 8000 8501
ENTRYPOINT ["uv", "run", "tenderlens"]
CMD ["--help"]
