"""Python bootstrap passed to an approved Python image as Job container code.

Use the image's existing file-based entrypoint. Project only the bounded,
structured response to the Kubernetes termination message.
"""

import base64
import hashlib
import json
import os
import subprocess
from pathlib import Path

MESSAGE_LIMIT = 4096


def redact(value, secret):
    if isinstance(value, str):
        return value.replace(secret, "[REDACTED]")
    if isinstance(value, dict):
        return {redact(key, secret): redact(item, secret) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item, secret) for item in value]
    return value


def main() -> int:
    request_bytes = base64.b64decode(os.environ.pop("DXSCALE_SAMPLE_REQUEST"), validate=True)
    request = json.loads(request_bytes)
    entrypoint = request.pop("entrypoint", ["python", "/opt/agent/agent.py"])
    request_file = Path("/run/dxscale/request.json")
    request_file.write_text(json.dumps(request))
    request_file.chmod(0o400)
    workspace = Path("/workspace")
    directory = (
        workspace / ".dxscale" / "runs" / hashlib.sha256(request["run_id"].encode()).hexdigest()
    )
    directory.mkdir(parents=True)

    process = subprocess.run(
        entrypoint,
        cwd=workspace,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    with (directory / "result.json").open("rb") as stream:
        result_bytes = stream.read(MESSAGE_LIMIT + 1)
    if len(result_bytes) > MESSAGE_LIMIT:
        return 1
    result = json.loads(result_bytes)
    events = []
    path = directory / "events.jsonl"
    if path.exists():
        with path.open("rb") as stream:
            lines = stream.read(MESSAGE_LIMIT + 1)
        if len(lines) > MESSAGE_LIMIT or not lines.endswith(b"\n"):
            return 1
        events = [json.loads(line) for line in lines.splitlines()]
    payload = {"schema_version": 1, "events": events, "result": result}
    key = os.environ.get("OPENROUTER_API_KEY")
    if key:
        payload = redact(payload, key)
    envelope = json.dumps(payload, allow_nan=False).encode()
    if len(envelope) > MESSAGE_LIMIT:
        return 1
    Path("/dev/termination-log").write_bytes(envelope)
    return process.returncode if process.returncode >= 0 else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit(1) from None
