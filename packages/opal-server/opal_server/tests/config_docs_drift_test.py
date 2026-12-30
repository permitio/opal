"""Public config reference must say exactly what config.py says for every SCOPES_* key.

Its section is the heading, the declared default and the
description, and nothing else.

OPAL_SCOPES_GIT_FETCH_TIMEOUT's description has now drifted twice
(commit adade574 existed solely to re-sync it, and the round-2 fix
commit re-broke it with three rewordings). Operators read the public
config reference, so a paraphrase there is a doc bug that no reviewer
should have to catch by hand a third time. Either side may be the one
edited; the other has to get the same text in the same commit.
"""

import re
from pathlib import Path

import pytest
from opal_server import config as server_config_module
from opal_server.config import opal_server_config
from opal_server.tests.conftest import CONFIGURATION_MDX, require_in_checkout

_CONFIG_PY_PATH = Path(server_config_module.__file__)


def _tracked_keys() -> tuple[str, ...]:
    r"""Every SCOPES_* key the running config actually exposes.

    Derived, not hand-listed: the version before that carried a comment stating
    the invariant ("a new key belongs in the public reference AND in this list")
    with nothing enforcing it, so a new key was unguarded by omission.

    Derived from the LIVE OBJECT, not the source text. The previous derivation
    regex-matched `\n    SCOPES_\w+ = confi\.`, which demands exactly four
    spaces of indent and exactly one space around `=`. Two ordinary declaration
    styles fell outside it —

        SCOPES_SNEAKY_KNOB: str = confi.str(...)   # type annotation
        SCOPES_SNEAKY_KNOB  = confi.str(...)       # stray second space

    — and a key written either way is fully live at runtime yet invisible to
    this guard, which never requires its section in the .mdx. That is the same
    unguarded-by-omission failure, moved from the list level to the formatting
    level. The entries cannot be fooled by formatting.

    Only its settings: a constant beside them (a topic's name) is nothing an operator sets.
    """
    return tuple(sorted(k for k in opal_server_config.entries if k.startswith("SCOPES_")))


_CONFIG_PY = _CONFIG_PY_PATH


def _normalize(text: str) -> str:
    """Collapse whitespace.

    config.py wraps its descriptions across source lines, the .mdx keeps each
    on one line.
    """
    return " ".join(text.split())


def _declared_description(source: str, key: str) -> str:
    decl = re.search(
        rf"\n    {re.escape(key)}(?:: [^=\n]+)? = confi\.\w+\(\n(.*?)\n    \)\n", source, re.DOTALL
    )
    assert decl, f"{key} is not declared in {_CONFIG_PY.name}"
    described = re.search(r"description=(.*)$", decl.group(1), re.DOTALL)
    assert described, f"{key} has no description= in {_CONFIG_PY.name}"
    # Concatenate the implicitly-joined string literals that make up the value.
    literals = re.findall(r'"((?:[^"\\]|\\.)*)"', described.group(1))
    assert literals, f"could not parse {key}'s description literals"
    return _normalize("".join(literals).replace('\\"', '"'))


def _declared_default(source: str, key: str) -> str:
    """The default literal as written in config.py, rendered the way the docs write it."""
    decl = re.search(
        rf"\n    {re.escape(key)}(?:: [^=\n]+)? = confi\.(\w+)\("
        rf"\n\s*\"{re.escape(key)}\",\n(.*?)\n    \)\n",
        source,
        re.DOTALL,
    )
    assert decl, f"{key} is not declared in {_CONFIG_PY.name}"
    method, body = decl.group(1), decl.group(2)
    # Both groups take part in every match; a str narrows the group's type.
    assert isinstance(body, str)
    # The first non-comment line after the name is the default, but for a
    # choice, whose choices come first, the second.
    choices_to_skip = 1 if method == "choice" else 0
    for body_line in body.splitlines():
        line = body_line.strip()
        if not line or line.startswith(("#", "description=")):
            continue
        if choices_to_skip:
            choices_to_skip -= 1
            continue
        literal = line.rstrip(",")
        # The docs render the VALUE, not the Python literal: a str default is
        # written `Default: \`__opal_scope_purge__\``, not with its quotes.
        if len(literal) >= 2 and literal[0] == literal[-1] and literal[0] in "\"'":
            literal = literal[1:-1]
        return literal
    msg = f"could not find {key}'s default literal"
    raise AssertionError(msg)


def _section_for(mdx: str, key: str) -> str:
    """The `#### OPAL_<key>` section only.

    So a description found under some OTHER key's heading cannot satisfy this
    key's assertion.
    """
    # Anchored with the trailing newline: `#### OPAL_FOO` is a prefix of
    # `#### OPAL_FOO_BAR`, so an unanchored find() would happily hand back a
    # DIFFERENT key's section (and a renamed heading would still "exist").
    heading = f"#### OPAL_{key}\n"
    start = mdx.find(heading)
    assert start != -1, f"OPAL_{key} has no `{heading}` section in {CONFIGURATION_MDX.name}"
    nxt = mdx.find("\n#### ", start + 1)
    return mdx[start : nxt if nxt != -1 else len(mdx)]


_TRACKED_KEYS = _tracked_keys()


def test_the_guard_derives_at_least_one_key() -> None:
    """The drift guard derives at least one key, so it never silently stops guarding.

    A guard that derives its own parameters can silently stop guarding: an
    empty list feeds @parametrize an empty set and pytest reports `1 skipped —
    got empty parameter set`, not a failure. Renaming the Confi handle inside
    the class (`confi.` -> `_confi.`) or moving the SCOPES_* keys to their own
    module both do it, and config.py still imports and every key still resolves.

    A test rather than a module-level assert: an assert at import time raises
    during COLLECTION, and pytest aborts the entire run on a collection error —
    so one drifted regex would hide every other test's result. This fails loudly
    and locally instead.
    """
    assert _TRACKED_KEYS, (
        f"no SCOPES_* keys derived from {_CONFIG_PY_PATH.name} — this drift "
        f"guard is no longer guarding anything. Did the keys move, or the Confi "
        f"handle get renamed? Update _tracked_keys()."
    )


@pytest.mark.parametrize("key", _TRACKED_KEYS)
def test_scopes_key_section_matches_config_py(key: str) -> None:
    require_in_checkout(CONFIGURATION_MDX)

    source = _CONFIG_PY.read_text()
    # Slice to this key's own section: asserting the heading and the description
    # exist independently anywhere in the file passes even when the text sits
    # under a different key's heading and this key's body is a paraphrase.
    section = _section_for(CONFIGURATION_MDX.read_text(), key)

    # A single heading per key: a SECOND `#### OPAL_<key>` section with a
    # contradicting default renders on the page, but _section_for uses find()
    # so first-match-wins hides it.
    assert CONFIGURATION_MDX.read_text().count(f"#### OPAL_{key}\n") == 1, (
        f"OPAL_{key} has more than one `#### ` section in "
        f"{CONFIGURATION_MDX.name}; the later one renders but this guard only "
        f"ever reads the first"
    )
    # The DECLARED literal, not getattr(opal_server_config, key): the latter is
    # the effective value after Confi has consulted OPAL_<KEY>, so exporting one
    # (this repo's own bed does) reddened a test about doc-vs-source drift with a
    # doc-vs-environment mismatch, pointing the reader at an .mdx that was right.
    declared = _declared_default(source, key)
    assert f"Default: `{declared}`" in section, (
        f"OPAL_{key}'s documented default does not match the literal declared in "
        f"{_CONFIG_PY.name} (expected 'Default: `{declared}`')"
    )
    # The whole section, not the description as a substring of it: a sentence
    # added on either side, before or after the shared text, is drift too.
    expected = _normalize(
        f"#### OPAL_{key} Default: `{declared}` {_declared_description(source, key)}"
    )
    assert _normalize(section) == expected, (
        f"OPAL_{key}'s section in {CONFIGURATION_MDX.name} and its description in "
        f"{_CONFIG_PY.name} say different things. Make them say the same, in "
        f"whichever file holds the right text."
    )
