FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_SYSTEM_PYTHON=1

WORKDIR /app

COPY pyproject.toml ./
COPY src ./src
COPY alembic.ini ./
COPY alembic ./alembic

RUN uv pip install --no-cache . \
    && useradd --create-home --uid 10001 repomedic \
    && chown -R repomedic:repomedic /app

USER repomedic

EXPOSE 8000

CMD ["uvicorn", "repomedic.main:app", "--host", "0.0.0.0", "--port", "8000"]
