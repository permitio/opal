#!/usr/bin/env python3
"""Check that every release a change adds to uv.lock is older than the cooldown.

``lock_age.py [--now TIME] [--pyproject FILE] <base uv.lock> <uv.lock>`` reads the releases that
the second lock holds and the first does not, from a package index, and fails when a file of one
was uploaded after the cutoff that pyproject.toml's ``[tool.uv]`` sets: ``exclude-newer``, unless
``exclude-newer-package`` gives the package a cutoff of its own, or ``false`` for none. A cutoff is
an RFC 3339 time, a duration before now (``7 days``, ``1 week``, ``24 hours``, or ISO 8601 such as
``P7D``) or ``false``. The pre-commit job of tests.yml runs it on a pull request, against the
lock of its base.

uv applies the same cutoff to each file when it resolves, but ``uv lock --check`` passes a lock
that holds a younger file when the lock records the same settings, as a hand edit or another uv
can leave it. A security fix that cannot wait gets a dated entry under ``exclude-newer-package``,
with the reason in a comment, removed once the cooldown has passed.

``--now`` sets the current time, for tests. Exit codes: 0 when every release added is older than
its cutoff; 1 when one is younger, or a file of one has no upload time; 2 when a file cannot be
read or a cutoff is not one of the forms above.
"""

import argparse
import re
import sys
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

FRIENDLY = re.compile(r"(?P<count>\d+)\s*(?P<unit>week|day|hour|minute|second)s?")
ISO_DURATION = re.compile(
    r"P(?:(?P<weeks>\d+)W)?(?:(?P<days>\d+)D)?"
    r"(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?"
)

type Table = dict[str, object]


@dataclass(frozen=True)
class Release:
    """A release that a lock takes from a package index, with the upload time of each file."""

    name: str
    version: str
    uploads: tuple[tuple[str, datetime | None], ...]


def parse_time(text: str) -> datetime:
    """An RFC 3339 time, such as an upload time of uv.lock, in UTC.

    Raises:
        ValueError: The text is not a time with a UTC offset.
    """
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        message = f"{text!r} has no UTC offset"
        raise ValueError(message)
    return moment.astimezone(UTC)


def cutoff(setting: object, now: datetime) -> datetime | None:
    """The time a setting of exclude-newer stands for, or None for false.

    Raises:
        ValueError: The setting is not an RFC 3339 time, a duration or false.
    """
    if setting is False:
        return None
    message = f"{setting!r} is not an RFC 3339 time, a duration such as '7 days' or 'P7D', or false"
    text = setting.strip() if isinstance(setting, str) else ""
    if friendly := FRIENDLY.fullmatch(text):
        return now - timedelta(**{friendly["unit"] + "s": int(friendly["count"])})
    iso = ISO_DURATION.fullmatch(text)
    parts = {unit: int(count) for unit, count in iso.groupdict().items() if count} if iso else {}
    if parts and not text.endswith("T"):
        return now - timedelta(**parts)
    try:
        return parse_time(text)
    except ValueError:
        raise ValueError(message) from None


def cutoffs(pyproject: Path, now: datetime) -> tuple[datetime | None, dict[str, datetime | None]]:
    """The cutoff of exclude-newer, and the one of each package of exclude-newer-package.

    Raises:
        ValueError: exclude-newer is not set, or a setting is not a time, a duration or false.
    """
    with pyproject.open("rb") as fh:
        document = cast("Table", tomllib.load(fh))
    uv = cast("Table", cast("Table", document.get("tool", {})).get("uv", {}))
    if "exclude-newer" not in uv:
        message = f"{pyproject} sets no exclude-newer under [tool.uv], so there is no cooldown"
        raise ValueError(message)
    packages = cast("Table", uv.get("exclude-newer-package", {}))
    return cutoff(uv["exclude-newer"], now), {
        normalized(name): cutoff(setting, now) for name, setting in packages.items()
    }


def normalized(name: str) -> str:
    """A project name as uv.lock and an index write it."""
    return re.sub(r"[-_.]+", "-", name).lower()


def releases(lock: Path) -> dict[tuple[str, str], Release]:
    """The releases a lock takes from a package index, by name and version.

    Raises:
        ValueError: An upload time is not an RFC 3339 time.
    """
    with lock.open("rb") as fh:
        document = cast("Table", tomllib.load(fh))
    found: dict[tuple[str, str], Release] = {}
    for package in cast("list[Table]", document.get("package", [])):
        if "registry" not in cast("Table", package.get("source", {})):
            continue
        files = cast("list[Table]", package.get("wheels", []))
        if "sdist" in package:
            files = [cast("Table", package["sdist"]), *files]
        uploads = tuple(
            (
                str(file.get("url", "a file without a url")),
                parse_time(str(file["upload-time"])) if "upload-time" in file else None,
            )
            for file in files
        )
        release = Release(normalized(str(package["name"])), str(package["version"]), uploads)
        found[release.name, release.version] = release
    return found


def problems(
    added: list[Release],
    default: datetime | None,
    per_package: dict[str, datetime | None],
) -> list[str]:
    """Why each release added is not old enough, one line each."""
    lines: list[str] = []
    for release in added:
        limit = per_package.get(release.name, default)
        if limit is None:
            continue
        missing = [url for url, uploaded in release.uploads if uploaded is None]
        if missing:
            lines.append(
                f"{release.name} {release.version}: uv.lock has no upload time for "
                f"{len(missing)} of its files, such as {missing[0]}, so its age is not known"
            )
            continue
        newest = max((uploaded for _, uploaded in release.uploads if uploaded), default=None)
        if newest is not None and newest > limit:
            lines.append(
                f"{release.name} {release.version}: a file was uploaded {newest.isoformat()}, "
                f"after the cutoff {limit.isoformat()}"
            )
    return lines


def main(argv: list[str] | None = None) -> int:
    """Check the releases the lock adds; print what is too young and how to go on."""
    parser = argparse.ArgumentParser(
        prog="lock_age.py", description="Check that the releases a lock adds are old enough."
    )
    parser.add_argument("base", type=Path, help="the lock to compare with, such as the base's")
    parser.add_argument("lock", type=Path, help="the lock to check")
    parser.add_argument("--pyproject", type=Path, default=Path("pyproject.toml"))
    parser.add_argument("--now", type=parse_time, help="the current time, for tests")
    arguments = parser.parse_args(argv)
    now = cast("datetime | None", arguments.now) or datetime.now(UTC)
    try:
        default, per_package = cutoffs(arguments.pyproject, now)
        before = releases(arguments.base)
        after = releases(arguments.lock)
    except (OSError, ValueError, KeyError, tomllib.TOMLDecodeError) as error:
        sys.stderr.write(f"lock_age: {error}\n")
        return 2
    added = [release for key, release in sorted(after.items()) if key not in before]
    found = problems(added, default, per_package)
    for line in found:
        sys.stdout.write(f"lock_age: {line}\n")
    if found:
        sys.stdout.write(
            "lock_age: lock them once the cooldown has passed (uv lock does, with the settings of "
            "pyproject.toml); a security fix that cannot wait gets a dated entry under "
            "exclude-newer-package, with the reason\n"
        )
        return 1
    sys.stdout.write(f"lock_age: {len(added)} releases added, each older than its cutoff\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
