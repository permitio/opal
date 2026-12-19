import inspect
import re
from annotationlib import Format

# module_annotations_test evaluates ConfiEntry's annotations.
from collections.abc import Callable  # noqa: TC003  # see above
from enum import Enum
from typing import Any, Protocol, override

import click
from decouple import undefined
from opal_common.logging_utils.errors import describe_validation_error
from pydantic import ValidationError

#: Entry keys treated as sensitive even when not flagged ``sensitive=True``.
SENSITIVE_KEY_PATTERN = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASSPHRASE|API_KEY|PRIVATE_KEY|SSH_KEY", re.IGNORECASE
)
#: How a sensitive entry's value is shown in a printed config or ``--help``.
REDACTED = "<redacted>"


def is_sensitive(key: str, *, flagged: bool) -> bool:
    """Whether an entry is sensitive.

    An entry is sensitive when flagged ``sensitive=True``, or when its key
    is named like a credential.
    """
    return flagged or SENSITIVE_KEY_PATTERN.search(key) is not None


def holds_no_credential(value: object) -> bool:
    """Whether a value is shown even for a sensitive entry.

    Unset, empty, flag and enum values (e.g. ``AUTH_PRIVATE_KEY_FORMAT``,
    caught by the name fallback) are shown even for a sensitive entry.
    """
    return (
        value is None
        or value is undefined
        or (isinstance(value, str) and not value)
        or isinstance(value, (bool, Enum))
    )


class FromStr:
    """Placeholder for values parsed from strings into more complex objects.

    On a ValueError while parsing a CLI option, click prints the rejected value
    itself (click < 8.2) or the error's str() - which for a pydantic error
    embeds the input. Errors that could carry the value are raised as
    ``click.BadParameter``, which click prints as given.
    """

    def __init__(
        self, value_type: object, cast: Callable[..., object], *, sensitive: bool = False
    ) -> None:
        self._type = value_type
        self.cast = cast
        self._sensitive = sensitive

    def __call__(self, arg: object) -> object:
        """Parse a CLI option's value with the entry's cast.

        Raises:
            click.BadParameter: The value is invalid, and the error could carry it.
        """
        if arg is undefined:
            return undefined
        try:
            return self.cast(arg)
        except ValidationError as err:
            raise click.BadParameter(describe_validation_error(err)) from None
        except ValueError as err:
            if not self._sensitive:
                raise
            # e.g. a private key that does not load - click < 8.2 would print it
            msg = f"could not be parsed ({type(err).__name__})"
            raise click.BadParameter(msg) from None

    @property
    def __name__(self) -> str:
        if hasattr(self._type, "__name__"):
            return f"<{self._type.__name__}>"
        return repr(self._type)


def no_cast(value: object) -> object:
    """The cast of an entry that keeps its value as it is."""
    return value


class ConfiEntry:
    """A configuration entry: its key, default, cast and CLI option."""

    key: str
    type: object
    default: object
    description: str | None
    cast: Callable[..., object]
    cast_from_json: Callable[..., object]
    kwargs: dict[str, Any]
    flags: list[str] | None
    sensitive: bool
    value: object

    def __init__(
        self,
        key: str,
        *,
        default: object = undefined,
        description: str | None = None,
        cast: Callable[..., object] = no_cast,
        cast_from_json: Callable[..., object] = no_cast,
        type: object = str,  # noqa: A002  # public keyword argument, as ConfiEntry.type
        index: int = -1,
        flags: list[str] | None = None,
        sensitive: bool = False,
        **kwargs: Any,
    ) -> None:
        self.key = key
        # sorting index
        self.index = index
        self.default = default
        self.description = description
        self.cast = cast
        self.cast_from_json = cast_from_json
        self.type = type
        self.kwargs = kwargs
        self.flags = flags
        self.sensitive = is_sensitive(key, flagged=sensitive)
        self.value = undefined

    def get_cli_type(self) -> object:
        """The click type of the entry's CLI option."""
        if isinstance(self.type, click.ParamType):
            return self.type
        if self.type in {str, int, float, list, dict, bool}:
            return self.type
        return FromStr(self.type, self.cast, sensitive=self.sensitive)

    def get_cli_option_kwargs(self) -> dict[str, Any]:
        """The keyword arguments of the entry's ``click.option``."""
        res: dict[str, Any] = {
            "type": self.get_cli_type(),
        }
        if self.description is not None:
            res["help"] = self.description
        if self.default is not undefined:
            res["default"] = self.value if self.value is not undefined else self.default
            res["show_default"] = self.default
            if self.sensitive and not holds_no_credential(self.default):
                # click renders a non-str show_default as the default it was given,
                # i.e. the value resolved from the environment.
                res["show_default"] = REDACTED
        return res


class _HasEntries(Protocol):
    """What ConfiDelay reads of a Confi, whose module imports this one."""

    @property
    def entries(self) -> dict[str, ConfiEntry]: ...


class ConfiDelay:
    """Delay loaded confi entry default values."""

    def __init__(self, value: object, index: int = -1) -> None:
        self._value = value
        # sorting index
        self.index = index

    @property
    def value(self) -> object:
        """The delayed value: a str to format, or a callable to call."""
        return self._value

    def eval(self, config: _HasEntries | None = None) -> object:
        """The value, formatted with or called with the loaded entries of ``config``.

        Args:
            config: The configuration set whose loaded entries the value reads.

        Returns:
            The formatted str, the callable's result, or None for any other value.
        """
        values = {k: v.value for k, v in config.entries.items()} if config else {}
        if isinstance(self._value, str):
            return self._value.format(**values)
        if callable(self._value):
            # The parameter names, read as inspect.getcallargs(self._value) did.
            callargs = inspect.signature(
                self._value, follow_wrapped=False, annotation_format=Format.FORWARDREF
            ).bind()
            callargs.apply_defaults()
            args = {k: values.get(k, undefined) for k in callargs.arguments}
            return self._value(**args)
        return None

    @override
    def __repr__(self) -> str:
        try:
            return f"<Delayed {self.eval()}>"
        except BaseException:  # noqa: BLE001  # a repr shows the raw value when eval fails
            return f"<Delayed {self._value}>"
