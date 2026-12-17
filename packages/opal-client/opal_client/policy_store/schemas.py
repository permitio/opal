from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, field_validator


class PolicyStoreTypes(Enum):
    """The kinds of policy store an OPAL client can keep up to date."""

    OPA = "OPA"
    CEDAR = "CEDAR"
    MOCK = "MOCK"


class PolicyStoreAuth(Enum):
    """How the OPAL client authenticates to its policy store."""

    NONE = "none"
    TOKEN = "token"  # noqa: S105  # the name of an auth type, not a credential
    OAUTH = "oauth"
    TLS = "tls"


class PolicyStoreDetails(BaseModel):
    """Represents a policy store endpoint.

    Contains the policy store's:
    - location (url)
    - type
    - credentials.
    """

    model_config = ConfigDict(use_enum_values=True, populate_by_name=True)

    type: PolicyStoreTypes = Field(
        PolicyStoreTypes.OPA,
        description="the type of policy store, currently only OPA is officially supported",
    )
    url: str = Field(
        ...,
        description="the url that OPA can be found in. if localhost is the host - "
        "it means OPA is on the same hostname as OPAL client.",
    )
    token: str | None = Field(
        None, description="optional access token required by the policy store"
    )

    auth_type: PolicyStoreAuth = Field(
        PolicyStoreAuth.NONE,
        description="the type of authentication is supported for the policy store.",
    )

    oauth_client_id: str | None = Field(
        None, description="optional OAuth client id required by the policy store"
    )
    oauth_client_secret: str | None = Field(
        None, description="optional OAuth client secret required by the policy store"
    )
    oauth_server: str | None = Field(
        None, description="optional OAuth server required by the policy store"
    )

    @field_validator("type")
    @classmethod
    def force_enum(cls, v: object) -> PolicyStoreTypes:
        """Turn the stored value of ``type`` (its enum value) back into the enum member."""
        if isinstance(v, str):
            return PolicyStoreTypes(v)
        if isinstance(v, PolicyStoreTypes):
            return v
        msg = f"invalid value: {v}"
        raise ValueError(msg)
