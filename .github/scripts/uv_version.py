"""Print the uv version that the dev group of pyproject.toml pins.

The CI workflows install uv with setup-uv at this version, so the lock decides which uv runs.
``uv_version.py [pyproject]`` exits 2 when the file holds no single exact ``uv==<version>`` pin.
"""

import re
import sys
import tomllib
from pathlib import Path
from typing import cast

PIN = re.compile(r"^uv==(\d+\.\d+\.\d+)$")


def pinned_uv(pyproject: Path) -> str:
    """The version of the one ``uv==`` pin in the dev group.

    Raises:
        ValueError: The dev group holds no ``uv==`` pin, or more than one.
    """
    with pyproject.open("rb") as fh:
        document = cast("dict[str, dict[str, list[object]]]", tomllib.load(fh))
    groups = document["dependency-groups"]
    pins: list[str] = [
        match.group(1)
        for requirement in groups["dev"]
        if isinstance(requirement, str) and (match := PIN.match(requirement))
    ]
    if len(pins) != 1:
        message = f"expected one 'uv==<version>' pin in the dev group, found {len(pins)}"
        raise ValueError(message)
    return str(pins[0])


def main(argv: list[str]) -> int:
    """Print the pinned uv version; exit 2 with a message when there is no single pin."""
    pyproject = Path(argv[1]) if len(argv) > 1 else Path("pyproject.toml")
    try:
        version = pinned_uv(pyproject)
    except ValueError as error:
        sys.stderr.write(f"uv_version: {error}\n")
        return 2
    sys.stdout.write(f"{version}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
