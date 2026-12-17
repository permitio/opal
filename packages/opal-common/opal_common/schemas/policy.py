from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class BaseSchema(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class DataModule(BaseSchema):
    path: str = Field(..., description="where to place the data module relative to opa data root")
    data: str = Field(..., description="data module file contents (json)")


class RegoModule(BaseSchema):
    path: str = Field(
        ...,
        description="path of policy module on disk, will be used to generate policy id",
    )
    package_name: str = Field(..., description="opa module package name")
    rego: str = Field(..., description="rego module file contents (text)")


class DeletedFiles(BaseSchema):
    data_modules: list[Path] = []
    policy_modules: list[Path] = []


class PolicyBundle(BaseSchema):
    # Keep policy and data contents out of ValidationError text.
    model_config = ConfigDict(hide_input_in_errors=True)

    manifest: list[str]
    hash: str = Field(..., description="commit hash (debug version)")
    old_hash: str | None = Field(None, description="old commit hash (in diff bundles)")
    data_modules: list[DataModule]
    policy_modules: list[RegoModule]
    deleted_files: DeletedFiles | None = None


class PolicyUpdateMessage(BaseSchema):
    old_policy_hash: str
    new_policy_hash: str
    changed_directories: list[str]


class PolicyUpdateMessageNotification(BaseSchema):
    update: PolicyUpdateMessage
    topics: list[str]
