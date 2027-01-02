FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

FROM python:3.13.18-slim-bookworm AS build

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

COPY --from=uv /uv /uvx /bin/
WORKDIR /build
COPY parser-worker/pyproject.toml parser-worker/uv.lock parser-worker/.python-version ./
RUN uv sync --locked --no-dev

FROM python:3.13.18-slim-bookworm AS runtime

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
RUN groupadd --system --gid 2000 aegiscore-parser-spool \
    && useradd --system --uid 10002 --gid 2000 \
      --home-dir /nonexistent --shell /usr/sbin/nologin aegiscore-parser \
    && install -d --owner=root --group=2000 --mode=0710 /var/spool/aegiscore \
    && install -d --owner=root --group=2000 --mode=2770 \
      /var/spool/aegiscore/parser-input \
      /var/spool/aegiscore/parser-output

COPY --from=build /opt/venv /opt/venv
COPY parser-worker/parser_worker ./parser_worker
COPY app/__init__.py ./app/__init__.py
COPY app/policies/__init__.py ./app/policies/__init__.py
COPY app/policies/parser.py ./app/policies/parser.py

USER 10002:2000
ENTRYPOINT ["python", "-m", "parser_worker.worker"]
