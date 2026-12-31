"""Easy Python configuration interface built on top of python-decouple and click / typer.

Adding typing support and parsing with Pydantic and Enum.
"""

# module_annotations_test evaluates the annotations of every function defined at module level,
# and of every method of Confi.
import builtins  # noqa: TC003  # see above
import inspect
import ipaddress
import json
import math
import os
import re
import string
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence  # noqa: TC003  # see above
from copy import copy
from enum import Enum
from functools import cache, partial, wraps
from pathlib import Path
from typing import Any, ClassVar, Literal, TypeVar, cast, overload, override

import click
from cryptography.exceptions import UnsupportedAlgorithm
from decouple import AutoConfig, Csv, UndefinedValueError, text_type, undefined
from opal_common.authentication.casting import cast_private_key, cast_public_key
from opal_common.authentication.types import EncryptionKeyFormat, PrivateKey, PublicKey
from opal_common.confi.cli import get_cli_object_for_config_objects
from opal_common.confi.types import (
    REDACTED,
    ConfiDelay,
    ConfiEntry,
    holds_no_credential,
    is_sensitive,
    no_cast,
)
from opal_common.http_utils import redact_sensitive_text
from opal_common.logging_utils.decorators import log_exception
from opal_common.logging_utils.errors import describe_validation_error
from pydantic import BaseModel, ValidationError
from typer import Typer  # noqa: TC002  # see above


def _absolute(path: str) -> str:
    """``path`` made absolute and normalized as ``os.path.abspath`` does, following no symlink."""
    return os.path.normpath(Path(path).absolute())


# Read from the environment only: it says which file the other settings come from.
CONFIG_FILE_DIR_VARIABLE = "OPAL_CONFIG_FILE_DIR"
# Where the earlier lookup started: this package's folder, searched upward.
PACKAGE_FOLDER = str(Path(_absolute(__file__)).parent)


def _settings_file_in(folder: str) -> str:
    """The settings.ini or .env file in folder (settings.ini first), or ""."""
    for name in AutoConfig.SUPPORTED:
        candidate = str(Path(folder) / name)
        if Path(candidate).is_file():
            return candidate
    return ""


def _settings_file_at_or_above(folder: str) -> str:
    """The lookup of earlier releases (decouple's own).

    The settings file in folder or in the nearest folder above it, short of
    the root, or "".
    """
    while True:
        found = _settings_file_in(folder)
        if found:
            return found
        parent = str(Path(folder).parent)
        if not parent or os.path.normcase(parent) == os.path.normcase(_absolute(os.sep)):
            return ""
        folder = parent


class _OneFolderConfig(AutoConfig):
    """Decouple's AutoConfig, reading a settings file from its folder only.

    AutoConfig also searches every folder above it, which would read a
    stray .env from above the folder. With ``earlier_lookup``, a folder
    that holds no settings file falls back to the lookup of earlier
    releases (PACKAGE_FOLDER and every folder above it), for this release
    only.
    """

    def __init__(
        self, search_path: str, *, earlier_lookup: bool = False, unread_file: str = ""
    ) -> None:
        super().__init__(search_path)
        self.earlier_lookup = earlier_lookup
        # A settings file in the working directory, which a named folder
        # leaves unread; "" when there is none.
        self.unread_file = unread_file
        # The file the last load read, "" when there is none.
        self.settings_file = ""
        # Whether that file came from the earlier lookup.
        self.from_earlier_lookup = False

    @override
    def _find_file(self, path: str) -> str:
        self.settings_file = _settings_file_in(path)
        self.from_earlier_lookup = False
        if not self.settings_file and self.earlier_lookup:
            self.settings_file = _settings_file_at_or_above(PACKAGE_FOLDER)
            self.from_earlier_lookup = bool(self.settings_file)
        return self.settings_file

    def describe(self) -> tuple[str, str]:
        """The level and text of a startup log line saying where the settings come from."""
        if self.config is None:
            self._load(self.search_path)
        if self.from_earlier_lookup:
            return (
                "WARNING",
                (
                    f"Read settings from {self.settings_file}, found by searching the "
                    "installed opal_common package's folder and the folders above it; "
                    "a later release stops reading it there. Move it to the working "
                    f"directory ({self.search_path}), or set "
                    f"{CONFIG_FILE_DIR_VARIABLE}={Path(self.settings_file).parent}"
                ),
            )
        if self.settings_file and self.unread_file:
            return (
                "WARNING",
                (
                    f"Read settings from {self.settings_file}; the environment overrides "
                    f"it. {self.unread_file} is not read: settings come from "
                    f"{CONFIG_FILE_DIR_VARIABLE} ({self.search_path}); put the file there"
                ),
            )
        if self.settings_file:
            return (
                "INFO",
                f"Read settings from {self.settings_file}; the environment overrides it",
            )
        return (
            "INFO",
            (
                f"No .env or settings.ini in {self.search_path}: settings come from the "
                "environment and the defaults"
            ),
        )


def build_config() -> _OneFolderConfig:
    """The decouple config every Confi entry is read through.

    It reads the environment, then a settings.ini or .env file (settings.ini
    if both are there) in the folder OPAL_CONFIG_FILE_DIR names, or else in
    the working directory. When OPAL_CONFIG_FILE_DIR is unset and the
    working directory holds neither file, it reads the file the lookup of
    earlier releases finds, if any (see ``_OneFolderConfig``). A settings
    file in the working directory that a named folder leaves unread makes
    the startup line a WARNING.

    Raises:
        UnreadableSettingError: OPAL_CONFIG_FILE_DIR names no folder, or a
            folder with neither file in it.
    """
    folder = os.environ.get(CONFIG_FILE_DIR_VARIABLE, "")
    if not folder:
        return _OneFolderConfig(str(Path.cwd()), earlier_lookup=True)
    folder = _absolute(folder)
    if not Path(folder).is_dir():
        raise _unreadable_config_file_dir(
            folder,
            "is not a folder",
            "Set it to the folder that holds the .env or settings.ini file, or unset it "
            "to read the file from the working directory.",
        )
    if not _settings_file_in(folder):
        raise _unreadable_config_file_dir(
            folder,
            "is a folder with no .env or settings.ini in it",
            "Put the file there, or unset the setting to read the file from the working directory.",
        )
    working_directory = str(Path.cwd())
    unread_file = ""
    if os.path.normcase(working_directory) != os.path.normcase(folder):
        unread_file = _settings_file_in(working_directory)
    return _OneFolderConfig(folder, unread_file=unread_file)


def _unreadable_config_file_dir(folder: str, problem: str, remedy: str) -> UnreadableSettingError:
    error = UnreadableValueError(folder, problem, remedy)
    return UnreadableSettingError(CONFIG_FILE_DIR_VARIABLE, error, sensitive=False)


@cache
def settings_reader() -> _OneFolderConfig:
    """The decouple config of this process, built when the first setting is read.

    It is not built when this module is imported: ``opal_server.main`` and
    ``opal_client.main`` import the module first, to end the process with the
    exit code that stops uvicorn and gunicorn on a setting OPAL cannot read,
    and a wrong OPAL_CONFIG_FILE_DIR is one.

    Raises:
        UnreadableSettingError: see ``build_config``.
    """
    return build_config()


def describe_settings_source() -> tuple[str, str]:
    """The level and text of the startup log line saying where this process's settings come from."""
    return settings_reader().describe()


TRUE_STRINGS = ("true", "1", "yes", "on", "t", "y")
FALSE_STRINGS = ("false", "0", "no", "off", "f", "n")


class UnreadableValueError(ValueError):
    """An entry's value is not one its parser can read.

    ``problem`` and ``remedy`` complete the sentence "<setting> <problem>.
    <remedy>". The message leaves the value out, since the entry may be
    sensitive; it is kept in ``value``.
    """

    def __init__(self, value: object, problem: str, remedy: str) -> None:
        super().__init__(f"{problem}. {remedy}")
        self.value = value
        self.problem = problem
        self.remedy = remedy


class NotABooleanError(UnreadableValueError):
    """A boolean entry's value is none of ``TRUE_STRINGS`` or ``FALSE_STRINGS``."""

    def __init__(self, value: object) -> None:
        super().__init__(
            value,
            "is not a boolean",
            f"Set it to one of {', '.join(TRUE_STRINGS)} (on) or "
            f"{', '.join(FALSE_STRINGS)} (off), in any case, or leave it empty or "
            "unset for the setting's default.",
        )


class NotANumberError(UnreadableValueError):
    """A number entry's value is not one ``int()`` or ``float()`` reads.

    ``int()`` reads an int entry, ``float()`` a float entry.
    """

    def __init__(self, value: object, number_type: type) -> None:
        if number_type is int:
            problem = "is not a whole number"
            remedy = "Set it to a whole number, such as 6"
        else:
            problem = "is not a number"
            remedy = "Set it to a number, such as 6 or 2.5"
        super().__init__(
            value,
            problem,
            f"{remedy}, or leave it empty or unset for the setting's default.",
        )


class NotInRangeError(UnreadableValueError):
    """A float entry's value is a number outside its ``FloatRange``."""

    def __init__(self, value: object, numbers: FloatRange) -> None:
        super().__init__(
            value,
            f"is not {numbers}",
            f"Set it to {numbers}, or leave it empty or unset for the setting's default.",
        )


class NotAListError(UnreadableValueError):
    """A list entry's value starts with "[" but is not a JSON array of strings."""

    def __init__(self, value: object, delimiter: str) -> None:
        separated = "comma-separated (a,b)" if delimiter == "," else f"separated by {delimiter!r}"
        super().__init__(
            value,
            "starts with [ but is not a JSON array of strings",
            f'Write the items {separated} or as a JSON array of strings (["a", "b"]).',
        )


class UnsplittableListError(UnreadableValueError):
    """A list entry's separated items, read like shell words, do not split.

    A quote is not closed, or the value ends in a backslash.
    """

    def __init__(self, value: object) -> None:
        super().__init__(
            value,
            "has a quote that is not closed or ends in a backslash",
            "Separated items are read like shell words (quotes and backslashes are "
            "removed, and # starts a comment): write the items as a JSON array of "
            'strings (["a", "b"]), which is read as written.',
        )


class NotAChoiceError(UnreadableValueError):
    """A choice entry's value is none of its choices."""

    def __init__(self, value: object, choices: Sequence[str]) -> None:
        super().__init__(
            value,
            f"is not one of {', '.join(choices)}",
            "Set it to one of them, in any case, or leave it empty or unset for the "
            "setting's default.",
        )


class NotAMemberError(UnreadableValueError):
    """An enum entry's value is not the value of one of the enum's members."""

    def __init__(self, value: object, enum_type: type[Enum]) -> None:
        super().__init__(
            value,
            f"is not one of {', '.join(str(member.value) for member in enum_type)}",
            "Set it to one of them, written as here, or leave it unset for the setting's default.",
        )


class HiddenValueError(UnreadableValueError):
    """An entry's value can hold a credential, sensitive entry or not.

    The value is neither shown nor kept.
    """

    def __init__(self, problem: str, remedy: str) -> None:
        super().__init__(None, problem, remedy)


class NotAKeyError(HiddenValueError):
    """A key entry's value is no key its format reads, nor the path of a file that holds one.

    A public key's value is hidden too: it may be a private key, put there by mistake.
    """

    def __init__(
        self, kind: Literal["private", "public"], key_format: EncryptionKeyFormat | None
    ) -> None:
        in_format = "" if key_format is None else f" in the {key_format.value} format"
        passphrase = (
            " An encrypted key needs its passphrase; another key takes none."
            if kind == "private"
            else ""
        )
        super().__init__(
            f"is not a {kind} key{in_format}",
            "Set it to the text of such a key or to the path of its file, or set the key's "
            f"format to the one it is in.{passphrase}",
        )


class UnreadableSettingError(SystemExit):
    """A setting's value is not one its parser can read.

    It ends the process: uncaught, Python prints the message, one line, to
    stderr and exits with status 1, without a traceback. The message names
    the variable and what to write instead, and the value unless the setting
    is sensitive or ``error`` hides it.
    """

    def __init__(self, key: str, error: UnreadableValueError, *, sensitive: bool) -> None:
        setting = key
        if not sensitive and not isinstance(error, HiddenValueError):
            setting = f"{key}={redact_sensitive_text(repr(error.value))}"
        super().__init__(f"Configuration error: {setting} {error.problem}. {error.remedy}")


def cast_boolean(value: object) -> bool:
    """Parse an entry as a boolean.

    Case-insensitive, and ignoring surrounding whitespace:

    - ``TRUE_STRINGS`` (true, 1, yes, on, t, y) are treated as True
    - ``FALSE_STRINGS`` (false, 0, no, off, f, n) are treated as False
    - an empty value counts as unset: compose files and chart templates
      write one for a setting they leave out

    Raises:
        UndefinedValueError: an empty value, so the entry takes its default.
        NotABooleanError: any other value.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if not normalized:
            msg = "an empty boolean value counts as unset"
            raise UndefinedValueError(msg)
        if normalized in TRUE_STRINGS:
            return True
        if normalized in FALSE_STRINGS:
            return False
    raise NotABooleanError(value)


class FloatRange:
    """The numbers a float entry takes.

    Finite ones only, ones above a bound only, ones of a bound or more only, or several of
    these. nan is within no bound.
    """

    def __init__(self, *, finite: bool, above: float | None, at_least: float | None = None) -> None:
        self.finite = finite
        self.above = above
        self.at_least = at_least

    def __contains__(self, number: float) -> bool:
        if self.finite and not math.isfinite(number):
            return False
        if self.above is not None and not number > self.above:
            return False
        return self.at_least is None or number >= self.at_least

    @override
    def __str__(self) -> str:
        numbers = "a finite number" if self.finite else "a number"
        if self.above is not None:
            numbers += f" above {self.above:g}"
        if self.at_least is not None:
            numbers += f" of {self.at_least:g} or more"
        return numbers


class FloatOption(click.ParamType[float]):
    """The command-line option of a float entry with a ``FloatRange``.

    The options apply after the settings load, so the option is checked as
    the environment's value is.
    """

    name = "float"

    def __init__(self, numbers: FloatRange) -> None:
        self.numbers = numbers

    @override
    def convert(
        self, value: str | float, param: click.Parameter | None, ctx: click.Context | None
    ) -> float:
        """Read the option's value as a float in ``numbers``, or fail the option."""
        # click.FLOAT reads the command line's str too; its annotation leaves str out.
        number = click.FLOAT.convert(value, param, ctx)  # ty: ignore[invalid-argument-type]  # see above
        if number not in self.numbers:
            self.fail(f"{value!r} is not {self.numbers}.", param, ctx)
        return number


def cast_number(
    number_type: type[int | float], numbers: FloatRange | None = None
) -> Callable[[str | float], float]:
    """A parser of entries read with ``number_type`` (``int`` or ``float``).

    Surrounding whitespace is ignored. An empty value counts as unset, as
    for a boolean.

    Raises:
        UndefinedValueError: an empty value, so the entry takes its default.
        NotANumberError: any value ``number_type`` does not read.
        NotInRangeError: a number outside ``numbers``, when given.
    """

    def cast_number_value(value: str | float) -> float:
        if isinstance(value, str) and not value.strip():
            msg = "an empty value counts as unset"
            raise UndefinedValueError(msg)
        try:
            number = number_type(value)
        except ValueError:
            raise NotANumberError(value, number_type) from None
        if numbers is not None and number not in numbers:
            raise NotInRangeError(value, numbers)
        return number

    return cast_number_value


def cast_choice(choices: Sequence[str]) -> Callable[[object], str]:
    """A parser of entries that take one of ``choices``.

    Case-insensitive, and ignoring surrounding whitespace, a value reads as
    the choice's own spelling. An empty value counts as unset, as for a
    boolean.

    Raises:
        UndefinedValueError: an empty value, so the entry takes its default.
        NotAChoiceError: any other value.
    """
    by_folded_case = {choice.casefold(): choice for choice in choices}

    def cast_choice_value(value: object) -> str:
        normalized = str(value).strip()
        if not normalized:
            msg = "an empty value counts as unset"
            raise UndefinedValueError(msg)
        try:
            return by_folded_case[normalized.casefold()]
        except KeyError:
            raise NotAChoiceError(value, choices) from None

    return cast_choice_value


def cast_enum[E: Enum](enum_type: type[E]) -> Callable[[object], E]:
    """A parser of entries that hold a member of ``enum_type``: the member's value, as written.

    Raises:
        NotAMemberError: any other value.
    """

    def cast_enum_value(value: object) -> E:
        try:
            return enum_type(value)
        except ValueError:
            raise NotAMemberError(value, enum_type) from None

    return cast_enum_value


def _cast_key[K](
    cast_value: Callable[..., K],
    kind: Literal["private", "public"],
    key_format: EncryptionKeyFormat | None,
) -> Callable[[object], K]:
    """``cast_value`` for ``key_format``, with errors that quote neither the key nor its path.

    Raises:
        HiddenValueError: the value names a file that cannot be read.
        NotAKeyError: the value, or the file it names, is no such key.
    """

    def cast_key_value(value: object) -> K:
        try:
            return cast_value(value, key_format=key_format)
        except OSError as error:
            problem = f"names a file that cannot be read ({error.strerror})"
            remedy = "Let the user OPAL runs as read the file, or set it to the key's text."
            raise HiddenValueError(problem, remedy) from None
        # cryptography raises TypeError for a passphrase that is missing or not needed.
        except ValueError, TypeError, UnsupportedAlgorithm:
            raise NotAKeyError(kind, key_format) from None

    return cast_key_value


# An IPv6 address in brackets, with a zone and a port or not: [fe80::1%eth0]:8080
_BRACKETED_HOST = re.compile(r"\[([^\[\]]+)\](?::\d+)?")


def _is_bracketed_ipv6_address(item: str) -> bool:
    match = _BRACKETED_HOST.fullmatch(item)
    if match is None:
        return False
    try:
        ipaddress.IPv6Address(match.group(1))
    except ValueError:
        return False
    return True


def _brackets_only_around_ipv6_addresses(value: str, delimiter: str) -> bool:
    """Whether each item of value, split on delimiter, that holds a bracket is a bracketed IPv6.

    That is, an IPv6 address in brackets, as a list of hosts may start with one.
    """
    items = re.split(f"[{re.escape(delimiter)}]", value)
    return all(
        _is_bracketed_ipv6_address(item.strip()) for item in items if "[" in item or "]" in item
    )


def cast_list(
    sub_cast: Callable[[str], object] = text_type,
    delimiter: str = ",",
    strip: str = string.whitespace,
) -> Callable[[object], list[object]]:
    """A parser of list entries: comma-separated items, or a JSON array of strings.

    The items are split on delimiter and read like shell words: quotes and
    backslashes are removed, and # starts a comment.

    A value that starts with "[" is read as JSON. A value that is not JSON
    but starts with an IPv6 address in brackets (``[::1],example.com``) is
    read as separated items, when each item that holds a bracket is such an
    address. Each item is stripped of ``strip`` and cast with ``sub_cast``,
    in either form.

    Raises:
        NotAListError: a value that starts with "[" is neither a JSON array
            of strings nor such a list of hosts.
        UnsplittableListError: separated items with a quote that is not
            closed, or that end in a backslash.
    """
    csv = Csv(cast=sub_cast, delimiter=delimiter, strip=strip)

    def split(value: object) -> list[object]:
        try:
            # decouple's Csv returns a list (its default post_process).
            return cast("list[object]", csv(value))
        except ValueError:
            raise UnsplittableListError(value) from None

    def cast_list_value(value: object) -> list[object]:
        if not isinstance(value, str) or not value.strip().startswith("["):
            return split(value)
        try:
            items = json.loads(value)
        except ValueError, RecursionError:
            if _brackets_only_around_ipv6_addresses(value, delimiter):
                return split(value)
            raise NotAListError(value, delimiter) from None
        if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
            raise NotAListError(value, delimiter)
        return [sub_cast(item.strip(strip)) for item in items]

    return cast_list_value


def _printable_value(entry: ConfiEntry, rendered: str) -> str:
    """Returns ``rendered`` (the printed form of ``entry.value``), safe to print.

    A sensitive entry's value is replaced with ``<redacted>`` unless it holds
    no credential (see ``holds_no_credential``). Credentials embedded in any
    other value - URL userinfo, ``?token=`` params, auth headers - are masked.
    The rendered text is scrubbed rather than the value parsed as a URL, since
    ``debug_repr`` renders values with ``repr()`` (quoted).
    """
    if entry.sensitive and not holds_no_credential(entry.value):
        return REDACTED
    return redact_sensitive_text(rendered)


def cast_pydantic[M: BaseModel](model: type[M]) -> Callable[[object], M]:
    """A parser of entries that hold ``model``: its JSON text, or its fields as a dict.

    Args:
        model: The pydantic model the entry holds.

    Returns:
        The parser.
    """

    def cast_pydantic_by_model(value: object) -> M:
        if isinstance(value, str):
            return model.model_validate_json(value)
        return model.model_validate(value)

    return cast_pydantic_by_model


def ignore_confi_delay_cast[R](cast_func: Callable[..., R]) -> Callable[..., R | ConfiDelay]:
    """A cast that passes a ConfiDelay through: there is no point in casting it yet.

    When we pass a ConfiDelay as the default to decouple, until this delayed
    default is evaluated by confi, there is no point in casting it.

    After a ConfiDelay is evaluated, the resulted value should be passed
    again to the cast method, and this time it will indeed be cast.
    """

    @wraps(cast_func)
    def wrapped_cast(value: object, *args: Any, **kwargs: Any) -> R | ConfiDelay:
        if isinstance(value, ConfiDelay):
            return value
        return cast_func(value, *args, **kwargs)

    return wrapped_cast


def load_conf_if_none[V](variable: V | None, conf: V) -> V:
    """``variable``, or ``conf`` when ``variable`` is None.

    Args:
        variable: A value given explicitly, or None.
        conf: The configured value, used when none is given.

    Returns:
        ``variable`` unless it is None, else ``conf``.
    """
    if variable is None:
        return conf
    return variable


EnumT = TypeVar("EnumT", bound=Enum)
T = TypeVar("T", bound=BaseModel)
ValueT = TypeVar("ValueT")


class Confi:
    """Interface to create typed configuration entries.

    Every entry builder (``str``, ``int``, ``bool``, ``float``, ``list``,
    ``model``, ``enum``, ``private_key``, ``public_key``) accepts
    ``sensitive=True``: the entry's value is then shown as ``<redacted>`` by
    ``repr()`` / ``debug_repr()`` (``print-config``) and in ``--help``. An
    entry whose key looks like a credential (``SENSITIVE_KEY_PATTERN``) is
    treated as sensitive without the flag.
    """

    # Each setting that has a deprecated one, which on_load uses in its place, and that one.
    _deprecated_names: ClassVar[tuple[tuple[builtins.str, builtins.str], ...]] = ()

    def __init__(
        self, prefix: builtins.str | None = None, *, is_model: builtins.bool = True
    ) -> None:
        """Load every entry declared on the class.

        Args:
            prefix (str, optional): Prefix to add to all env-var keys. Defaults to
                self.ENV_PREFIX (which defaults to "").
            is_model (bool, optional): Should Confi.<type> return a ConfiEntry (the
                default, True) or should it evaluate env settings immediately and
                return a value (False).
        """
        self._is_model = is_model
        self._prefix = prefix
        # counter of created entries (to track order)
        self._counter = 0
        # entries to be evaluated
        self._entries: dict[str, ConfiEntry] = OrderedDict()
        # entries with delayed defaults (in addition to being referenced by self._entries)
        self._delayed_defaults: dict[str, ConfiEntry] = OrderedDict()
        # what each entry that depends on others was loaded as: a delayed default, or the value
        # of an entry a delay made. An entry that holds another value by now was set since.
        self._loaded_from_others: dict[str, object] = {}
        # the text of each option that the command line gave
        self._option_texts: dict[str, str] = {}

        # get members by creation order
        members = sorted(inspect.getmembers(self, self._is_entry), key=self._get_entry_index)
        # eval class entries into values (by order of definition - same order as in the config
        # class lines)
        for name, member in members:
            self._load_entry(name, member)
        self._load_delayed_defaults(set())

    def _load_entry(self, name: builtins.str, member: ConfiEntry | ConfiDelay) -> None:
        """Read the entry's setting; one whose default is delayed gets it later."""
        if isinstance(member, ConfiDelay):
            entry = member.eval(self)
            if not isinstance(entry, ConfiEntry):
                return
            entry.delay = member
        else:
            # The class's other instances have values of their own.
            entry = copy(member)
        self._entries[name] = entry
        if isinstance(entry.default, ConfiDelay):
            self._delayed_defaults[name] = entry
        # eval, and save the value into the class instance
        value = self._eval_and_save_entry(name, entry)
        # save the value into the entry to be used as default for CLI
        entry.value = value
        if entry.delay is not None:
            self._loaded_from_others[name] = value

    def _load_delayed_defaults(self, changed: set[builtins.str]) -> None:
        """Give each entry that nobody set its delayed default, then call ``on_load``.

        An entry that has its default keeps it, unless it is computed from an
        entry in ``changed``, or from one that this gives another default.
        """
        changed = set(changed)
        is_model = self._is_model
        # all calls inside should produce a real value
        self._is_model = False
        for name, entry in self._delayed_defaults.items():
            # Only entries whose default is a ConfiDelay are kept here.
            default = cast("ConfiDelay", entry.default)
            if entry.value in (default, undefined) or self._is_outdated(name, default, changed):
                setattr(self, name, entry.cast(default.eval(self)))
                self._loaded_from_others[name] = entry.value
                changed.add(name)
        self.on_load()
        self._is_model = is_model

    def _is_outdated(
        self, name: builtins.str, delay: ConfiDelay, changed: set[builtins.str]
    ) -> builtins.bool:
        """Whether the entry still holds what ``delay`` gave before ``changed`` got new values."""
        return (
            name in self._loaded_from_others
            and self._entries[name].value is self._loaded_from_others[name]
            and not delay.reads.isdisjoint(changed)
        )

    def apply_options(
        self,
        options: Mapping[builtins.str, object],
        texts: Mapping[builtins.str, builtins.str],
    ) -> None:
        """Set the entries that the command line gives, as their environment variables would.

        What depends on them is loaded again: the delayed defaults, the
        entries a delay makes (a key, read in its format) and ``on_load``. An
        entry that an option, the environment or code set itself keeps its
        value.

        Args:
            options: The value of each option given, by entry name; the
                names of other config sets' entries are left out.
            texts: The text each of them was given as, for ``export_options``.

        Raises:
            UnreadableSettingError: the environment's value of an entry is not one it can
                read with these options, such as a key in another format.
        """
        given = {name: value for name, value in options.items() if name in self._entries}
        if not given:
            return
        self._set_given(given)
        changed = set(given)
        for name, entry in list(self._entries.items()):
            if entry.delay is not None and self._is_outdated(name, entry.delay, changed):
                self._load_entry(name, entry.delay)
                changed.add(name)
        self._load_delayed_defaults(changed)
        # on_load may set an entry from a deprecated one; the entry's own option wins.
        self._set_given(given)
        self._option_texts.update({name: texts[name] for name in given})

    def export_options(self) -> None:
        """Put the command line's options in this process's environment.

        Each goes under the name of its variable, in place of the variable's
        value. A process that this one starts afresh, as uvicorn starts each of
        several workers, then reads them as it reads any variable. There, a
        deprecated setting that is set wins over the one it stands for
        (``on_load``), so it gets that one's option too.
        """
        for name, text in self._option_texts.items():
            os.environ[self._prefix_key(self._entries[name].key)] = text
        for name, deprecated in self._deprecated_names:
            if name in self._option_texts and self._entries[deprecated].value is not None:
                key = self._prefix_key(self._entries[deprecated].key)
                os.environ[key] = self._option_texts[name]

    def _set_given(self, given: dict[builtins.str, object]) -> None:
        for name, value in given.items():
            setattr(self, name, value)
            self._loaded_from_others.pop(name, None)

    def _is_entry(self, entry: object) -> builtins.bool:
        return isinstance(entry, (ConfiEntry, ConfiDelay))

    def _get_entry_index(
        self, member: tuple[builtins.str, ConfiEntry | ConfiDelay]
    ) -> builtins.int:
        _name, entry = member
        return entry.index

    @property
    def entries(self) -> dict[builtins.str, ConfiEntry]:
        """The entries of this configuration set, by attribute name."""
        return self._entries

    def _prefix_key(self, key: builtins.str) -> builtins.str:
        prefix = self._prefix
        return f"{prefix}{key}" if prefix is not None else key

    def _eval_and_save_entry(self, name: builtins.str, entry: ConfiEntry) -> object:
        value = self._eval_entry(entry)
        setattr(self, name, value)
        return value

    def _eval_entry(self, entry: ConfiEntry) -> object:
        whole_key = self._prefix_key(entry.key)
        return self._evaluate(
            whole_key,
            entry.default,
            entry.cast,
            sensitive=entry.sensitive,
            **entry.kwargs,
        )

    def _process(
        self,
        key: builtins.str,
        *,
        default: object = undefined,
        description: builtins.str | None = None,
        cast: Callable[..., object] = no_cast,
        cast_from_json: Callable[..., object] = no_cast,
        value_type: object = str,
        flags: builtins.list[builtins.str] | None = None,
        sensitive: builtins.bool = False,
        **kwargs: Any,
    ) -> object:
        """An entry while the class is declared (``_is_model``), else the setting's value."""
        if self._is_model:
            # create new entry
            res = ConfiEntry(
                key,
                default=default,
                description=description,
                cast=cast,
                cast_from_json=cast_from_json,
                type=value_type,
                index=self._counter,
                flags=flags,
                sensitive=sensitive,
                **kwargs,
            )
            # track count for indexing
            self._counter += 1
            return res

        whole_key = self._prefix_key(key)
        return self._evaluate(
            whole_key,
            default,
            cast,
            sensitive=is_sensitive(key, flagged=sensitive),
            **kwargs,
        )

    def _evaluate(
        self,
        key: builtins.str,
        default: object = undefined,
        cast: Callable[..., object] = no_cast,
        *,
        sensitive: builtins.bool = False,
        **kwargs: Any,
    ) -> object:
        safe_cast_func = ignore_confi_delay_cast(cast)
        # decouple expects a string don't pass actual objects to it, as it will try and cast them -
        # instead pass undefined
        passed_default = default if isinstance(default, str) else undefined
        try:
            res = settings_reader()(key, default=passed_default, cast=safe_cast_func, **kwargs)
        except UndefinedValueError:
            # return actual default if provided, if we don't have one re-raise
            if not isinstance(default, undefined.__class__):
                # cast the default value if needed (it's a string or a dict that represents an
                # object); otherwise use as is
                if isinstance(default, str) or (
                    getattr(safe_cast_func, "__name__", None)
                    == getattr(cast_pydantic(BaseModel), "__name__", None)
                    and isinstance(default, dict)
                ):
                    res = safe_cast_func(default)
                else:
                    res = default
            else:
                raise
        except UnreadableValueError as err:
            raise UnreadableSettingError(key, err, sensitive=sensitive) from None
        except ValidationError as err:
            # pydantic's message embeds the raw value (input_value=...), and values
            # such as OPAL_DATA_CONFIG_SOURCES carry fetcher auth headers.
            unfit = HiddenValueError(
                f"does not fit its settings model: {describe_validation_error(err)}",
                "Set it to a JSON object that does, or leave it unset for the setting's default.",
            )
            raise UnreadableSettingError(key, unfit, sensitive=sensitive) from None
        return res

    @override
    def __repr__(self) -> builtins.str:
        return json.dumps(
            {k: _printable_value(entry, str(entry.value)) for k, entry in self.entries.items()},
            indent=2,
            sort_keys=True,
        )

    def debug_repr(self) -> builtins.str:
        """Repr() intended for debug purposes.

        Since it runs repr() on each entry.value, it is more accurate than
        str(entry.value).
        """
        repr_string = f"{self.__class__.__name__}(Confi):\n"
        items = list(self.entries.items())
        items.sort(key=lambda item: item[0])
        indent = " " * 4
        for key, entry in items:
            value = _printable_value(entry, repr(entry.value))
            repr_string += f"{indent}{key}: {value}\n"
        return repr_string

    def get_cli_object(
        self,
        config_objects: builtins.list[Confi] | None = None,
        typer_app: Typer | None = None,
        help: builtins.str | None = None,  # noqa: A002  # public keyword argument
        on_start: Callable[..., object] | None = None,
    ) -> click.Group:
        """A command-line interface (a click group) for this and other config sets.

        Args:
            config_objects: Additional config objects to share the CLI with this one.
            typer_app: A typer cli app with commands to expose to the CLI.
            help: The CLI's help text.
            on_start: Called with the click context and the options before the
                options are saved into the config objects.

        Returns:
            The click group.
        """
        if config_objects is None:
            config_objects = []
        config_objects.append(self)
        return get_cli_object_for_config_objects(
            config_objects, typer_app=typer_app, help=help, on_start=on_start
        )

    def cli(
        self,
        config_objects: builtins.list[Confi] | None = None,
        typer_app: Typer | None = None,
        help: builtins.str | None = None,  # noqa: A002  # public keyword argument
        on_start: Callable[..., object] | None = None,
    ) -> None:
        """Run a command-line-interface based on this configuration set.

        The CLI also covers other config sets, and s typer cli app.

        Args:
            config_objects (List[Confi, optional): additional config objects to share the CLI
                with this one. Defaults to None.
            typer_app (Typer, optional): A typer cli app with commands to expose to the CLI.
                Defaults to None.
            help: The CLI's help text.
            on_start: Called with the click context and the options before the options are
                saved into the config objects.
        """
        self.get_cli_object(config_objects, typer_app=typer_app, help=help, on_start=on_start)()

    def on_load(self) -> None:
        """Callback called upon configuration load.

        Add dynamic values you want set here (i.e. values which are based on
        other values). It is called again once command-line options are
        applied, so that the values follow them.
        """

    @override
    def __setattr__(self, name: builtins.str, value: object) -> None:
        """Make sure value updates are saved in internal entries as well."""
        super().__setattr__(name, value)
        # update entry as well (to sync with CLI, etc. )
        if not name.startswith("_") and name in self._entries:
            self._entries[name].value = value

    @overload
    def delay(self, value: builtins.str) -> builtins.str: ...
    @overload
    def delay[V](self, value: Callable[..., V]) -> V: ...
    def delay(self, value: builtins.str | Callable[..., object]) -> object:
        """A value computed from other entries once they load: a default, or an entry.

        A str is formatted with the loaded values (``"{SERVER_URL}/data"``); a
        callable is called with the loaded values its parameters name.

        Args:
            value: The str to format, or the callable to call.

        Returns:
            The delayed value (a ``ConfiDelay``), declared as the type it loads as.
        """
        delayed_entry = ConfiDelay(value, index=self._counter)
        self._counter += 1
        return delayed_entry

    # -- parser setters --
    # A builder returns a ConfiEntry while a Confi class is declared (``_is_model``), and the
    # setting's value otherwise. Confi.__init__ replaces each declared entry with its value, so
    # a builder's return type, which the casts below declare, is the loaded setting's type.

    def str(
        self,
        key: builtins.str,
        default: object = undefined,
        description: builtins.str | None = None,
        **kwargs: Any,
    ) -> builtins.str:
        """A text setting."""
        return cast(
            "builtins.str",
            self._process(key, description=description, default=default, value_type=str, **kwargs),
        )

    def choice(
        self,
        key: builtins.str,
        choices: Sequence[builtins.str],
        default: object = undefined,
        description: builtins.str | None = None,
        **kwargs: Any,
    ) -> builtins.str:
        """A setting that takes one of ``choices``.

        It reads in any case, as the choice's own spelling.
        """
        return cast(
            "builtins.str",
            self._process(
                key,
                description=description,
                default=default,
                cast=cast_choice(choices),
                value_type=click.Choice(choices, case_sensitive=False),
                **kwargs,
            ),
        )

    def int(
        self,
        key: builtins.str,
        default: object = undefined,
        description: builtins.str | None = None,
        **kwargs: Any,
    ) -> builtins.int:
        """A whole-number setting."""
        return cast(
            "builtins.int",
            self._process(
                key,
                description=description,
                default=default,
                cast=cast_number(int),
                value_type=int,
                **kwargs,
            ),
        )

    def bool(
        self,
        key: builtins.str,
        default: object = undefined,
        description: builtins.str | None = None,
        **kwargs: Any,
    ) -> builtins.bool:
        """A boolean setting (see ``cast_boolean``)."""
        return cast(
            "builtins.bool",
            self._process(
                key,
                description=description,
                default=default,
                cast=cast_boolean,
                value_type=bool,
                **kwargs,
            ),
        )

    def float(
        self,
        key: builtins.str,
        default: object = undefined,
        description: builtins.str | None = None,
        *,
        finite: builtins.bool = False,
        above: builtins.float | None = None,
        at_least: builtins.float | None = None,
        **kwargs: Any,
    ) -> builtins.float:
        """A number setting.

        With ``finite``, nan, inf and -inf are refused; with ``above``, so is a
        number not above it, nan included, and with ``at_least`` one below it.
        """
        numbers = None
        if finite or above is not None or at_least is not None:
            numbers = FloatRange(finite=finite, above=above, at_least=at_least)
        return cast(
            "builtins.float",
            self._process(
                key,
                description=description,
                default=default,
                cast=cast_number(float, numbers),
                value_type=float if numbers is None else FloatOption(numbers),
                **kwargs,
            ),
        )

    def list(
        self,
        key: builtins.str,
        default: object = undefined,
        sub_cast: Callable[[builtins.str], builtins.str] = text_type,
        delimiter: builtins.str = ",",
        strip: builtins.str = string.whitespace,
        *,
        description: builtins.str | None = None,
        **kwargs: Any,
    ) -> builtins.list[builtins.str]:
        """A list setting (see ``cast_list``), each item cast with ``sub_cast``."""
        return cast(
            "builtins.list[builtins.str]",
            self._process(
                key,
                default=default,
                description=description,
                cast=cast_list(sub_cast, delimiter, strip),
                value_type=list,
                **kwargs,
            ),
        )

    def model(
        self,
        key: builtins.str,
        model_type: type[T],
        default: object = undefined,
        description: builtins.str | None = None,
        **kwargs: Any,
    ) -> T:
        """Parse a config using a Pydantic model."""
        return cast(
            "T",
            self._process(
                key,
                description=description,
                default=default,
                cast=cast_pydantic(model_type),
                cast_from_json=cast_pydantic(model_type),
                value_type=model_type,
                **kwargs,
            ),
        )

    def enum(
        self,
        key: builtins.str,
        enum_type: type[EnumT],
        default: object = undefined,
        description: builtins.str | None = None,
        **kwargs: Any,
    ) -> EnumT:
        """A setting that takes a member of ``enum_type``, by value (see ``cast_enum``)."""
        return cast(
            "EnumT",
            self._process(
                key,
                description=description,
                default=default,
                cast=cast_enum(enum_type),
                cast_from_json=cast_enum(enum_type),
                value_type=enum_type,
                **kwargs,
            ),
        )

    @log_exception()
    def private_key(
        self,
        key: builtins.str,
        default: object = undefined,
        description: builtins.str | None = None,
        key_format: EncryptionKeyFormat | None = None,
        passphrase: builtins.str | None = None,
        **kwargs: Any,
    ) -> PrivateKey | None:
        """Parse a cryptographic private key from env vars."""
        cast_key = _cast_key(
            partial(cast_private_key, passphrase=passphrase), "private", key_format
        )
        return cast(
            "PrivateKey | None",
            self._process(
                key,
                description=description,
                default=default,
                cast=cast_key,
                cast_from_json=cast_key,
                value_type=PrivateKey,
                **kwargs,
            ),
        )

    @log_exception()
    def public_key(
        self,
        key: builtins.str,
        default: object = undefined,
        description: builtins.str | None = None,
        key_format: EncryptionKeyFormat | None = None,
        **kwargs: Any,
    ) -> PublicKey | None:
        """Parse a cryptographic public key from env vars."""
        cast_key = _cast_key(cast_public_key, "public", key_format)
        return cast(
            "PublicKey | None",
            self._process(
                key,
                description=description,
                default=default,
                cast=cast_key,
                cast_from_json=cast_key,
                value_type=PublicKey,
                **kwargs,
            ),
        )


# default parser
confi = Confi()
