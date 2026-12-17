"""Every value the public configuration reference gives for a setting loads.

And every setting it documents is one the code reads.

The reference gave values that stopped a server or a client at startup when
copied into the environment: `opa` for OPAL_POLICY_STORE_TYPE (whose values
are `OPA` and `CEDAR`), `SSH` and `PEM` for the key formats (`ssh`, `pem`),
`"POST"` in OPAL_DEFAULT_UPDATE_CALLBACK_CONFIG (`post`). It also documented
OPAL_DATA_UPDATE_TRIGGER_ROUTE, which was declared under another setting's
environment name and read by no code, so setting it did nothing.

config_docs_drift_test.py checks the text of the SCOPES_* settings. This
checks the values and the names of every setting in the reference, from the
server, client and common configs: each default, each option, and each
example (an ``export OPAL_...=`` line or an inline ``OPAL_...=`` code span)
loads; each default is the value the code gives the setting when it is unset;
each section names a setting the code reads; each setting a config declares
has one section; and each example names a setting some config declares.
"""

import ast
import collections
import io
import os
import re
import shlex
import tokenize
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
from opal_client.config import OpalClientConfig, opal_client_config
from opal_common.config import OpalCommonConfig, opal_common_config
from opal_server import config as server_config_module
from opal_server.config import OpalServerConfig, opal_server_config
from opal_server.tests.conftest import CONFIGURATION_MDX, require_in_checkout

if TYPE_CHECKING:
    from opal_common.confi import Confi

_PACKAGES = Path(server_config_module.__file__).parents[2]
_CONFIGS = (
    (OpalCommonConfig, opal_common_config),
    (OpalServerConfig, opal_server_config),
    (OpalClientConfig, opal_client_config),
)

# Example values a reader replaces with a key of their own: no placeholder
# text loads as a key.
_PLACEHOLDERS = {
    ("AUTH_PRIVATE_KEY", "your-rsa-private-key"),
    ("AUTH_PUBLIC_KEY", "your-rsa-public-key"),
}


def _sections(mdx: str) -> list[tuple[str, str]]:
    """(key, body) of each `#### OPAL_<key>` section."""
    sections = re.findall(r"^#### OPAL_(\w+)\n(.*?)(?=^#{2,4} |\Z)", mdx, re.MULTILINE | re.DOTALL)
    return cast("list[tuple[str, str]]", sections)


def _default(body: str) -> str | None:
    inline = re.search(r"^Default: `([^`]*)`", body, re.MULTILINE)
    if inline:
        return cast("str", inline.group(1))
    block = re.search(r"^Default:\s*\n```\w*\n(.*?)\n```", body, re.MULTILINE | re.DOTALL)
    return cast("str", block.group(1)) if block else None


def _documented_values(mdx: str) -> list[tuple[str, str | None, str]]:
    """(key, value, where) for each value the reference gives a setting."""
    values: list[tuple[str, str | None, str]] = []
    for key, body in _sections(mdx):
        values.append((key, _default(body), "default"))
        options = re.search(r"Options: (.*)$", body, re.MULTILINE)
        if options:
            values.extend(
                (key, option, "option") for option in re.findall(r"`([^`]*)`", options.group(1))
            )
    for block in re.findall(r"^```(?:bash|sh|shell)\n(.*?)^```", mdx, re.MULTILINE | re.DOTALL):
        for token in shlex.split(block, comments=True):
            assignment = re.fullmatch(r"OPAL_(\w+)=(.*)", token, re.DOTALL)
            if assignment:
                key, value = cast("tuple[str, str]", assignment.groups())
                values.append((key, value, "export example"))
    for key, value in re.findall(r"`OPAL_(\w+)=([^`]*)`", mdx):
        values.append((key, value, "inline example"))
    return values


def _readers() -> collections.defaultdict[str, list[tuple[type[Confi], str]]]:
    """Env key (without the prefix) -> the config classes that read it, with their attributes.

    The attributes are the ones they read it into.
    """
    readers: collections.defaultdict[str, list[tuple[type[Confi], str]]] = collections.defaultdict(
        list
    )
    for config_class, config in _CONFIGS:
        for attribute, entry in config.entries.items():
            readers[entry.key].append((config_class, attribute))
    return readers


_READERS = _readers()
# Read at import for the parametrization below. A tree without the reference
# (the server image holds packages/ only) gets no values from it, and the mdx
# fixture fails or skips each test that reads it: an error at import would
# abort the whole pytest run.
_MDX_TEXT = CONFIGURATION_MDX.read_text() if CONFIGURATION_MDX.exists() else None
_VALUES = [
    (key, value, where)
    for key, value, where in _documented_values(_MDX_TEXT or "")
    # `None` is the reference's word for unset.
    if key in _READERS and value != "None" and (key, value) not in _PLACEHOLDERS
]


@pytest.fixture
def mdx() -> str:
    """The reference's text."""
    require_in_checkout(CONFIGURATION_MDX)
    return CONFIGURATION_MDX.read_text()


def test_every_section_has_a_default_this_test_reads(mdx: str) -> None:
    """Every section has a default this module reads, and the values are many.

    A guard that finds no values guards nothing: a reformatted `Default:`
    line would empty the list below without failing anything.
    """
    sections = _sections(mdx)
    assert len(sections) == mdx.count("\n#### OPAL_")
    assert [key for key, body in sections if _default(body) is None] == []
    assert len(_VALUES) > 100


def test_no_default_line_dates_the_default(mdx: str) -> None:
    """No `Default:` line carries a note that names a release.

    A note after the default that names a release (the one that will change
    it, the one that changed it) stays when the plan changes and then
    contradicts the code; what changes belongs in the section's text or in the
    release notes.

    Notes that spell out the value (1 GiB) are fine.
    """
    dated = [
        f"OPAL_{key}: {line.strip()}"
        for key, body in _sections(mdx)
        for line in re.findall(r"^Default: `[^`]*`(.+)$", body, re.MULTILINE)
        if re.search(r"\bv?\d+\.\d+|\b(?:will|was|before)\b", line)
    ]

    assert dated == []


@pytest.mark.parametrize(
    ("key", "value", "where"),
    _VALUES,
    ids=[f"OPAL_{key}-{where}-{i}" for i, (key, _, where) in enumerate(_VALUES)],
)
def test_a_documented_value_loads(
    key: str, value: str, where: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in [name for name in os.environ if name.startswith("OPAL_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv(f"OPAL_{key}", value)
    for config_class, _ in _READERS[key]:
        try:
            config_class(prefix="OPAL_")
        except Exception as e:
            msg = (
                f"OPAL_{key}={value!r}, {CONFIGURATION_MDX.name}'s {where}, fails "
                f"to load in {config_class.__name__}: {type(e).__name__}: {e}"
            )
            raise pytest.fail.Exception(msg) from e


_DEFAULTS = [
    (key, value)
    for key, value, where in _documented_values(_MDX_TEXT or "")
    if where == "default" and value is not None and key in _READERS
]


def _literal(value: str) -> object:
    try:
        return ast.literal_eval(value)
    except SyntaxError, ValueError:
        return value


@pytest.mark.parametrize(("key", "value"), _DEFAULTS, ids=[f"OPAL_{key}" for key, _ in _DEFAULTS])
def test_a_documented_default_is_the_value_of_the_unset_setting(
    key: str, value: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A documented default is the value the code gives the setting when it is unset.

    The test above checks that a default loads, not that it is the default:
    a default written as another value, or one the code has since changed,
    passes it.

    The reference writes `None` for unset, a list or the empty string as a
    literal (`["uvicorn"]`, `""`), and a path in the home or the working
    folder as `~/...` or `./...`.
    """
    for name in [name for name in os.environ if name.startswith("OPAL_")]:
        monkeypatch.delenv(name)
    for config_class, attribute in _READERS[key]:
        unset = getattr(config_class(prefix="OPAL_"), attribute)
        if value in ("None", '""') or isinstance(unset, list):
            documented = _literal(value)
        elif value.startswith(("~/", "./")):
            documented = str(Path(value).expanduser().absolute())
        else:
            monkeypatch.setenv(f"OPAL_{key}", value)
            documented = getattr(config_class(prefix="OPAL_"), attribute)
            monkeypatch.delenv(f"OPAL_{key}")
        # str(): a setting may hold a Path, as BASE_DIR does, where the
        # reference's path reads as a str.
        assert documented == unset or str(documented) == str(unset), (
            f"{CONFIGURATION_MDX.name} gives OPAL_{key} the default {value!r}, but "
            f"unset, {config_class.__name__}.{attribute} is {unset!r}"
        )


def _identifier_uses() -> collections.Counter[str]:
    """How often each name is used in the packages' code, tests left out.

    Used as an identifier (``config.NAME``, a delayed default's
    ``lambda NAME=...``), or as ``{NAME}`` in a string (a delayed default's
    template).

    Comments and the rest of a string's text do not count.
    """
    uses: collections.Counter[str] = collections.Counter()
    for path in _PACKAGES.rglob("*.py"):
        parts = path.relative_to(_PACKAGES).parts
        if "tests" in parts or path.name.endswith("_test.py"):
            continue
        source = io.StringIO(path.read_text(encoding="utf-8"))
        for token in tokenize.generate_tokens(source.readline):
            if token.type == tokenize.NAME:
                uses[token.string] += 1
            elif token.type == tokenize.STRING:
                uses.update(re.findall(r"\{(\w+)\}", token.string))
    return uses


def test_every_declared_setting_has_one_section(mdx: str) -> None:
    """Every setting a config declares has one `#### OPAL_<key>` section.

    The other tests walk the reference's sections, so a setting with no
    `#### OPAL_<key>` section passes them all, and only the first of two
    sections for one setting is read, while both render.
    """
    documented = collections.Counter(key for key, _ in _sections(mdx))
    missing = sorted(f"OPAL_{key}" for key in _READERS if documented[key] == 0)
    doubled = sorted(f"OPAL_{key}" for key, count in documented.items() if count > 1)

    assert not missing, (
        f"{CONFIGURATION_MDX.name} has no `#### ` section for {missing}, which a "
        "config declares. Add one: its default and what it does."
    )
    assert not doubled, (
        f"{CONFIGURATION_MDX.name} has more than one `#### ` section for {doubled}. Keep one."
    )


def test_every_example_names_a_setting_some_config_declares(mdx: str) -> None:
    """Every example in the reference names a setting some config declares.

    An example that names no declared setting does nothing when copied, as a
    removed setting's name left in an ``export`` line would; the values test
    above leaves such names out, since no config can load them.
    """
    examples = [key for key, _, where in _documented_values(mdx) if where.endswith("example")]
    undeclared = sorted({key for key in examples if key not in _READERS})

    assert examples, f"found no examples in {CONFIGURATION_MDX.name}: the parser no longer matches"
    assert not undeclared, (
        f"{CONFIGURATION_MDX.name} has examples for "
        f"{[f'OPAL_{key}' for key in undeclared]}, which no config declares, so "
        "setting them does nothing. Declare the setting, or fix the example."
    )


def test_every_documented_setting_is_read_by_the_code(mdx: str) -> None:
    """Every setting the reference documents is read by the code.

    Read means that a config reads the documented name from the environment,
    and that the attribute it reads it into is used beyond its declaration.
    """
    uses = _identifier_uses()
    declarations = collections.Counter(
        attribute for readers in _READERS.values() for _, attribute in readers
    )
    unread = {
        key
        for key, _ in _sections(mdx)
        if not any(
            uses[attribute] > declarations[attribute] for _, attribute in _READERS.get(key, [])
        )
    }

    assert not unread, (
        f"{CONFIGURATION_MDX.name} documents {sorted(unread)}, and setting them "
        "does nothing: no config reads the name, or no code uses what it read. "
        "Declare and use the setting, or take it out of the reference."
    )
