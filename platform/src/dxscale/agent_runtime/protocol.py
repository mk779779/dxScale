"""Bounded, durable v1 files consumed by the execution connector."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from dxscale.contracts.execution import ExecutionEvent, ExecutionResult

MAX_EVENT_BYTES = 65536
MAX_EVENTS = 10000
MAX_RESULT_BYTES = 131072


def run_directory(workspace: Path, run_id: str) -> Path:
    return workspace / ".dxscale" / "runs" / hashlib.sha256(run_id.encode()).hexdigest()


class EventWriter:
    def __init__(self, directory: Path):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        self.sequence = 0

    def emit(self, kind: str, payload: dict) -> None:
        if self.sequence >= MAX_EVENTS:
            raise ValueError("Event count exceeds limit")
        event = ExecutionEvent(event_key=f"sdk-v1:{self.sequence}", type=kind, payload=payload)
        data = event.model_dump_json().encode() + b"\n"
        if len(data) > MAX_EVENT_BYTES:
            raise ValueError("Event exceeds limit")
        with (self.directory / "events.jsonl").open("ab") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        self.sequence += 1

    def finish(self, result: ExecutionResult) -> None:
        data = result.model_dump_json().encode()
        if len(data) > MAX_RESULT_BYTES:
            raise ValueError("Result exceeds limit")
        temporary = self.directory / "result.tmp"
        with temporary.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.directory / "result.json")
        descriptor = os.open(self.directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
