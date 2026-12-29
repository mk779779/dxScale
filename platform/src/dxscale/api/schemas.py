"""Strict public API request schemas; tenant scope always comes from credentials."""
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from dxscale.contracts.capabilities import validate_capabilities
from dxscale.contracts.execution import ExecutionLimits

Identifier = Annotated[str, StringConstraints(min_length=1, max_length=128)]


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentCreate(Request):
    name: str = Field(min_length=1, max_length=200, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")


class VersionCreate(Request):
    image: str = Field(
        min_length=72, max_length=512,
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]*@sha256:[a-f0-9]{64}$",
    )
    entrypoint: list[str] = Field(min_length=1, max_length=64)
    allowed_tools: list[str] = Field(default_factory=list, max_length=64)

    manifest: dict[str, Any] = Field(default_factory=dict)
    limits: ExecutionLimits = Field(default_factory=ExecutionLimits)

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


class RunCreate(Request):
    agent_version_id: Identifier
    task: str = Field(min_length=1, max_length=1_000_000)
    limits: ExecutionLimits = Field(default_factory=ExecutionLimits)
