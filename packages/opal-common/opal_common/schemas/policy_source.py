from typing import ClassVar, Literal

from opal_common.logging_utils.redaction import RedactedReprMixin
from opal_common.schemas.policy import BaseSchema
from pydantic import ConfigDict, Field

# The auth models below carry git auth material. ``RedactedReprMixin`` masks it
# in repr/str (log rendering) and ``hide_input_in_errors`` keeps it out of the
# text of a ValidationError raised while validating the model directly. Neither
# changes ``model_dump()`` / ``model_dump_json()``, so the wire format and the
# records persisted in Redis are unaffected.


class NoAuthData(BaseSchema):
    """No auth: the policy repository is read without credentials."""

    auth_type: Literal["none"] = "none"


class SSHAuthData(RedactedReprMixin, BaseSchema):
    """SSH key auth to the policy repository."""

    model_config = ConfigDict(hide_input_in_errors=True)
    _redacted_repr_fields: ClassVar[set[str]] = {"private_key"}

    auth_type: Literal["ssh"] = "ssh"
    username: str = Field(..., description="SSH username")
    public_key: str | None = Field(None, description="SSH public key")
    private_key: str = Field(..., description="SSH private key")


class GitHubTokenAuthData(RedactedReprMixin, BaseSchema):
    """GitHub personal access token auth to the policy repository."""

    model_config = ConfigDict(hide_input_in_errors=True)
    _redacted_repr_fields: ClassVar[set[str]] = {"token"}

    auth_type: Literal["github_token"] = "github_token"
    token: str = Field(..., description="Github Personal Access Token (PAI)")


class UserPassAuthData(RedactedReprMixin, BaseSchema):
    """Username and password auth to the policy repository."""

    model_config = ConfigDict(hide_input_in_errors=True)
    _redacted_repr_fields: ClassVar[set[str]] = {"password"}

    auth_type: Literal["userpass"] = "userpass"
    username: str = Field(..., description="Username")
    password: str = Field(..., description="Password")


class BasePolicyScopeSource(RedactedReprMixin, BaseSchema):
    """Where a scope's policy comes from, and which of its files make the bundle."""

    model_config = ConfigDict(hide_input_in_errors=True)
    # ``url`` can embed ``user:token@`` or ``?token=``; redact_url strips those
    # while keeping the host and path visible.
    _redacted_url_fields: ClassVar[set[str]] = {"url"}

    source_type: str
    url: str
    auth: NoAuthData | SSHAuthData | GitHubTokenAuthData | UserPassAuthData = Field(
        ..., discriminator="auth_type"
    )
    directories: list[str] = Field(["."], description="Directories to include")
    extensions: list[str] = Field([".rego", ".json"], description="File extensions to use")
    bundle_ignore: list[str] | None = Field(None, description="glob paths to omit from bundle")
    manifest: str = Field(".manifest", description="path to manifest file")
    poll_updates: bool = Field(
        default=False, description="Whether OPAL should check for updates periodically"
    )


class GitPolicyScopeSource(BasePolicyScopeSource):
    """A scope's policy source in a git repository, tracking one branch."""

    branch: str = Field("main", description="Git branch to track")
