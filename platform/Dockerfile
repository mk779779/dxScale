# BuildKit can skip this stage when building the headless target.
FROM node:22-bookworm-slim@sha256:e9f565d32859f0cbfb52125eafe8be39390f24dac302dc3cdf566e8ba3ab21ee AS console_builder
WORKDIR /console
COPY console/package.json console/package-lock.json ./
RUN npm ci --ignore-scripts
COPY console/ ./
RUN npm run build

FROM ghcr.io/astral-sh/uv:0.9.10@sha256:29bd45092ea8902c0bbb7f0a338f0494a382b1f4b18355df5be270ade679ff1d AS uv
FROM docker:29.10.2-cli@sha256:7033d6e9290fd5ef08d3844decb87257ec87670a62865d5be57f8fa10bbb3a08 AS docker_cli
FROM python:3.12.16-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS python_base

FROM python_base AS dependencies
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
# Installing only locked wheels also keeps timestamp-bearing bytecode out of the image.
RUN uv sync --frozen --no-dev --no-install-project --no-build

FROM python_base AS headless
# Fix the shadow date that useradd would otherwise derive from the build clock.
RUN groupadd --gid 10001 dxscale \
    && useradd --uid 10001 --gid dxscale --create-home --no-log-init dxscale \
    && chage --lastday 1 dxscale \
    && rm -f /etc/passwd- /etc/shadow- /etc/group- /etc/gshadow- /etc/subuid- /etc/subgid- \
    && printf '%s\n' '#!/bin/sh' 'exec python -m dxscale.cli.main "$@"' > /usr/local/bin/dxscale \
    && printf '%s\n' '#!/bin/sh' 'exec python -m dxscale.worker.main "$@"' > /usr/local/bin/dxscale-worker \
    && chmod 755 /usr/local/bin/dxscale /usr/local/bin/dxscale-worker
COPY --from=docker_cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=dependencies /app/.venv /app/.venv
WORKDIR /app
COPY alembic.ini local_operator.py ./
COPY migrations ./migrations
COPY src ./src
ENV PATH="/app/.venv/bin:$PATH" PYTHONPATH=/app/src PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 10001:10001
EXPOSE 8000
CMD ["uvicorn", "dxscale.api.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM headless AS headless_release
COPY release-licenses/LICENSE release-licenses/THIRD_PARTY_NOTICES.md /usr/share/doc/dxscale/

FROM headless AS with_console
COPY --from=console_builder /console/dist /app/console/dist
ENV DXSCALE_CONSOLE_DIR=/app/console/dist
