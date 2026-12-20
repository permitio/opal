import inspect
import re
import string
from annotationlib import Format

# module_annotations_test evaluates ConfiEntry's and ConfiDelay's annotations.
from collections.abc import Callable, Mapping  # noqa: TC003  # see above
from enum import Enum
from typing import Any, Protocol, cast, override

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
#: The entry types whose command-line option click reads itself. The others, a list among
#: them, are read with the entry's cast, as the environment's value is.
_CLICK_TYPES = (str, int, float, dict, bool)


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

    On a ValueError while parsing a CLI option, click prints the error's
    str() - which for a pydantic error embeds the input. Errors that could
    carry the value are raised as ``click.BadParameter``, which click prints
    as given.
    """

    def __init__(
        self, value_type: object, cast: Callable[..., object], *, sensitive: bool = False
    ) -> None:
        self._type = value_type
        self.cast = cast
        self._sensitive = sensitive

    def __call__(self, arg: object) -> object:
        """Parse a CLI option's value with the entry's cast.

        The option's default, which click passes here too, is the loaded value: it is kept.

        Raises:
            click.BadParameter: The value is invalid, and the error could carry it.
        """
        # opal_common.confi.confi imports this module.
        from opal_common.confi.confi import UnreadableValueError  # noqa: PLC0415  # see above

        if not isinstance(arg, str):
            return arg
        try:
            return self.cast(arg)
        except ValidationError as err:
            raise click.BadParameter(describe_validation_error(err)) from None
        except UnreadableValueError:
            # Its message says what is wrong, and leaves the value out.
            raise
        except ValueError as err:
            if not self._sensitive:
                raise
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
    #: What made the entry from the values of others, as a key's entry is from its format's.
    #: None for an entry declared as it is.
    delay: ConfiDelay | None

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
        self.delay = None

    def get_cli_type(self) -> object:
        """The click type of the entry's CLI option."""
        option_type = self.type
        if not isinstance(option_type, click.ParamType) and option_type not in _CLICK_TYPES:
            option_type = FromStr(option_type, self.cast, sensitive=self.sensitive)
        if self.delay is None:
            return option_type
        return DelayedEntryOption(self.delay, click.types.convert_type(option_type).name)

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


def _parameter_names(function: Callable[..., object]) -> list[str]:
    """The parameters of ``function``, which all have defaults, as inspect.getcallargs read them."""
    callargs = inspect.signature(
        function, follow_wrapped=False, annotation_format=Format.FORWARDREF
    ).bind()
    callargs.apply_defaults()
    return list(callargs.arguments)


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

    @property
    def reads(self) -> set[str]:
        """The names of the entries the value is computed from."""
        if isinstance(self._value, str):
            # "{NAME.attribute}" and "{NAME[key]}" read NAME.
            return {
                re.split(r"[.\[]", field, maxsplit=1)[0]
                for _, field, _, _ in string.Formatter().parse(self._value)
                if field is not None
            }
        if callable(self._value):
            return set(_parameter_names(self._value))
        return set()

    def eval(self, config: _HasEntries | None = None) -> object:
        """The value, formatted with or called with the loaded entries of ``config``.

        Args:
            config: The configuration set whose loaded entries the value reads.

        Returns:
            The formatted str, the callable's result, or None for any other value.
        """
        return self.compute({k: v.value for k, v in config.entries.items()} if config else {})

    def compute(self, values: Mapping[str, object]) -> object:
        """The value, formatted with or called with ``values``.

        Args:
            values: The values of the entries the value reads, by name.

        Returns:
            As ``eval`` does.
        """
        if isinstance(self._value, str):
            return self._value.format(**values)
        if callable(self._value):
            args = {k: values.get(k, undefined) for k in _parameter_names(self._value)}
            return self._value(**args)
        return None

    @override
    def __repr__(self) -> str:
        try:
            return f"<Delayed {self.eval()}>"
        except BaseException:  # noqa: BLE001  # a repr shows the raw value when eval fails
            return f"<Delayed {self._value}>"


class DelayedEntryOption(click.ParamType[object]):
    """The command-line option of an entry made from the values of others.

    It reads its value as the entry those values make on this command line
    does: a key in the format that the format's option gives. Click has the
    others' values by then, in any order of the options: theirs are eager
    (see ``create_click_cli``).
    """

    def __init__(self, delay: ConfiDelay, name: str) -> None:
        self._delay = delay
        self.name = name

    @override
    def convert(
        self, value: object, param: click.Parameter | None, ctx: click.Context | None
    ) -> object:
        """Read the option's value, or fail the option.

        Raises:
            click.BadParameter: The entry cannot read the value.
        """
        entry = self._delay.compute({} if ctx is None else ctx.params)
        # Only a delay that gives an entry makes an option.
        option_type = click.types.convert_type(cast("ConfiEntry", entry).get_cli_type())
        return option_type.convert(value, param, ctx)
