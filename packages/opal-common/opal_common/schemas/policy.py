from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_serializer


class BaseSchema(BaseModel):
    """Base of the policy and scope schemas: also validates from an object's attributes."""

    model_config = ConfigDict(from_attributes=True)


class DataModule(BaseSchema):
    """A data module of a policy bundle: a data file and where to place it."""

    path: str = Field(..., description="where to place the data module relative to opa data root")
    data: str = Field(..., description="data module file contents (json)")


class RegoModule(BaseSchema):
    """A rego policy module of a policy bundle."""

    path: str = Field(
        ...,
        description="path of policy module on disk, will be used to generate policy id",
    )
    package_name: str = Field(..., description="opa module package name")
    rego: str = Field(..., description="rego module file contents (text)")


class DeletedFiles(BaseSchema):
    """The data and policy modules a diff bundle deletes."""

    data_modules: list[Path] = []
    policy_modules: list[Path] = []


class PolicyBundle(BaseSchema):
    """The policy and data modules of a policy, whole or as a diff from ``old_hash``."""

    # Keep policy and data contents out of ValidationError text.
    model_config = ConfigDict(hide_input_in_errors=True)

    manifest: list[str]
    hash: str = Field(..., description="commit hash (debug version)")
    old_hash: str | None = Field(None, description="old commit hash (in diff bundles)")
    data_modules: list[DataModule]
    policy_modules: list[RegoModule]
    deleted_files: DeletedFiles | None = None


class PolicyUpdateMessage(BaseSchema):
    """A change of the policy from one commit hash to another."""

    old_policy_hash: str
    new_policy_hash: str
    changed_directories: list[str]
    source_id: str | None = None

    @model_serializer(mode="wrap")
    def _serialize_without_default_source_id(self, handler: Any) -> Any:
        serialized = handler(self)
        if self.source_id is None:
            serialized.pop("source_id", None)
        return serialized


class PolicyUpdateMessageNotification(BaseSchema):
    """A policy update message and the topics it is published on."""

    update: PolicyUpdateMessage
    topics: list[str]
