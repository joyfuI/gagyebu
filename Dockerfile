FROM python:3.15-slim-trixie
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /usr/local/bin/uv

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH" \
    DJANGO_SETTINGS_MODULE=config.production \
    DJANGO_DB_PATH=/data/db.sqlite3

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project --no-cache --no-python-downloads \
    && install -d -m 0700 -o 10001 -g 10001 /data /app/backups \
    && install -d -m 0755 -o 10001 -g 10001 /app/staticfiles

COPY manage.py start.sh ./
COPY config/ config/
COPY ledger/ ledger/

USER 10001:10001
CMD ["bash", "start.sh"]
