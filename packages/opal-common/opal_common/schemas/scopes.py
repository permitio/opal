from opal_common.schemas.data import DataSourceConfig
from opal_common.schemas.policy import BaseSchema
from opal_common.schemas.policy_source import GitPolicyScopeSource
from opal_common.topics.utils import scope_ids_in
from pydantic import ConfigDict, Field, ValidationInfo, field_validator

# The validation context a stored scope is read with: its id is taken as it
# was stored, so that a scope stored before ids were checked is still read.
STORED_SCOPE_CONTEXT = {"stored_scope": True}

# The largest revision: a signed 64-bit integer's, which every JSON reader and
# database a writer may keep it in can hold.
_MAX_REVISION = 2**63 - 1


def scope_id_refusal(scope_id: str) -> str | None:
    """Why ``scope_id`` cannot be a new scope's id; None when it can.

    The server takes the text before each ``:policy:`` and ``:data:`` in a
    topic for a scope the topic belongs to (scope_ids_in). An id that holds
    one of them (``x:data:y``), or ends where its topics complete one
    (``x:data``), makes ``<scope_id>:policy:...`` and ``<scope_id>:data:...``
    topics of another scope too, so a client whose token lists only this
    scope could not subscribe to them.
    """
    own_topics = (f"{scope_id}:policy:.", f"{scope_id}:data:policy_data")
    if all(owner == scope_id for topic in own_topics for owner in scope_ids_in(topic)):
        return None
    return (
        f"scope_id {scope_id!r} holds ':data:' or ':policy:', or ends in ':data' "
        "or ':policy', so its topics would also be another scope's"
    )


class Scope(BaseSchema):
    """A scope: a policy source and data sources of its own, served to its clients."""

    # The top-level model's config decides whether a ValidationError renders
    # the rejected input, so this also covers errors raised inside ``policy``
    # (git auth) and ``data`` (fetcher config) while validating a Scope.
    model_config = ConfigDict(hide_input_in_errors=True)

    scope_id: str = Field(..., description="Scope ID")
    policy: GitPolicyScopeSource = Field(..., description="Policy source")
    data: DataSourceConfig = Field(
        DataSourceConfig(entries=[]), description="Data source configuration"
    )
    # Left out of every dump while it is None, so the record of a scope that has
    # none is stored as it was before there were revisions.
    revision: int | None = Field(
        None,
        ge=0,
        le=_MAX_REVISION,
        strict=True,
        exclude_if=lambda value: value is None,
        description="The number the writer of the scopes gives this version of the "
        "scope, higher for each newer one: a PUT with a lower revision than the "
        "stored scope's is ignored",
    )

    @field_validator("scope_id")
    @classmethod
    def _scope_id_names_only_its_own_topics(cls, scope_id: str, info: ValidationInfo) -> str:
        """Refuse an id scope_id_refusal refuses, unless the scope is read from the store.

        A stored scope is read with STORED_SCOPE_CONTEXT.
        """
        if isinstance(info.context, dict) and info.context.get("stored_scope"):
            return scope_id
        refusal = scope_id_refusal(scope_id)
        if refusal is not None:
            raise ValueError(refusal)
        return scope_id
