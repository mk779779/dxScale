"""Worker-owned durable execution identity and cross-process fencing."""

import asyncio
import fcntl
import hashlib
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

from dxscale.contracts.execution import RunReference


class RecoveryRequired(RuntimeError):
    pass


def identity(tenant_id: str, run_id: str) -> str:
    return "dxscale-" + hashlib.sha256(f"{tenant_id}\0{run_id}".encode()).hexdigest()[:40]


def atomic_json(path: Path, value: dict) -> None:
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as stream:
        os.chmod(temporary, 0o600)
        json.dump(value, stream)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    descriptor = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


class ExecutionState:
    def __init__(self, state_root: Path):
        self.state_root = state_root.resolve()

    def state_directory(self, reference: RunReference) -> Path:
        return self.state_root / identity(reference.tenant_id, reference.run_id)

    @asynccontextmanager
    async def lock(self, reference: RunReference, heartbeat=lambda: None):
        # A worker death releases flock. Never unlink lock files because a
        # replacement inode would allow concurrent attempts for the same run.
        self.state_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.state_root / (identity(reference.tenant_id, reference.run_id) + ".lock")
        with path.open("a") as stream:
            while True:
                try:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    heartbeat()
                    await asyncio.sleep(0.2)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)
