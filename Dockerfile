FROM ghcr.io/astral-sh/uv:0.9.15 AS uv

FROM python:3.14-slim

COPY --from=uv /uv /uvx /bin/

ENV PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        poppler-utils \
        tesseract-ocr \
        tesseract-ocr-eng \
        tesseract-ocr-rus \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml uv.lock .python-version ./
COPY alembic.ini ./
COPY migrations ./migrations
COPY src ./src
COPY data/fixtures ./data/fixtures

RUN uv sync --frozen --no-dev --no-editable

ENV PATH="/opt/venv/bin:${PATH}"

EXPOSE 8000

CMD ["sh", "-c", "clinicos db upgrade && exec clinicos serve --host 0.0.0.0 --port 8000"]
