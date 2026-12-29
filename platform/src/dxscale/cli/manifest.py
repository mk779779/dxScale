"""Local manifest validation; server policy remains the approval authority."""
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from dxscale.contracts.capabilities import validate_capabilities
from dxscale.contracts.execution import ExecutionLimits


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1]
    name: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
    description: str = Field(default="", max_length=4000)
    image: str = Field(min_length=72, max_length=512, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._:/-]*@sha256:[0-9a-f]{64}$")
    entrypoint: list[str] = Field(
        default_factory=lambda: ["python", "-m", "dxscale.agent_runtime.main"],
        min_length=1, max_length=32,
    )
    allowed_tools: list[str] = Field(default_factory=list, max_length=64)
    capabilities: list[Literal["completed-turn-history-v1"]] = Field(default_factory=list)
    limits: ExecutionLimits = Field(default_factory=ExecutionLimits)

    @field_validator("capabilities", mode="before")
    @classmethod
    def known_capabilities(cls, value):
        return validate_capabilities(value)

    @field_validator("entrypoint", "allowed_tools")
    @classmethod
    def nonempty_args(cls, value: list[str]) -> list[str]:
        if any(not arg or len(arg) > 1024 or "\x00" in arg for arg in value):
            raise ValueError("entrypoint arguments must be nonempty and contain no NUL")
        return value

    @classmethod
    def load(cls, path: Path) -> "Manifest":
        if path.is_dir():
            path = path / "dxscale.yaml"
        if path.stat().st_size > 1024 * 1024:
            raise ValueError("manifest exceeds 1 MiB")
        return cls.model_validate(yaml.safe_load(path.read_text()))

    def version_payload(self) -> dict:
        return {**self.model_dump(include={"image", "entrypoint", "allowed_tools", "limits"}),
                "manifest": self.model_dump()}
