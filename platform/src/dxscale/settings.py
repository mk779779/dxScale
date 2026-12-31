"""Shared process configuration. Secrets are read from environment, never workflow inputs."""

from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from dxscale.contracts.source_provenance import SourceBuildBinding


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DXSCALE_", env_file=".env", extra="ignore")
    database_url: str = "postgresql+asyncpg://dxscale:dxscale@localhost:5432/dxscale"
    temporal_address: str = "localhost:7233"
    temporal_namespace: str = "default"
    temporal_task_queue: str = "dxscale-runs-v1"
    outbox_poll_seconds: float = 1.0
    approved_agent_images: list[str] = []
    approved_source_builds: list[SourceBuildBinding] = []
    console_sample_image: str | None = None
    sse_poll_seconds: float = 0.5
    s3_endpoint_url: str | None = None
    s3_public_endpoint_url: str | None = None
    s3_access_key_id: str | None = None
    s3_secret_access_key: str | None = None
    s3_region: str = "us-east-1"
    s3_bucket: str = "dxscale-artifacts"
    artifact_url_expiry_seconds: int = 300
    workspace_root: str = "/var/lib/dxscale/workspaces"
    docker_host: str | None = None
    anthropic_api_key: str | None = None
    agent_network: str = "bridge"

    @field_validator("approved_source_builds")
    @classmethod
    def unique_source_builds(cls, bindings: list[SourceBuildBinding]) -> list[SourceBuildBinding]:
        keys = {(binding.workspace_id, binding.source_build.build_id) for binding in bindings}
        if len(keys) != len(bindings):
            raise ValueError("Each build ID must have one binding per workspace")
        return bindings


@lru_cache
def get_settings() -> Settings:
    return Settings()
