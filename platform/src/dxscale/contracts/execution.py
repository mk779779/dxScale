"""Versioned internal execution boundary; never include credentials in workflow inputs."""

import hashlib
import math
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PublishedImage = Annotated[str, Field(
    min_length=72, max_length=512,
    pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]*@sha256:[a-f0-9]{64}$",
)]

MAX_RESULT_BYTES = 262144
MAX_EVENT_STREAM_BYTES = 16 * 1024 * 1024
MAX_EVENT_LINE_BYTES = 65536
PLATFORM_EVENT_KEY_PREFIX = "platform:"


def execution_identity(tenant_id: str, run_id: str) -> str:
    """Return the stable name shared by execution resources and diagnostic lookups."""
    return "dxscale-" + hashlib.sha256(f"{tenant_id}\0{run_id}".encode()).hexdigest()[:40]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class RunReference(Contract):
    tenant_id: str
    run_id: str


class ExecutionLimits(Contract):
    timeout_seconds: int = Field(default=3600, ge=1, le=86400)
    memory_mb: int = Field(default=2048, ge=128, le=32768)
    cpus: float = Field(default=1, gt=0, le=16)
    max_cost_usd: float = Field(default=5, gt=0, le=10000)
    pids_limit: int = Field(default=128, ge=16, le=1024)


class CompletedRunAuthority(Contract):
    """Control-plane attestation of completed IDs, with no conversation content."""

    schema_version: Literal[1] = 1
    tenant_id: str = Field(min_length=1, max_length=128, strict=True)
    session_id: str = Field(min_length=1, max_length=128, strict=True)
    agent_version_id: str = Field(min_length=1, max_length=128, strict=True)
    completed_run_ids: list[str] = Field(max_length=24)
    overflowed: bool = Field(strict=True)

    @field_validator("schema_version", mode="before")
    @classmethod
    def exact_version(cls, value):
        if type(value) is not int or value != 1:
            raise ValueError("Unsupported authority schema version")
        return value

    @field_validator("completed_run_ids", mode="before")
    @classmethod
    def exact_unique_ids(cls, value):
        if not isinstance(value, list) or any(
            not isinstance(item, str) or not item or len(item) > 128 for item in value
        ):
            raise ValueError("Authority must contain bounded run IDs")
        if len(set(value)) != len(value):
            raise ValueError("Authority run IDs must be unique")
        return value

    @model_validator(mode="after")
    def overflow_has_no_partial_allowlist(self):
        if self.overflowed and self.completed_run_ids:
            raise ValueError("Overflow authority must not contain a partial allowlist")
        return self


class ExecutionRequest(RunReference):
    session_id: str
    agent_version_id: str
    image: str
    entrypoint: list[str]
    task: str
    limits: ExecutionLimits = Field(default_factory=ExecutionLimits)
    deadline_at: datetime | None = None
    workspace_key: str
    sdk_session_id: str | None = None
    allowed_tools: list[str] = Field(default_factory=list)
    # Optional solely for legacy callers; metadata service always populates it.
    # Managed history adapters must reject absent authority.
    completed_run_authority: CompletedRunAuthority | None = None

    @model_validator(mode="after")
    def authority_scope(self):
        authority = self.completed_run_authority
        if authority is not None and (
            authority.tenant_id != self.tenant_id
            or authority.session_id != self.session_id
            or authority.agent_version_id != self.agent_version_id
            or self.run_id in authority.completed_run_ids
        ):
            raise ValueError("Completed-run authority does not match execution scope")
        return self


class ExecutionEvent(Contract):
    event_key: str
    type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    schema_version: int = 1


class ExecutionResult(Contract):
    status: Literal["completed", "failed", "cancelled"]
    error_code: str | None = None
    sdk_session_id: str | None = None
    cost_usd: float = Field(default=0, ge=0)
    # Large/private results remain outside Temporal history.
    result: dict[str, Any] = Field(default_factory=dict)


def parse_execution_result(data: bytes) -> ExecutionResult:
    result = ExecutionResult.model_validate_json(data)
    if not math.isfinite(result.cost_usd):
        raise ValueError("invalid_usage")
    return result


def parse_execution_event(line: bytes) -> ExecutionEvent:
    if len(line) > MAX_EVENT_LINE_BYTES:
        raise ValueError("event_too_large")
    event = ExecutionEvent.model_validate_json(line)
    if event.schema_version != 1:
        raise ValueError("unsupported_event_schema")
    return event
