"""The security page's refusals table and the 0.10.0 release notes' upgrade table match.

The security page's "What OPAL refuses by default" table has a row for each
row of the 0.10.0 release notes' "Before you upgrade" table, and no other.

Each row of "Before you upgrade" is a default that refuses what 0.9 allowed,
with what it stops on an upgrade; the security page lists the same defaults
with the setting that turns each off. A default added to one table and not
the other leaves an operator who reads the security page unaware of a
refusal, or of the setting that undoes it. Each row of both tables has the
same bold title, which is what this test compares: in the release notes'
"Default" column, and at the start of the security page's row. Either side
may be the one edited, and the other changes in the same commit.

Each section holds that one table, each title once, and the release notes'
"Setting and its new default" column gives each setting the default the code
gives it, so a default changed in code is changed in the notes too.
"""

import os
import re
from pathlib import Path

import opal_server
import pytest
from opal_client.config import OpalClientConfig
from opal_common.config import OpalCommonConfig
from opal_server.config import OpalServerConfig
from opal_server.tests.conftest import require_in_checkout

_REPO_ROOT = Path(opal_server.__file__).parents[3]
_DOCS = _REPO_ROOT / "documentation" / "docs"
_SECURITY = _DOCS / "overview" / "security.mdx"
_RELEASE_NOTES = _DOCS / "release-updates.mdx"

_RELEASE = "## OPAL - 0.10.0"
_BEFORE_YOU_UPGRADE = "#### Before you upgrade"
_REFUSED_BY_DEFAULT = "## What OPAL refuses by default"

# A bold title at the start of a cell.
_TITLE = re.compile(r"^\*\*(.+?)\*\*")
_HEADING = re.compile(r"^#{1,6} ")
_FENCE = "```"

_TITLE_COLUMN = "Default"
_SETTING_COLUMN = "Setting and its new default"
_LINK = r"\[`OPAL_\w+`\]\([^)]*\)"
# A value in code, or the word `empty` for an empty value.
_VALUE = r"`([^`]*)`|empty"
# One or more setting links, optionally after a model field (`addr` in ...),
# then a colon and one value per setting, or one value for all of them:
# [`OPAL_X`](...) (new): `false`, or `addr` in [`OPAL_A`](...) and
# [`OPAL_B`](...): `a` and `b`.
_DEFAULT_CLAIM = re.compile(
    rf"(?:`(?P<field>\w+)` in )?"
    rf"(?P<settings>{_LINK}(?:(?:, | and | or ){_LINK})*)"
    rf"(?: \(new\))?: "
    rf"(?P<values>(?:{_VALUE})(?:(?:, | and )(?:{_VALUE}))*)"
)
_CONFIG_CLASSES = (OpalCommonConfig, OpalServerConfig, OpalClientConfig)


def _line_index(lines: list[str], heading: str, start: int, page: Path) -> int:
    for index in range(start, len(lines)):
        if lines[index].strip() == heading:
            return index
    pytest.fail(
        f"{page.name} has no `{heading}` heading: was it renamed? Update the "
        f"heading this test looks for."
    )


def _section(lines: list[str], heading: int) -> list[str]:
    """The lines after the heading at line ``heading``, up to the next heading.

    The section ends at the next heading of any level outside a fenced code
    block.
    """
    section: list[str] = []
    in_fence = False
    for line in lines[heading + 1 :]:
        if line.startswith(_FENCE):
            in_fence = not in_fence
        elif not in_fence and _HEADING.match(line):
            break
        section.append(line)
    return section


def _table(lines: list[str], heading: int, page: Path) -> list[str]:
    """Every row, header and separator included, of the table under the heading at line ``heading``.

    Fails when that section holds no table, or more than one: rows in a second table would be left
    out of the comparison.
    """
    section = _section(lines, heading)
    starts = [
        index
        for index, line in enumerate(section)
        if line.startswith("|") and (index == 0 or not section[index - 1].startswith("|"))
    ]
    if len(starts) > 1:
        pytest.fail(
            f"`{lines[heading]}` in {page.name} holds {len(starts)} tables: this "
            f"test reads one. Put the rows in one table."
        )
    rows: list[str] = []
    for line in section[starts[0] :] if starts else []:
        if not line.startswith("|"):
            break
        rows.append(line)
    if len(rows) < 3:
        pytest.fail(
            f"`{lines[heading]}` in {page.name} has no table with rows: did the "
            f"table move? Update this test."
        )
    return rows


def _release_notes_table() -> list[str]:
    lines = _RELEASE_NOTES.read_text(encoding="utf-8").splitlines()
    release = _line_index(lines, _RELEASE, 0, _RELEASE_NOTES)
    section = _line_index(lines, _BEFORE_YOU_UPGRADE, release, _RELEASE_NOTES)
    return _table(lines, section, _RELEASE_NOTES)


def _column(table: list[str], name: str) -> int:
    """The index of the column whose header is ``name``."""
    headers = _cells(table[0])
    if name not in headers:
        pytest.fail(
            f"`{_BEFORE_YOU_UPGRADE}` in {_RELEASE_NOTES.name} has no `{name}` column "
            f"(its columns: {headers}): was it renamed? Update this test."
        )
    return headers.index(name)


def _release_note_rows() -> list[str]:
    """The title cell of each row of the release notes' upgrade table."""
    table = _release_notes_table()
    column = _column(table, _TITLE_COLUMN)
    return [_cells(row)[column] for row in table[2:]]


def _security_rows() -> list[str]:
    """The first cell, which opens with the title, of each row of the security page's table."""
    lines = _SECURITY.read_text(encoding="utf-8").splitlines()
    section = _line_index(lines, _REFUSED_BY_DEFAULT, 0, _SECURITY)
    return [_cells(row)[0] for row in _table(lines, section, _SECURITY)[2:]]


def _title_list(cells: list[str]) -> list[str]:
    return [match.group(1) for match in map(_TITLE.match, cells) if match]


def _titles(cells: list[str]) -> set[str]:
    return set(_title_list(cells))


def _repeated(titles: list[str]) -> list[str]:
    return sorted({title for title in titles if titles.count(title) > 1})


def _cells(row: str) -> list[str]:
    return [cell.strip() for cell in row.strip().strip("|").split(" | ")]


def _default_claims(cell: str) -> list[tuple[str, str | None, str]]:
    """The defaults the cell gives its settings.

    One (setting key without OPAL_, model field or None, value) for each
    default the cell gives a setting.
    """
    claims: list[tuple[str, str | None, str]] = []
    for match in _DEFAULT_CLAIM.finditer(cell):
        keys = re.findall(r"`OPAL_(\w+)`", match.group("settings"))
        values = [value.group(1) or "" for value in re.finditer(_VALUE, match.group("values"))]
        if len(values) == 1:
            values = values * len(keys)
        if len(values) != len(keys):
            pytest.fail(
                f"cannot pair {keys} with the values {values} in `{cell[:120]}`: "
                f"give one value for all of them, or one each."
            )
        claims.extend(
            (key, match.group("field"), value) for key, value in zip(keys, values, strict=False)
        )
    return claims


def _defaults_not_read(cell: str, claims: list[tuple[str, str | None, str]]) -> list[str]:
    """The settings with a default in the cell that ``_default_claims`` did not read.

    These are the settings that the cell marks ``(new)``, or follows with a
    colon and a value, whose default ``_default_claims`` did not read.
    """
    read = {key for key, _, _ in claims}
    marked = re.findall(r"\[`OPAL_(\w+)`\]\([^)]*\)(?= \(new\)|: `)", cell)
    return sorted(set(marked) - read)


def _readers(key: str) -> list[tuple[type, str]]:
    """The config classes that read OPAL_<key>, with the attribute each reads it into."""
    return [
        (config_class, attribute)
        for config_class in _CONFIG_CLASSES
        for attribute, entry in config_class(prefix="OPAL_").entries.items()
        if entry.key == key
    ]


def _untitled(cells: list[str]) -> list[str]:
    return [cell[:80] for cell in cells if not _TITLE.match(cell)]


def test_every_release_notes_row_has_a_bold_title() -> None:
    """A row the parse cannot title would be left out of the comparison."""
    require_in_checkout(_SECURITY, _RELEASE_NOTES)
    rows = _release_note_rows()
    assert "A public key is required" in _titles(rows), (
        f"the parse of {_RELEASE_NOTES.name} no longer finds the row "
        f"`A public key is required` under `{_BEFORE_YOU_UPGRADE}`: did the "
        f"table's shape change? Update _release_note_rows."
    )
    untitled = _untitled(rows)
    assert not untitled, (
        f"these rows of `{_BEFORE_YOU_UPGRADE}` in {_RELEASE_NOTES.name} have no "
        f"bold title in their `{_TITLE_COLUMN}` column (`**Title**`): {untitled}"
    )


def test_every_security_row_has_a_bold_title() -> None:
    require_in_checkout(_SECURITY, _RELEASE_NOTES)
    untitled = _untitled(_security_rows())
    assert not untitled, (
        f"these rows of `{_REFUSED_BY_DEFAULT}` in {_SECURITY.name} do not open "
        f"with a bold title (`| **Title**: ...`), the title of the same default's "
        f"row in `{_BEFORE_YOU_UPGRADE}` of {_RELEASE_NOTES.name}: {untitled}"
    )


def test_every_default_in_the_release_notes_has_a_row_on_the_security_page() -> None:
    require_in_checkout(_SECURITY, _RELEASE_NOTES)
    missing = sorted(_titles(_release_note_rows()) - _titles(_security_rows()))
    assert not missing, (
        f"{len(missing)} defaults in `{_BEFORE_YOU_UPGRADE}` of "
        f"{_RELEASE_NOTES.name} have no row in `{_REFUSED_BY_DEFAULT}` of "
        f"{_SECURITY.name}: {missing}. Add a row for each, under the same bold "
        f"title, with the setting that turns it off, or `None:` and what to do."
    )


def test_every_row_on_the_security_page_is_a_default_in_the_release_notes() -> None:
    require_in_checkout(_SECURITY, _RELEASE_NOTES)
    stale = sorted(_titles(_security_rows()) - _titles(_release_note_rows()))
    assert not stale, (
        f"{_SECURITY.name} has rows in `{_REFUSED_BY_DEFAULT}` whose title no row "
        f"of `{_BEFORE_YOU_UPGRADE}` in {_RELEASE_NOTES.name} has: {stale}. Give "
        f"each the title of its row there, or add that row."
    )


def test_no_title_is_given_twice() -> None:
    """No title opens more than one row of its table.

    Titles are compared as sets: a title given twice on one side would
    hide that one of its two rows has no match on the other.
    """
    require_in_checkout(_SECURITY, _RELEASE_NOTES)
    repeated = {
        _RELEASE_NOTES.name: _repeated(_title_list(_release_note_rows())),
        _SECURITY.name: _repeated(_title_list(_security_rows())),
    }
    assert repeated == {_RELEASE_NOTES.name: [], _SECURITY.name: []}, (
        f"these titles open more than one row of their table: {repeated}. Give "
        f"each default one row, under a title of its own."
    )


def test_every_default_in_the_release_notes_is_the_code_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each default the release notes give a setting is the default in the code.

    A default the code changes and the release notes do not would tell an
    operator a wrong value: each value the "Setting and its new default"
    column gives a setting is the value the setting has when it is unset.
    """
    require_in_checkout(_SECURITY, _RELEASE_NOTES)
    for name in [name for name in os.environ if name.startswith("OPAL_")]:
        monkeypatch.delenv(name)
    table = _release_notes_table()
    column = _column(table, _SETTING_COLUMN)
    width = len(_cells(table[0]))
    checked = []
    for row in table[2:]:
        cells = _cells(row)
        assert len(cells) == width, (
            f"a row of `{_BEFORE_YOU_UPGRADE}` has {len(cells)} cells, not {width}: {row[:80]}"
        )
        cell = cells[column]
        claims = _default_claims(cell)
        unread = _defaults_not_read(cell, claims)
        assert not unread, (
            f"cannot read the default of {unread} in `{cell[:120]}`: write it as "
            f"[`OPAL_X`](...) (new): `value`, or update _DEFAULT_CLAIM."
        )
        for key, field, value in claims:
            readers = _readers(key)
            assert readers, (
                f"{_RELEASE_NOTES.name} gives a default to OPAL_{key}, which no config reads"
            )
            for config_class, attribute in readers:
                unset = getattr(config_class(prefix="OPAL_"), attribute)
                if field is not None:
                    unset, documented = getattr(unset, field), value
                else:
                    monkeypatch.setenv(f"OPAL_{key}", value)
                    documented = getattr(config_class(prefix="OPAL_"), attribute)
                    monkeypatch.delenv(f"OPAL_{key}")
                field_text = "" if field is None or field == "" else f" {field}"
                assert documented == unset, (
                    f"{_RELEASE_NOTES.name} gives OPAL_{key}"
                    f"{field_text} the default {value!r}, but "
                    f"unset, {config_class.__name__}.{attribute} is {unset!r}"
                )
                checked.append(key)
    for expected in ("AUTH_DISABLED", "INLINE_CEDAR_CONFIG"):
        assert expected in checked, (
            f"the parse of `{_SETTING_COLUMN}` found only {sorted(set(checked))}: did "
            f"the column's shape change? Update _DEFAULT_CLAIM."
        )
