"""The security page's "What OPAL refuses by default" table has a row for each
row of the 0.10.0 release notes' "Before you upgrade" table, and no other.

Each row of "Before you upgrade" is a default that refuses what 0.9 allowed,
with what it stops on an upgrade; the security page lists the same defaults
with the setting that turns each off. A default added to one table and not
the other leaves an operator who reads the security page unaware of a
refusal, or of the setting that undoes it. Both tables open each row with the
same bold title, which is what this test compares; either side may be the one
edited, and the other changes in the same commit.
"""

import re
from pathlib import Path

import opal_server
import pytest

_REPO_ROOT = Path(opal_server.__file__).parents[3]
_DOCS = _REPO_ROOT / "documentation" / "docs"
_SECURITY = _DOCS / "overview" / "security.mdx"
_RELEASE_NOTES = _DOCS / "release-updates.mdx"

_RELEASE = "## OPAL - 0.10.0"
_BEFORE_YOU_UPGRADE = "#### Before you upgrade"
_REFUSED_BY_DEFAULT = "## What OPAL refuses by default"

_TITLE = re.compile(r"^\|\s*\*\*(.+?)\*\*")


def _require_checkout() -> None:
    """Fail, not skip, when a source checkout lacks either page."""
    if _SECURITY.exists() and _RELEASE_NOTES.exists():
        return
    in_checkout = (_REPO_ROOT / ".git").exists() or (
        _REPO_ROOT / "packages" / "opal-server" / "setup.py"
    ).exists()
    if in_checkout:
        pytest.fail(
            f"{_SECURITY} or {_RELEASE_NOTES} is missing from this checkout: a "
            f"page moved. Update _SECURITY or _RELEASE_NOTES to its new place."
        )
    pytest.skip("not a source checkout (installed package)")


def _line_index(lines: list[str], heading: str, start: int, page: Path) -> int:
    for index in range(start, len(lines)):
        if lines[index].strip() == heading:
            return index
    pytest.fail(
        f"{page.name} has no `{heading}` heading: was it renamed? Update the "
        f"heading this test looks for."
    )


def _table_rows(lines: list[str], start: int, page: Path) -> list[str]:
    """The body rows (header and separator left out) of the first table at or
    after line ``start``."""
    index = start
    while index < len(lines) and not lines[index].startswith("|"):
        index += 1
    rows: list[str] = []
    while index < len(lines) and lines[index].startswith("|"):
        rows.append(lines[index])
        index += 1
    if len(rows) < 3:
        pytest.fail(
            f"{page.name} has no table with rows after line {start + 1}: did the "
            f"table move? Update this test."
        )
    return rows[2:]


def _release_note_rows() -> list[str]:
    lines = _RELEASE_NOTES.read_text(encoding="utf-8").splitlines()
    release = _line_index(lines, _RELEASE, 0, _RELEASE_NOTES)
    section = _line_index(lines, _BEFORE_YOU_UPGRADE, release, _RELEASE_NOTES)
    return _table_rows(lines, section, _RELEASE_NOTES)


def _security_rows() -> list[str]:
    lines = _SECURITY.read_text(encoding="utf-8").splitlines()
    section = _line_index(lines, _REFUSED_BY_DEFAULT, 0, _SECURITY)
    return _table_rows(lines, section, _SECURITY)


def _titles(rows: list[str]) -> set[str]:
    return {match.group(1) for match in map(_TITLE.match, rows) if match}


def _untitled(rows: list[str]) -> list[str]:
    return [row[:80] for row in rows if not _TITLE.match(row)]


def test_every_release_notes_row_has_a_bold_title():
    """A row the parse cannot title would be left out of the comparison."""
    _require_checkout()
    rows = _release_note_rows()
    assert "A public key is required" in _titles(rows), (
        f"the parse of {_RELEASE_NOTES.name} no longer finds the row "
        f"`A public key is required` under `{_BEFORE_YOU_UPGRADE}`: did the "
        f"table's shape change? Update _release_note_rows."
    )
    untitled = _untitled(rows)
    assert not untitled, (
        f"these rows of `{_BEFORE_YOU_UPGRADE}` in {_RELEASE_NOTES.name} do not "
        f"open with a bold title (`| **Title** | ...`): {untitled}"
    )


def test_every_security_row_has_a_bold_title():
    _require_checkout()
    untitled = _untitled(_security_rows())
    assert not untitled, (
        f"these rows of `{_REFUSED_BY_DEFAULT}` in {_SECURITY.name} do not open "
        f"with a bold title (`| **Title**: ...`), the title of the same default's "
        f"row in `{_BEFORE_YOU_UPGRADE}` of {_RELEASE_NOTES.name}: {untitled}"
    )


def test_every_default_in_the_release_notes_has_a_row_on_the_security_page():
    _require_checkout()
    missing = sorted(_titles(_release_note_rows()) - _titles(_security_rows()))
    assert not missing, (
        f"{len(missing)} defaults in `{_BEFORE_YOU_UPGRADE}` of "
        f"{_RELEASE_NOTES.name} have no row in `{_REFUSED_BY_DEFAULT}` of "
        f"{_SECURITY.name}: {missing}. Add a row for each, under the same bold "
        f"title, with the setting that turns it off, or `None:` and what to do."
    )


def test_every_row_on_the_security_page_is_a_default_in_the_release_notes():
    _require_checkout()
    stale = sorted(_titles(_security_rows()) - _titles(_release_note_rows()))
    assert not stale, (
        f"{_SECURITY.name} has rows in `{_REFUSED_BY_DEFAULT}` whose title no row "
        f"of `{_BEFORE_YOU_UPGRADE}` in {_RELEASE_NOTES.name} has: {stale}. Give "
        f"each the title of its row there, or add that row."
    )
