FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

FROM python:3.13.18-slim-bookworm AS build

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY --from=uv /uv /uvx /bin/
WORKDIR /build
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --locked --no-dev --no-install-project

FROM python:3.13.18-slim-bookworm AS runtime

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
RUN groupadd --system --gid 10001 aegiscore-ai \
    && groupadd --system --gid 2000 aegiscore-parser-spool \
    && useradd --system --uid 10001 --gid 10001 \
      --home-dir /nonexistent --shell /usr/sbin/nologin aegiscore-ai \
    && usermod --append --groups aegiscore-parser-spool aegiscore-ai \
    && install -d --owner=root --group=2000 --mode=0710 /var/spool/aegiscore \
    && install -d --owner=root --group=2000 --mode=2770 \
      /var/spool/aegiscore/parser-input \
      /var/spool/aegiscore/parser-output
COPY --from=build /opt/venv /opt/venv
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./alembic.ini

USER 10001:10001
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
