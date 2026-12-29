"""The files in api-snapshots/ match the packages, and api_snapshot.py sees what breaks a caller.

The second part runs the same comparison on a small package in a temporary directory, changed one
way at a time.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

from conftest import REPO_ROOT

SPEC = importlib.util.spec_from_file_location(
    "api_snapshot", Path(__file__).resolve().parents[1] / "api_snapshot.py"
)
assert SPEC is not None
assert SPEC.loader is not None
api_snapshot = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = api_snapshot
SPEC.loader.exec_module(api_snapshot)

SAMPLE = '''\
"""Shapes."""

from typing import NamedTuple

from pydantic import BaseModel, Field

__all__ = ["Square", "area"]


class _Shape:
    def scale(self, factor: int) -> None:
        """Make it larger."""


class Square(_Shape):
    """A square."""

    def __init__(self, side: int, colour: str = "red") -> None:
        self.side = side


class Order(BaseModel):
    count: int = Field(1, description="How many")


class Point(NamedTuple):
    x: int
    y: int = 0


def area(width: int, height: int = 1) -> int:
    """The area of a rectangle."""
    return _times(width, height)


def _times(one: int, other: int) -> int:
    return one * other
'''


@pytest.fixture
def packages(tmp_path: Path) -> Path:
    """The three packages, with SAMPLE as opal_common.shapes, and their current snapshots."""
    for name in api_snapshot.PACKAGES:
        package = tmp_path / "packages" / name.replace("_", "-") / name
        package.mkdir(parents=True)
        (package / "__init__.py").touch()
    shapes(tmp_path / "packages").write_text(SAMPLE)
    for name, text in api_snapshot.snapshots(tmp_path / "packages").items():
        (tmp_path / name).write_text(text)
    return tmp_path / "packages"


def shapes(packages: Path) -> Path:
    return packages / "opal-common" / "opal_common" / "shapes.py"


def changed_lines(packages: Path) -> list[str]:
    """The added and removed lines of the comparison with the fixture's snapshots."""
    return [
        line
        for line in api_snapshot.out_of_date(packages, packages.parent).splitlines()
        if not line.startswith(("---", "+++", "@@"))
    ]


def test_the_snapshots_match_the_packages() -> None:
    changes = api_snapshot.out_of_date(REPO_ROOT / "packages", api_snapshot.SNAPSHOTS)
    if changes:
        pytest.fail(
            f"The packages' public API is not what api-snapshots/ says:\n\n{changes}\n\n"
            f"If the change is meant, run this and commit the files:\n\n"
            f"  {api_snapshot.WRITE_COMMAND}\n\n"
            "A removed or changed line also needs an entry in "
            "documentation/docs/release-updates.mdx.",
            pytrace=False,
        )


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        pytest.param(
            "def area(",
            "def surface(",
            [
                "-opal_common.shapes:area function (width, height=...)",
                "+opal_common.shapes:surface function (width, height=...)",
            ],
            id="a function is renamed",
        ),
        pytest.param(
            "width: int, height",
            "width: int, *, height",
            [
                "-opal_common.shapes:area function (width, height=...)",
                "+opal_common.shapes:area function (width, *, height=...)",
            ],
            id="a parameter becomes keyword-only",
        ),
        pytest.param(
            "side: int, colour",
            "side: int, *, colour",
            [
                "-opal_common.shapes:Square.__init__ function (side, colour=...)",
                "+opal_common.shapes:Square.__init__ function (side, *, colour=...)",
            ],
            id="a constructor's parameter becomes keyword-only",
        ),
        pytest.param(
            "height: int = 1",
            "depth: int = 1",
            [
                "-opal_common.shapes:area function (width, height=...)",
                "+opal_common.shapes:area function (width, depth=...)",
            ],
            id="a parameter is renamed",
        ),
        pytest.param(
            "height: int = 1",
            "height: int",
            [
                "-opal_common.shapes:area function (width, height=...)",
                "+opal_common.shapes:area function (width, height)",
            ],
            id="a parameter loses its default",
        ),
        pytest.param(
            "def area(",
            "async def area(",
            [
                "-opal_common.shapes:area function (width, height=...)",
                "+opal_common.shapes:area async function (width, height=...)",
            ],
            id="a function becomes async",
        ),
        pytest.param(
            'class Order(BaseModel):\n    count: int = Field(1, description="How many")\n',
            "",
            [
                "-opal_common.shapes:Order class (pydantic.BaseModel)",
                "-opal_common.shapes:Order.count attribute",
            ],
            id="a class is removed",
        ),
        pytest.param(
            "class Order(BaseModel)",
            "class Order(dict)",
            [
                "-opal_common.shapes:Order class (pydantic.BaseModel)",
                "+opal_common.shapes:Order class (dict)",
            ],
            id="a class has another base",
        ),
        pytest.param(
            "Field(1, ",
            "Field(",
            [
                "-opal_common.shapes:Order.count attribute",
                "+opal_common.shapes:Order.count attribute required",
            ],
            id="a model's field loses its default",
        ),
        pytest.param(
            "y: int = 0",
            "y: int",
            [
                "-opal_common.shapes:Point.y attribute",
                "+opal_common.shapes:Point.y attribute required",
            ],
            id="a named tuple's field loses its default",
        ),
        pytest.param(
            "def scale(",
            "def grow(",
            [
                "-opal_common.shapes:Square.scale function (factor)",
                "+opal_common.shapes:Square.grow function (factor)",
            ],
            id="a method that a private base gives a public class is renamed",
        ),
        pytest.param(
            '["Square", "area"]',
            '["Square"]',
            ["-opal_common.shapes:area export"],
            id="a name leaves __all__",
        ),
    ],
)
def test_a_change_that_breaks_a_caller_shows(
    packages: Path, old: str, new: str, expected: list[str]
) -> None:
    assert SAMPLE.count(old) == 1

    shapes(packages).write_text(SAMPLE.replace(old, new))

    assert sorted(changed_lines(packages)) == sorted(expected)


def test_a_moved_module_shows(packages: Path) -> None:
    shapes(packages).rename(shapes(packages).with_name("figures.py"))

    changes = changed_lines(packages)

    assert "-opal_common.shapes module" in changes
    assert "+opal_common.figures module" in changes


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param("The area of a rectangle.", "Width times height.", id="docstring"),
        pytest.param("height: int = 1) -> int", "height: float = 1) -> float", id="annotation"),
        pytest.param("height: int = 1", "height: int = 2", id="default value"),
        pytest.param("_times", "_multiply", id="private function"),
        pytest.param("_Shape", "_Figure", id="private base"),
        pytest.param("\n\ndef area", "\n\n\n\ndef area", id="line numbers"),
        pytest.param("from pydantic", "import os\n\nfrom pydantic", id="import"),
    ],
)
def test_a_change_that_breaks_nobody_does_not_show(packages: Path, old: str, new: str) -> None:
    assert old in SAMPLE

    shapes(packages).write_text(SAMPLE.replace(old, new))

    assert changed_lines(packages) == []


def test_a_test_module_is_not_public(packages: Path) -> None:
    tests = shapes(packages).with_name("tests")
    tests.mkdir()
    (tests / "__init__.py").touch()
    (tests / "helper.py").write_text("def help_a_test() -> None: ...\n")
    shapes(packages).with_name("shapes_test.py").write_text("def test_area() -> None: ...\n")

    assert changed_lines(packages) == []


def test_write_brings_the_files_up_to_date(
    packages: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shapes(packages).write_text(SAMPLE.replace("def area(", "def surface("))
    monkeypatch.setattr(api_snapshot, "SNAPSHOTS", tmp_path / "written")

    api_snapshot.main([str(packages), "--write"])

    assert api_snapshot.out_of_date(packages, tmp_path / "written") == ""
    assert changed_lines(packages)
