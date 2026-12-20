#!/usr/bin/env python3
"""Check the files of the wheels and sdists the release publishes to PyPI.

``check_dist.py <dist>...`` lists every file of each wheel (.whl) and sdist (.tar.gz) that
packages/*/pyproject.toml builds, and fails a dist that carries what must not be published: a file
in a tests or test directory, a test module (test_*.py, *_test.py), a conftest.py, a certificate,
key or environment file (.pem, .key, .p12, .pfx, .env*), or a file outside the dist's import
package and its own metadata. It also fails a dist whose import package lacks the py.typed marker,
without which type checkers ignore the package's annotations. The import package is the name the
file name starts with, such as opal_common for opal_common-0.10.0-py3-none-any.whl and
opal_common-0.10.0.tar.gz. A wheel holds the package and its .dist-info directory. An sdist holds,
under its top directory, the package, its SDIST_ROOT_FILES. Exit codes: 0 when every dist passes;
1 when a dist carries a file it must not or lacks the marker; 2 when the check did not run on a
dist: no dist given, a file that is not a wheel or an sdist, is not named as one or cannot be read,
or a dist that holds no module of its package.
"""

import argparse
import dataclasses
import sys
import tarfile
import zipfile
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath

TEST_DIRECTORIES = {"tests", "test"}
TEST_MODULES = ("test_*.py", "*_test.py", "conftest.py")
# As the E2E job's check that the images carry none of them (tests.yml).
CREDENTIALS = ("*.pem", "*.key", "*.p12", "*.pfx", ".env*")
# What an sdist holds at its top beside the package: what hatchling writes
# (PKG-INFO, .gitignore) and what each package's pyproject.toml carries with it so that the
# sdist builds on its own: the README and the hook that reads it (hatch_readme.py), and the
# repository's LICENSE. A wheel holds the LICENSE in its .dist-info directory instead.
SDIST_ROOT_FILES = {
    "PKG-INFO",
    ".gitignore",
    "LICENSE",
    "pyproject.toml",
    "README.md",
    "hatch_readme.py",
}
# The marker of PEP 561, at the top of the import package: type checkers read the annotations of
# an installed package only when it holds one.
TYPE_MARKER = "py.typed"


SDIST_NAME_PARTS = 2


class NotRunError(Exception):
    """The check did not run, for the reason in the message."""


@dataclasses.dataclass(frozen=True)
class Dist:
    """What a wheel or an sdist holds and where it may hold it.

    Attributes:
        package: The import package it ships.
        top: The directory every member lies in: "" for a wheel, "<name>-<version>" for an sdist.
        directories: The directories, under top, that may hold files.
        root_files: The files that may lie in top itself.
        members: Each member's name in the archive, and whether it is a directory.
    """

    package: str
    top: str
    directories: frozenset[str]
    root_files: frozenset[str]
    members: list[tuple[str, bool]]


def read_wheel(path: Path) -> Dist:
    """The members of a wheel and its layout.

    Raises:
        NotRunError: The file is not named as a wheel is, or cannot be read as a zip archive.
    """
    parts = path.name.removesuffix(".whl").split("-")
    if len(parts) not in (5, 6):
        message = "not named as a wheel is: <name>-<version>-<python>-<abi>-<platform>.whl"
        raise NotRunError(message)
    name, version = parts[0], parts[1]
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
    except (OSError, zipfile.BadZipFile) as e:
        message = f"cannot read it as a zip archive: {e}"
        raise NotRunError(message) from e
    return Dist(
        package=name,
        top="",
        directories=frozenset({name, f"{name}-{version}.dist-info"}),
        root_files=frozenset(),
        members=[(member.rstrip("/"), member.endswith("/")) for member in names],
    )


def read_sdist(path: Path) -> Dist:
    """The members of an sdist and its layout.

    Raises:
        NotRunError: The file is not named as an sdist is, or cannot be read as a gzipped tar
            archive.
    """
    top = path.name.removesuffix(".tar.gz")
    parts = top.split("-")
    if len(parts) != SDIST_NAME_PARTS:
        message = "not named as an sdist is: <name>-<version>.tar.gz, the name with no '-'"
        raise NotRunError(message)
    name = parts[0]
    try:
        with tarfile.open(path, "r:gz") as archive:
            members = [(member.name, member.isdir()) for member in archive.getmembers()]
    except (OSError, tarfile.TarError) as e:
        message = f"cannot read it as a gzipped tar archive: {e}"
        raise NotRunError(message) from e
    return Dist(
        package=name,
        top=top,
        directories=frozenset({name}),
        root_files=frozenset(SDIST_ROOT_FILES),
        members=members,
    )


def read(path: Path) -> Dist:
    """The members of a wheel or an sdist and its layout.

    Raises:
        NotRunError: The file is neither, or cannot be read.
    """
    if path.name.endswith(".whl"):
        return read_wheel(path)
    if path.name.endswith(".tar.gz"):
        return read_sdist(path)
    message = "neither a wheel (.whl) nor an sdist (.tar.gz)"
    raise NotRunError(message)


def problem_of(dist: Dist, name: str, *, is_directory: bool) -> str | None:
    """Why a member must not be published, or None when it may be."""
    if dist.top:
        if name == dist.top:
            return None
        if not name.startswith(f"{dist.top}/"):
            return f"outside the sdist's top directory {dist.top}"
        name = name.removeprefix(f"{dist.top}/")
    parts = PurePosixPath(name).parts
    if not parts:
        return None
    return _kind_problem(parts, is_directory=is_directory) or _placement_problem(
        dist, parts, is_directory=is_directory
    )


def _kind_problem(parts: tuple[str, ...], *, is_directory: bool) -> str | None:
    """Why a member is a test or a credential, or None when it is neither."""
    directories = parts if is_directory else parts[:-1]
    if any(part in TEST_DIRECTORIES for part in directories):
        return "in a tests or test directory"
    if not is_directory and any(fnmatchcase(parts[-1], p) for p in TEST_MODULES):
        return "a test module"
    if not is_directory and any(fnmatchcase(parts[-1], p) for p in CREDENTIALS):
        return "a certificate, key or environment file"
    return None


def _placement_problem(dist: Dist, parts: tuple[str, ...], *, is_directory: bool) -> str | None:
    """Why a member lies outside the places the dist may hold, or None when it lies in one."""
    if len(parts) == 1 and not is_directory:
        allowed = parts[0] in dist.root_files
    else:
        allowed = parts[0] in dist.directories
    if allowed:
        return None
    return f"outside the package {dist.package} and the dist's metadata"


def check(dist: Dist) -> tuple[list[str], int]:
    """The members a dist must not publish and the marker it lacks, and its module count.

    Each problem names its file and gives the reason. The module count is how many modules of the
    dist's package it holds.

    Raises:
        NotRunError: The dist holds no module of its package, so there was nothing to check.
    """
    problems = []
    modules = 0
    prefix = f"{dist.top}/{dist.package}/" if dist.top else f"{dist.package}/"
    for name, is_directory in dist.members:
        problem = problem_of(dist, name, is_directory=is_directory)
        if problem is not None:
            problems.append(f"{name}: {problem}")
        if not is_directory and name.startswith(prefix) and name.endswith(".py"):
            modules += 1
    if modules == 0:
        message = f"holds no module of {dist.package}, so nothing it ships was checked"
        raise NotRunError(message)
    if (f"{prefix}{TYPE_MARKER}", False) not in dist.members:
        problems.append(
            f"{prefix}{TYPE_MARKER}: missing, so type checkers would ignore the package's types"
        )
    return problems, modules


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    """The command line: the wheels and sdists to check."""
    parser = argparse.ArgumentParser(
        description="Check that wheels and sdists publish their types, no tests and no credentials."
    )
    parser.add_argument("dists", nargs="+", type=Path, help="the wheels and sdists to check")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Check each dist, print what each holds, and return the exit code."""
    try:
        args = parse_args(argv)
    except SystemExit as e:
        return 0 if e.code in (None, 0) else 2
    code = 0
    for path in args.dists:
        try:
            dist = read(path)
            problems, modules = check(dist)
        except NotRunError as e:
            sys.stdout.write(f"check-dist: {path.name}: DID NOT RUN: {e}\n")
            code = 2
            continue
        for problem in problems:
            sys.stdout.write(f"check-dist: {path.name}: {problem}\n")
        if problems:
            sys.stdout.write(f"check-dist: {path.name}: FAIL\n")
            code = max(code, 1)
            continue
        files = sum(1 for _, is_directory in dist.members if not is_directory)
        sys.stdout.write(
            f"check-dist: {path.name}: PASS: {files} files, {modules} modules of {dist.package}\n"
        )
    return code


if __name__ == "__main__":
    sys.exit(main())
