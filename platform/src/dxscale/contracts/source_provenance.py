"""Identity supplied by a reviewed source build and its operator binding."""

from typing import Annotated

from pydantic import Field, field_validator, model_validator

from dxscale.contracts.execution import Contract, PublishedImage

OpaqueIdentifier = Annotated[str, Field(
    min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$",
)]


class SourceBuildIdentity(Contract):
    repository_id: OpaqueIdentifier
    commit_sha: str = Field(pattern=r"^([a-f0-9]{40}|[a-f0-9]{64})$")
    build_id: OpaqueIdentifier
    image_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")

    @field_validator("commit_sha")
    @classmethod
    def nonzero_commit(cls, value: str) -> str:
        if not value.strip("0"):
            raise ValueError("The null Git object ID cannot identify a commit")
        return value

    def matches_image(self, image: str) -> bool:
        return image.endswith(f"@{self.image_digest}")


class SourceBuildBinding(Contract):
    workspace_id: str = Field(min_length=1, max_length=36)
    image: PublishedImage
    source_build: SourceBuildIdentity

    @model_validator(mode="after")
    def image_matches_digest(self):
        if not self.source_build.matches_image(self.image):
            raise ValueError("The source build digest must match the bound image")
        return self
