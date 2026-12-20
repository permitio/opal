import re
from enum import Enum
from typing import TYPE_CHECKING, Any, ClassVar

from opal_common.logging_utils.redaction import RedactedReprMixin
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

if TYPE_CHECKING:
    from collections.abc import Iterable

HOST_ADDR_PATTERN = re.compile(r"^(?P<addr>(?:\d{1,3}\.){3}\d{1,3}|)(?::(?P<port>\d+))?$")


def _cli_alias(field_name: str) -> str:
    """Converts a field named tls_private_key_file to --tls-private-key-file.

    To be used by the opa/cedar cli. Was a ``Config.alias_generator`` classmethod
    under pydantic v1; v2 takes the generator as a plain callable on
    ``model_config``.
    """
    return "--{}".format(field_name.replace("_", "-"))


class LogLevel(str, Enum):  # noqa: UP042  # StrEnum would change how members format
    """The log level of OPA's logs."""

    info = "info"
    debug = "debug"
    error = "error"


class AuthenticationScheme(str, Enum):  # noqa: UP042  # StrEnum would change how members format
    """How clients authenticate to the policy engine."""

    off = "off"
    token = "token"  # noqa: S105  # the name of a scheme, not a secret
    tls = "tls"


class AuthorizationScheme(str, Enum):  # noqa: UP042  # StrEnum would change how members format
    """Whether OPA applies its authz policy to each request."""

    off = "off"
    basic = "basic"


class OpaServerOptions(BaseModel):
    """Options to configure OPA server (apply when choosing to run OPA inline).

    Security options are explained here in detail:
    https://www.openpolicyagent.org/docs/latest/security/
    these include:
    - addr (use https:// to apply TLS on OPA server)
    - authentication (affects how clients are authenticating to OPA server)
    - authorization (toggles the data.system.authz.allow document as the authz policy applied on
      each request)
    - tls_ca_cert_file (CA cert for the CA signing on *client* tokens, when authentication=tls is
      on)
    - tls_cert_file (TLS cert for the OPA server HTTPS)
    - tls_private_key_file (TLS private key for the OPA server HTTPS)
    """

    addr: str = Field(
        "127.0.0.1:8181",
        description="listening address of the opa server (e.g., [ip]:<port> for TCP). "
        "Loopback by default, since OPA checks no caller by default: set "
        '"0.0.0.0:8181" for other containers or hosts to reach it',
    )
    authentication: AuthenticationScheme = Field(
        AuthenticationScheme.off, description="opa authentication scheme (default off)"
    )
    authorization: AuthorizationScheme = Field(
        AuthorizationScheme.off, description="opa authorization scheme (default off)"
    )
    config_file: str | None = Field(
        None,
        description="path of opa configuration file (format defined here: "
        "https://www.openpolicyagent.org/docs/latest/configuration/)",
    )
    tls_ca_cert_file: str | None = Field(None, description="path of TLS CA cert file")
    tls_cert_file: str | None = Field(None, description="path of TLS certificate file")
    tls_private_key_file: str | None = Field(None, description="path of TLS private key file")
    tls_cert_refresh_period: str | None = Field(
        None,
        description="how often OPA should check the TLS certificate and private key file for "
        "changes",
    )
    log_level: LogLevel = Field(LogLevel.info, description="log level for opa logs")
    files: list[str] | None = Field(
        None,
        description="list of built-in rego policies and data.json files that must be loaded into "
        "OPA on startup. e.g: system.authz policy when using --authorization=basic, see: "
        "https://www.openpolicyagent.org/docs/latest/security/#authentication-and-authorization",
    )
    v0_compatible: bool = Field(
        default=False,
        description="set to true to enable the OPA v0 compatibility mode (default false)",
    )

    model_config = ConfigDict(
        use_enum_values=True,
        populate_by_name=True,
        alias_generator=_cli_alias,
        hide_input_in_errors=True,
    )

    def get_cli_options_dict(self) -> dict[str, Any]:
        """Returns a dict that can be passed to the OPA cli.

        Dumped in JSON mode so enum members come out as their values.
        ``use_enum_values`` is applied at *validation* time under pydantic v2,
        and defaults are not validated - so a field left at its default (the
        default production path: ``OpaServerOptions.model_validate({})``) keeps
        the enum member, and python-mode ``model_dump()`` does not unwrap it.
        ``runner.py`` then f-strings the value into argv, which renders
        ``LogLevel.info`` rather than ``info`` (``Enum.__format__`` changed in
        3.11) and OPA rejects the flag at parse time.
        """
        return self.model_dump(
            mode="json",
            exclude_none=True,
            by_alias=True,
            exclude={"files", "v0_compatible"},
        )


class CedarServerOptions(RedactedReprMixin, BaseModel):
    """Options to configure the Cedar agent (apply when choosing to run Cedar inline).

    An option that is not one of these is refused.
    """

    # printed by print-config as part of INLINE_CEDAR_CONFIG
    _redacted_repr_fields: ClassVar[set[str]] = {"authentication_token"}

    addr: str = Field(
        "127.0.0.1:8180",
        description="listening address of the Cedar agent (e.g., [ip]:<port> for TCP). "
        "Loopback by default, since the agent checks no caller by default: set "
        '"0.0.0.0:8180" for other containers or hosts to reach it',
    )
    authentication: AuthenticationScheme = Field(
        AuthenticationScheme.off,
        description="Cedar agent authentication scheme (default off)",
    )
    authentication_token: str | None = Field(
        None,
        validate_default=True,
        description="If authentication is 'token', this specifies the token to use.",
    )

    model_config = ConfigDict(
        use_enum_values=True,
        populate_by_name=True,
        alias_generator=_cli_alias,
        extra="forbid",
        hide_input_in_errors=True,
    )

    @field_validator("authentication")
    @classmethod
    def validate_authentication(cls, v: AuthenticationScheme) -> AuthenticationScheme:
        """Refuses any scheme but off and token, the two the Cedar agent supports."""
        if v not in [AuthenticationScheme.off, AuthenticationScheme.token]:
            msg = "Invalid AuthenticationScheme for Cedar."
            raise ValueError(msg)
        return v

    @field_validator("authentication_token")
    @classmethod
    def validate_authentication_token(cls, v: str | None, info: ValidationInfo) -> str | None:
        """Requires a token when the authentication scheme is token.

        Without one the Cedar agent answers anyone, and with an empty one
        whoever sends an empty ``Authorization`` header.
        """
        if info.data.get("authentication") == AuthenticationScheme.token and v in (None, ""):
            msg = 'must be set, and not be empty, with "authentication": "token"'
            raise ValueError(msg)
        return v

    def get_env(self) -> dict[str, str]:
        """Environment variables for cedar-agent.

        The token goes in ``CEDAR_AGENT_AUTHENTICATION``, not in argv,
        which every user of the host can read.
        """
        if (
            self.authentication == AuthenticationScheme.token
            and self.authentication_token is not None
        ):
            return {"CEDAR_AGENT_AUTHENTICATION": self.authentication_token}
        return {}

    def get_args(self) -> Iterable[str]:
        """Yields the cedar-agent's command line arguments: its address and port.

        Raises:
            ValueError: if addr is not of the form [ip]:<port>.
        """
        match = HOST_ADDR_PATTERN.match(self.addr)
        if not match:
            msg = (
                f"Invalid addr format: {self.addr}. Expected [ip]:<port>, "
                "e.g. '127.0.0.1:8180', ':8180'"
            )
            raise ValueError(msg)

        yield "--addr"
        yield match.group("addr") or "0.0.0.0"  # noqa: S104  # no ip in addr: every interface
        yield "--port"
        yield match.group("port") or "8180"
