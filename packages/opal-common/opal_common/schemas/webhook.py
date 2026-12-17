from enum import StrEnum

from opal_common.schemas.policy import BaseSchema
from pydantic import Field


class SecretTypeEnum(StrEnum):
    """Is the passed secret in the webhook a token or a signature on the request body."""

    token = "token"  # noqa: S105  # an enum member's name and value, not a secret
    signature = "signature"


class GitWebhookRequestParams(BaseSchema):
    """Where the server finds a git webhook's secret and event in its request."""

    secret_header_name: str = Field(
        ...,
        description="The HTTP header holding the secret",
    )
    secret_type: SecretTypeEnum = Field(
        ...,
        description=SecretTypeEnum.__doc__,
    )
    secret_parsing_regex: str = Field(
        ...,
        description="The regex used to parse out the actual signature from the header. "
        "Use '(.*)' for the entire value",
    )
    event_header_name: str | None = Field(
        default=None,
        description="The HTTP header holding the event information "
        "(used instead of event_request_key)",
    )
    event_request_key: str | None = Field(
        default=None,
        description="The JSON object key holding the event information "
        "(used instead of event_header_name)",
    )
    push_event_value: str = Field(
        ...,
        description="The event value indicating a Git push",
    )
    match_sender_url: bool = Field(
        default=True,
        description="Should OPAL verify that the sender url matches the tracked repo URL, "
        "and drop the webhook request otherwise?",
    )
