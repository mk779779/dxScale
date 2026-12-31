"""Public v1 request and response schemas."""
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from dxscale.contracts.capabilities import validate_capabilities
from dxscale.contracts.execution import ExecutionLimits, PublishedImage
from dxscale.contracts.source_provenance import SourceBuildIdentity

Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128)]
RunState = Literal["queued", "running", "completed", "failed", "cancelled"]


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentCreate(Request):
    name: str = Field(min_length=1, max_length=200, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")


class VersionCreate(Request):
    image: PublishedImage
    entrypoint: list[str] = Field(min_length=1, max_length=64)
    allowed_tools: list[str] = Field(default_factory=list, max_length=64)

    manifest: dict[str, Any] = Field(default_factory=dict)
    limits: ExecutionLimits = Field(default_factory=ExecutionLimits)
    source_build: SourceBuildIdentity | None = None

    @field_validator("manifest")
    @classmethod
    def supported_capabilities(cls, value):
        validate_capabilities(value.get("capabilities", []))
        return value

    @field_validator("entrypoint", "allowed_tools")
    @classmethod
    def nonempty_strings(cls, values: list[str]) -> list[str]:
        if any(not value or len(value) > 1024 or "\x00" in value for value in values):
            raise ValueError("values must be nonempty strings without NUL bytes (max 1024 chars)")
        return values


class SessionCreate(Request):
    pass


class SampleDeploy(Request):
    pass


class RunCreate(Request):
    agent_version_id: Identifier
    task: str = Field(min_length=1, max_length=1_000_000)
    limits: ExecutionLimits = Field(default_factory=ExecutionLimits)


# These models describe the existing wire responses in OpenAPI. Resource
# handlers continue to serialize their saved projections, including older
# result documents and any fields added by compatible server versions.
class AgentCreated(BaseModel):
    id: str
    agent_id: str
    name: str


class AgentView(BaseModel):
    id: str
    name: str
    version_count: int


class VersionCreated(BaseModel):
    id: str
    agent_version_id: str
    agent_id: str
    image: str
    entrypoint: list[str]
    allowed_tools: list[str]
    source_build: SourceBuildIdentity | None = None


class VersionView(BaseModel):
    id: str
    agent_id: str
    image: str
    entrypoint: list[str]
    allowed_tools: list[str]
    manifest: dict[str, Any]
    source_build: SourceBuildIdentity | None = None


class SessionCreated(BaseModel):
    id: str
    session_id: str
    workspace_key: str


class SessionView(BaseModel):
    id: str
    agent_version_id: str | None
    run_count: int


class SampleDeployment(BaseModel):
    agent_id: str
    agent_version_id: str


class SampleView(BaseModel):
    id: str
    name: str
    description: str
    example_task: str
    limits: ExecutionLimits
    agent_id: str | None
    agent_version_id: str | None


class SampleCatalog(BaseModel):
    items: list[SampleView]


class RunView(BaseModel):
    id: str
    run_id: str
    session_id: str
    agent_version_id: str
    status: RunState
    cancel_requested: bool
    result: Annotated[
        dict[str, Any] | None,
        Field(description="Saved terminal result, with workload output under result when present."),
    ]
    created_at: str | None
    events_url: str


class ConsoleRunView(RunView):
    task: str
    limits: dict[str, Any]
    finished_at: str | None
    agent_id: str
    agent_name: str


class RunSummary(BaseModel):
    id: str
    agent_id: str
    agent_name: str
    agent_version_id: str
    session_id: str
    status: RunState
    cancel_requested: bool
    created_at: str | None
    finished_at: str | None
    task_preview: str
    cost_usd: float | None
    cost_status: Literal["known", "unknown"]


class Page[Item](BaseModel):
    items: list[Item]
    next_cursor: str | None


class ArtifactView(BaseModel):
    id: str
    filename: str
    media_type: str
    size_bytes: int
    download_url: str


class ConsoleWorkspace(BaseModel):
    id: str
    name: str
    roles: list[str]
    active_runs: int
    concurrency_limit: int
    budget_usd: str
    reserved_usd: str
    spent_usd: str
    allowed_tools: list[str]


class ConsoleOverview(BaseModel):
    tenant: ConsoleWorkspace
    counts: dict[str, int]
    run_states: dict[RunState, int]
    recent_runs: list[RunSummary]


class ErrorDetail(BaseModel):
    code: str
    message: str


class ServiceFailure(BaseModel):
    error: ErrorDetail


class ValidationIssue(BaseModel):
    loc: list[str | int]
    msg: str
    type: str


class RequestValidationFailure(BaseModel):
    detail: list[ValidationIssue]


_ERRORS = {
    401: {
        "model": ServiceFailure,
        "description": "Missing or invalid credentials",
        "headers": {"WWW-Authenticate": {"schema": {"type": "string"}}},
    },
    403: {"model": ServiceFailure, "description": "Role or policy denied the operation"},
    404: {"model": ServiceFailure, "description": "Resource not found in this workspace"},
    409: {"model": ServiceFailure, "description": "Request conflicts with an existing resource"},
    413: {"model": ServiceFailure, "description": "Artifact exceeds the console download limit"},
    422: {
        "model": ServiceFailure | RequestValidationFailure,
        "description": "Request validation failed or a service rule rejected the request",
    },
    429: {"model": ServiceFailure, "description": "Workspace budget or concurrency limit reached"},
    502: {"model": ServiceFailure, "description": "Artifact is unavailable"},
    504: {"model": ServiceFailure, "description": "Artifact retrieval timed out"},
}


def bearer_errors(*statuses: int) -> dict:
    return {status: _ERRORS[status] for status in (401, 403, *statuses)}
