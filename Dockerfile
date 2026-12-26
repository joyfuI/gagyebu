FROM python:3.15-slim-trixie
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH="/app/.venv/bin:$PATH" \
    DJANGO_SETTINGS_MODULE=config.production \
    DJANGO_DB_PATH=/data/db.sqlite3

COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project --no-cache --no-python-downloads \
    && command -v setpriv \
    && install -d -m 0700 /data /app/backups /app/staticfiles \
    && mkdir /data/.gagyebu-init /app/backups/.gagyebu-init /app/staticfiles/.gagyebu-init

COPY --chmod=755 run-as-app /usr/local/bin/
COPY manage.py start.sh ./
COPY config/ config/
COPY ledger/ ledger/

ENTRYPOINT ["/usr/local/bin/run-as-app"]
CMD ["bash", "start.sh"]
