from enum import StrEnum
from typing import Any, Self

from pydantic import BaseModel, Field, model_validator


class TransactionType(StrEnum):
    """Whether a store transaction wrote policy or data."""

    policy = "policy"
    data = "data"


class RemoteStatus(BaseModel):
    """The status of a remote data or policy source in a store transaction."""

    remote_url: str | None = Field(None, description="Url of remote data/policy source")
    succeed: bool = Field(default=True, description="Is request succeed")
    error: str | None = Field(None, description="If failed contains the type of exception")


class StoreTransaction(BaseModel):
    """Represents a transaction of policy or data to OPA."""

    id: str = Field(..., description="The id of the transaction")
    actions: list[str] = Field(
        ..., description="The write actions performed as part of the transaction"
    )
    transaction_type: TransactionType | None = Field(
        None, description="Type of transaction,is it data/policy transaction"
    )
    success: bool = Field(
        default=False, description="Whether or not the transaction was successful"
    )
    error: str = Field("", description="Error message in case of failure, defaults to empty string")
    creation_time: str | None = Field(None, description="Creation time for this store transaction")
    end_time: str | None = Field(None, description="Finish time for this store transaction")
    remotes_status: list[RemoteStatus] | None = Field(
        None,
        description="List of the remote sources for this transaction and their status",
    )


class JSONPatchAction(BaseModel):
    """Abstract base class for JSON patch actions (RFC 6902)."""

    op: str = Field(..., description="patch action to perform")
    path: str = Field(..., description="target location in modified json")
    value: Any | None = Field(None, description="json document, the operand of the action")
    from_field: str | None = Field(None, description="source location in json", alias="from")

    @model_validator(mode="after")
    def value_must_be_present(self) -> Self:
        """Require a ``value`` for the add and replace operations."""
        if self.op in ["add", "replace"] and self.value is None:
            # NOTE: pydantic v1 wrapped TypeError from a validator into a
            # ValidationError; pydantic v2 only wraps ValueError/AssertionError
            # and lets TypeError escape. Raise ValueError to keep the caller
            # contract (a ValidationError) identical to v1.
            msg = "'value' must be present when op is either add or replace"
            raise ValueError(msg)
        return self
