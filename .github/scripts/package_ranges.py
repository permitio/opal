"""Print the dependency ranges of the OPAL packages' pyproject.toml files, one requirement a line.

vuln.sh resolves these ranges, which every downstream install resolves. The packages themselves
are left out: they are the code under test, and the range that opal-client and opal-server give
opal-common is a pin on this repository's own version, which no index has.

``package_ranges.py <pyproject.toml>...`` exits 2 when a file is unreadable or has no project.
"""

import re
import sys
import tomllib
from pathlib import Path
from typing import cast

OPAL_PACKAGES = frozenset({"opal-common", "opal-client", "opal-server"})
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def requirement_name(requirement: str) -> str:
    """The normalized project name at the start of a requirement string."""
    match = NAME.match(requirement)
    if match is None:
        message = f"no project name at the start of {requirement!r}"
        raise ValueError(message)
    return re.sub(r"[-_.]+", "-", match.group(0)).lower()


def dependencies(pyproject: Path) -> list[str]:
    """The project's own dependency ranges, without the OPAL packages.

    Raises:
        ValueError: The file has no project table, or a dependency has no name.
    """
    with pyproject.open("rb") as fh:
        document = cast("dict[str, dict[str, object]]", tomllib.load(fh))
    project = document.get("project")
    if project is None:
        message = f"{pyproject} has no [project] table"
        raise ValueError(message)
    requirements = cast("list[str]", project.get("dependencies", []))
    return [
        requirement
        for requirement in requirements
        if requirement_name(requirement) not in OPAL_PACKAGES
    ]


def main(argv: list[str]) -> int:
    """Print the ranges of every file named; exit 2 with a message when one cannot be read."""
    ranges: set[str] = set()
    try:
        for name in argv[1:]:
            ranges.update(dependencies(Path(name)))
    except (OSError, ValueError, tomllib.TOMLDecodeError) as error:
        sys.stderr.write(f"package_ranges: {error}\n")
        return 2
    if not ranges:
        sys.stderr.write("package_ranges: no requirement in the files named\n")
        return 2
    sys.stdout.write("".join(f"{requirement}\n" for requirement in sorted(ranges)))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
