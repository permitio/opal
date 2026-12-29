"""Tests of .github/scripts/check_dist.py.

They check what it lets a wheel and an sdist publish, what it fails, and its exit codes.
Each test writes made-up dists with zipfile and tarfile, laid out as hatchling lays out the
packages' wheels and sdists, and runs the script on them in a throwaway copy of the repository.
"""

import io
import tarfile
import zipfile
from pathlib import Path

import pytest

from conftest import ThrowawayRepo

SCRIPT = ".github/scripts/check_dist.py"
WHEEL = "opal_common-0.0.0-py3-none-any.whl"
SDIST = "opal_common-0.0.0.tar.gz"
SDIST_TOP = "opal_common-0.0.0"
MODULES = [
    "opal_common/__init__.py",
    "opal_common/config.py",
    "opal_common/fetcher/__init__.py",
    "opal_common/fetcher/fetcher_register.py",
    "opal_common/py.typed",
]
WHEEL_METADATA = [
    "opal_common-0.0.0.dist-info/METADATA",
    "opal_common-0.0.0.dist-info/WHEEL",
    "opal_common-0.0.0.dist-info/licenses/LICENSE",
    "opal_common-0.0.0.dist-info/RECORD",
]
SDIST_METADATA = [
    "PKG-INFO",
    ".gitignore",
    "LICENSE",
    "README.md",
    "hatch_readme.py",
    "pyproject.toml",
]

# Files no dist may publish, wherever they are.
NOT_PUBLISHED = [
    pytest.param("opal_common/tests/__init__.py", id="tests-package"),
    pytest.param("opal_common/tests/wire_compat/canon.py", id="tests-subpackage"),
    pytest.param("opal_common/fetcher/tests/fetcher_test.py", id="nested-tests"),
    pytest.param("opal_common/test/helpers.py", id="test-directory"),
    pytest.param("opal_common/fetcher/test_register.py", id="test-module-prefix"),
    pytest.param("opal_common/fetcher/register_test.py", id="test-module-suffix"),
    pytest.param("opal_common/conftest.py", id="conftest"),
    pytest.param("opal_common/certs/server.pem", id="pem"),
    pytest.param("opal_common/server.key", id="key"),
    pytest.param("opal_common/client.p12", id="p12"),
    pytest.param("opal_common/client.pfx", id="pfx"),
    pytest.param("opal_common/.env", id="env"),
    pytest.param("opal_common/.env.local", id="env-local"),
    pytest.param("opal_common_extra/__init__.py", id="other-package"),
    pytest.param("docs/index.md", id="other-directory"),
]


def write_wheel(directory: Path, names: list[str], file_name: str = WHEEL) -> Path:
    """A wheel holding an empty file at each name."""
    path = directory / file_name
    with zipfile.ZipFile(path, "w") as archive:
        for name in names:
            archive.writestr(name, "")
    return path


def write_sdist(
    directory: Path,
    names: list[str],
    file_name: str = SDIST,
    directories: tuple[str, ...] = (),
) -> Path:
    """An sdist holding its top directory, and an empty file at each name.

    Args:
        directory: Where to write it.
        names: Archive names; a name that does not start with "/" is put under the top
            directory, and one that does is written as it is, without the "/".
        file_name: The sdist's file name.
        directories: Directory entries to add under the top directory, as hatchling adds.
    """
    path = directory / file_name
    top = file_name.removesuffix(".tar.gz")
    with tarfile.open(path, "w:gz") as archive:
        for name in (top, *(f"{top}/{d}" for d in directories)):
            entry = tarfile.TarInfo(name)
            entry.type = tarfile.DIRTYPE
            archive.addfile(entry)
        for name in names:
            entry = tarfile.TarInfo(name[1:] if name.startswith("/") else f"{top}/{name}")
            archive.addfile(entry, io.BytesIO(b""))
    return path


def clean(kind: str, directory: Path, extra: tuple[str, ...] = ()) -> Path:
    """A dist of the kind with the package's modules, its metadata and the extra names."""
    if kind == "wheel":
        return write_wheel(directory, [*MODULES, *WHEEL_METADATA, *extra])
    return write_sdist(directory, [*MODULES, *SDIST_METADATA, *extra])


def member(kind: str, name: str) -> str:
    """The archive's name for a file of the dist, as the script reports it."""
    return name if kind == "wheel" else f"{SDIST_TOP}/{name}"


@pytest.fixture
def repo(throwaway_repo: ThrowawayRepo) -> ThrowawayRepo:
    throwaway_repo.copy(SCRIPT)
    return throwaway_repo


@pytest.fixture
def dists(repo: ThrowawayRepo) -> Path:
    directory = repo.tmp / "dist"
    directory.mkdir()
    return directory


def test_an_sdist_root_license_passes(repo: ThrowawayRepo, dists: Path) -> None:
    sdist = clean("sdist", dists)

    run = repo.run(SCRIPT, str(sdist))

    assert run.returncode == 0, run.output
    assert f"check-dist: {SDIST}: PASS" in run.stdout


def test_a_clean_wheel_and_sdist_pass(repo: ThrowawayRepo, dists: Path) -> None:
    wheel = clean("wheel", dists)
    sdist = clean("sdist", dists)

    run = repo.run(SCRIPT, str(wheel), str(sdist))

    assert run.returncode == 0, run.output
    assert f"check-dist: {WHEEL}: PASS" in run.stdout
    assert f"check-dist: {SDIST}: PASS" in run.stdout
    # The four modules of MODULES, besides py.typed.
    assert "4 modules of opal_common" in run.stdout


@pytest.mark.parametrize("kind", ["wheel", "sdist"])
@pytest.mark.parametrize("name", NOT_PUBLISHED)
def test_a_file_that_must_not_be_published_fails_the_dist(
    repo: ThrowawayRepo, dists: Path, kind: str, name: str
) -> None:
    dist = clean(kind, dists, extra=(name,))

    run = repo.run(SCRIPT, str(dist))

    assert run.returncode == 1, run.output
    assert f"check-dist: {dist.name}: {member(kind, name)}: " in run.stdout
    assert f"check-dist: {dist.name}: FAIL" in run.stdout


@pytest.mark.parametrize(
    ("kind", "name"),
    [
        pytest.param("wheel", "README.md", id="wheel-root-file"),
        pytest.param("wheel", "LICENSE", id="wheel-root-license"),
        pytest.param("wheel", "opal_common-0.0.0.data/scripts/run", id="wheel-data"),
        pytest.param("sdist", "notes.txt", id="sdist-root-file"),
        pytest.param("sdist", "docs/conf.py", id="sdist-other-directory"),
        pytest.param("sdist", "/elsewhere/opal_common/x.py", id="outside-the-top"),
    ],
)
def test_a_file_outside_the_package_and_its_metadata_fails_the_dist(
    repo: ThrowawayRepo, dists: Path, kind: str, name: str
) -> None:
    dist = clean(kind, dists, extra=(name,))

    run = repo.run(SCRIPT, str(dist))

    assert run.returncode == 1, run.output
    reported = name[1:] if name.startswith("/") else member(kind, name)
    assert f"check-dist: {dist.name}: {reported}: outside" in run.stdout


@pytest.mark.parametrize("kind", ["wheel", "sdist"])
@pytest.mark.parametrize(
    "elsewhere",
    [
        pytest.param((), id="no-marker"),
        pytest.param(("opal_common/fetcher/py.typed",), id="marker-of-a-subpackage"),
    ],
)
def test_a_package_without_its_type_marker_fails_the_dist(
    repo: ThrowawayRepo, dists: Path, kind: str, elsewhere: tuple[str, ...]
) -> None:
    """A marker in a subpackage covers that subpackage alone."""
    names = [name for name in MODULES if name != "opal_common/py.typed"]
    if kind == "wheel":
        dist = write_wheel(dists, [*names, *WHEEL_METADATA, *elsewhere])
    else:
        dist = write_sdist(dists, [*names, *SDIST_METADATA, *elsewhere])

    run = repo.run(SCRIPT, str(dist))

    assert run.returncode == 1, run.output
    marker = member(kind, "opal_common/py.typed")
    assert f"check-dist: {dist.name}: {marker}: missing" in run.stdout
    assert f"check-dist: {dist.name}: FAIL" in run.stdout


def test_an_empty_tests_directory_fails_the_sdist(repo: ThrowawayRepo, dists: Path) -> None:
    """Hatchling writes a directory entry for each directory of an sdist."""
    sdist = write_sdist(
        dists,
        [*MODULES, *SDIST_METADATA],
        directories=("opal_common", "opal_common/tests"),
    )

    run = repo.run(SCRIPT, str(sdist))

    assert run.returncode == 1, run.output
    assert f"{SDIST_TOP}/opal_common/tests: " in run.stdout


@pytest.mark.parametrize(
    ("kind", "names"),
    [
        pytest.param("wheel", [], id="empty-wheel"),
        pytest.param("wheel", WHEEL_METADATA, id="wheel-of-metadata"),
        pytest.param("wheel", ["opal_common/py.typed"], id="wheel-without-a-module"),
        pytest.param("sdist", [], id="empty-sdist"),
        pytest.param("sdist", SDIST_METADATA, id="sdist-of-metadata"),
    ],
)
def test_a_dist_without_a_module_of_its_package_did_not_run(
    repo: ThrowawayRepo, dists: Path, kind: str, names: list[str]
) -> None:
    write = write_wheel if kind == "wheel" else write_sdist
    dist = write(dists, names)

    run = repo.run(SCRIPT, str(dist))

    assert run.returncode == 2, run.output
    assert f"check-dist: {dist.name}: DID NOT RUN: " in run.stdout
    assert "no module of opal_common" in run.stdout


def test_no_dist_did_not_run(repo: ThrowawayRepo) -> None:
    run = repo.run(SCRIPT)

    assert run.returncode == 2, run.output


@pytest.mark.parametrize(
    "file_name",
    [
        pytest.param("opal_common-0.0.0.zip", id="not-a-dist"),
        pytest.param(WHEEL, id="unreadable-wheel"),
        pytest.param(SDIST, id="unreadable-sdist"),
    ],
)
def test_a_file_that_cannot_be_read_as_a_dist_did_not_run(
    repo: ThrowawayRepo, dists: Path, file_name: str
) -> None:
    path = dists / file_name
    path.write_bytes(b"not an archive")

    run = repo.run(SCRIPT, str(path))

    assert run.returncode == 2, run.output
    assert f"check-dist: {file_name}: DID NOT RUN: " in run.stdout


@pytest.mark.parametrize(
    ("kind", "file_name"),
    [
        pytest.param("wheel", "opal_common-py3-none-any.whl", id="wheel"),
        pytest.param("sdist", "opal-common-0.0.0.tar.gz", id="sdist"),
    ],
)
def test_a_dist_not_named_as_its_kind_is_did_not_run(
    repo: ThrowawayRepo, dists: Path, kind: str, file_name: str
) -> None:
    """A name the script cannot read leaves nothing to check against.

    The name gives the package the dist must hold.
    """
    dist = clean(kind, dists).rename(dists / file_name)

    run = repo.run(SCRIPT, str(dist))

    assert run.returncode == 2, run.output
    assert f"check-dist: {file_name}: DID NOT RUN: not named as a" in run.stdout


def test_a_missing_dist_did_not_run(repo: ThrowawayRepo, dists: Path) -> None:
    run = repo.run(SCRIPT, str(dists / WHEEL))

    assert run.returncode == 2, run.output
    assert f"check-dist: {WHEEL}: DID NOT RUN: " in run.stdout


def test_only_the_dist_that_carries_a_test_fails(repo: ThrowawayRepo, dists: Path) -> None:
    wheel = clean("wheel", dists)
    sdist = clean("sdist", dists, extra=("opal_common/tests/config_test.py",))

    run = repo.run(SCRIPT, str(wheel), str(sdist))

    assert run.returncode == 1, run.output
    assert f"check-dist: {WHEEL}: PASS" in run.stdout
    assert f"check-dist: {SDIST}: FAIL" in run.stdout
    assert f"{WHEEL}: opal_common/" not in run.stdout


def test_a_dist_that_did_not_run_outranks_one_that_failed(repo: ThrowawayRepo, dists: Path) -> None:
    failed = clean("wheel", dists, extra=("opal_common/conftest.py",))
    unread = dists / SDIST
    unread.write_bytes(b"not a tar")

    run = repo.run(SCRIPT, str(failed), str(unread))

    assert run.returncode == 2, run.output
    assert f"check-dist: {WHEEL}: FAIL" in run.stdout
    assert f"check-dist: {SDIST}: DID NOT RUN: " in run.stdout
