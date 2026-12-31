# BuildKit can skip this stage when building the headless target.
FROM node:22-bookworm-slim@sha256:e9f565d32859f0cbfb52125eafe8be39390f24dac302dc3cdf566e8ba3ab21ee AS console_builder
WORKDIR /console
COPY console/package.json console/package-lock.json ./
RUN npm ci --ignore-scripts
COPY console/ ./
RUN npm run build

FROM ghcr.io/astral-sh/uv:0.9.10@sha256:29bd45092ea8902c0bbb7f0a338f0494a382b1f4b18355df5be270ade679ff1d AS uv
FROM docker:29.10.2-cli@sha256:7033d6e9290fd5ef08d3844decb87257ec87670a62865d5be57f8fa10bbb3a08 AS docker_cli
FROM mcr.microsoft.com/azurelinux/base/python:3.12@sha256:1c2474330800aa8e2d29a823d4efbf55100360284a5823dd5fd74a14c10d6c37 AS azure_python

FROM azure_python AS runtime_rpms
ARG TARGETARCH
RUN --mount=type=bind,source=azure-runtime-rpms.txt,target=/tmp/azure-runtime-rpms.txt <<'INSTALL_INPUTS'
set -eu
case "$TARGETARCH" in
    amd64) rpm_arch=x86_64 ;;
    arm64) rpm_arch=aarch64 ;;
    *) echo "Unsupported Azure Linux architecture: $TARGETARCH" >&2; exit 1 ;;
esac
mkdir /runtime-rpms
cd /runtime-rpms
while read -r architecture sha path; do
    [ "$architecture" = "$rpm_arch" ] || continue
    file="${path##*/}"
    curl --fail --silent --show-error --retry 3 --max-time 120 --proto '=https' --output "$file" \
        "https://packages.microsoft.com/azurelinux/3.0/prod/base/$rpm_arch/Packages/$path"
    printf '%s  %s\n' "$sha" "$file" >> SHA256SUMS
done < /tmp/azure-runtime-rpms.txt
sha256sum --check --strict SHA256SUMS
INSTALL_INPUTS

FROM azure_python AS patched_runtime
# RPM 4.18 uses SOURCE_DATE_EPOCH for transaction IDs and package install times.
ARG SOURCE_DATE_EPOCH=1798675200
RUN --network=none --mount=type=bind,from=runtime_rpms,source=/runtime-rpms,target=/runtime-rpms <<'PATCH_RUNTIME'
set -eu
export SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-1798675200}"
cd /runtime-rpms
sha256sum --check --strict SHA256SUMS
rpmkeys --define '_pkgverify_level all' --checksig ./*.rpm
rpm --define '_pkgverify_level all' -U ./*.rpm
rpm --verifydb
# ldconfig embeds build-host device, inode and ctime data in this auxiliary cache.
rm -f /var/cache/ldconfig/aux-cache
PATCH_RUNTIME

# Copy the patched root filesystem so the exported image contains only current RPM files.
FROM scratch AS python_base
COPY --from=patched_runtime / /
ENV PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
CMD ["python3"]

FROM python_base AS dependencies
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock ./
# Installing only locked wheels also keeps timestamp-bearing bytecode out of the image.
RUN uv sync --frozen --no-dev --no-install-project --no-build

FROM python_base AS headless
# Give the fixed runtime UID a locked local account and owned home directory.
RUN ! grep -Eq '^(dxscale:|[^:]+:[^:]*:10001:)' /etc/passwd /etc/group \
    && printf '%s\n' 'dxscale:!:10001:10001:dxScale:/home/dxscale:/sbin/nologin' >> /etc/passwd \
    && printf '%s\n' 'dxscale:!:10001:' >> /etc/group \
    && install -d -m 0755 -o 10001 -g 10001 /home/dxscale \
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
