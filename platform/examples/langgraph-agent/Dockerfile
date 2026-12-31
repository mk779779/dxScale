ARG PYTHON_IMAGE=python:3.12-slim-bookworm@sha256:935c3c5b12357a7e10caa9c1e6ca5692344d97cf229832ef584be2cec9fc03df
FROM ${PYTHON_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/workspace
WORKDIR /opt/agent
COPY requirements.txt ./
RUN --mount=type=secret,id=dxscale_build_ca \
    if [ -f /run/secrets/dxscale_build_ca ]; then export PIP_CERT=/run/secrets/dxscale_build_ca; fi; \
    python -m pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt
COPY --chmod=0644 agent.py ./
USER 10001:10001
ENTRYPOINT ["python", "/opt/agent/agent.py"]
