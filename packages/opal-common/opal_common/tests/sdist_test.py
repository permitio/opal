"""The distributions the release uploads to PyPI.

The sdists build on their own, and neither the sdists nor the wheels carry the
packages' tests.

Each package's pyproject.toml reads the README.md the three packages share, which
the repository keeps outside the package's folder. A build from an sdist (pip
install --no-binary, a source-only mirror, a distro build) has only what the sdist
holds, so the sdist must carry the README.

Each test copies the packages to a temporary folder and builds there as the
release does (``uv build``). The sdist tests unpack the sdist elsewhere and build a
wheel from the unpacked folder alone, as pip does when it installs the sdist, then
read the wheel's metadata. The test of what they ship builds from a copy that holds
the tests, as the release's checkout does, and lists the files of the sdist and of
the wheel.
"""

import email
import shutil
import subprocess
import tarfile
import tomllib
import zipfile
from pathlib import Path

import pytest
from packaging.requirements import Requirement

REPOSITORY = Path(__file__).resolve().parents[4]
PACKAGES = REPOSITORY / "packages"
PACKAGE_NAMES = ["opal-common", "opal-client", "opal-server"]
SOURCE_URL = "https://github.com/permitio/opal"


def _run(command: list[str], cwd: Path) -> None:
    result = subprocess.run(  # uv builds the package from its pyproject.toml
        command, cwd=cwd, capture_output=True, text=True, timeout=300, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr


def _copy_packages(root: Path, ignore: tuple[str, ...]) -> Path:
    shutil.copytree(
        PACKAGES,
        root / "packages",
        ignore=shutil.ignore_patterns(
            "__pycache__", "*.egg-info", "build", "dist", ".venv", *ignore
        ),
    )
    shutil.copy(REPOSITORY / "README.md", root / "README.md")
    shutil.copy(REPOSITORY / "LICENSE", root / "LICENSE")
    return root


@pytest.fixture(scope="module")
def checkout(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The packages and the README, as the release builds them, without the tests."""
    return _copy_packages(tmp_path_factory.mktemp("checkout"), ignore=("tests",))


@pytest.fixture(scope="module")
def checkout_with_tests(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The packages, their tests included, and the README, as the release's checkout holds them."""
    return _copy_packages(tmp_path_factory.mktemp("checkout-with-tests"), ignore=())


def _sdist_of(source: Path, out: Path) -> Path:
    _run(
        ["uv", "build", "--sdist", "--no-build-isolation", "--out-dir", str(out), str(source)],
        source,
    )
    (sdist,) = out.glob("*.tar.gz")
    return sdist


def _metadata_of_a_wheel_built_from_the_sdist(
    checkout: Path, package: str, tmp_path: Path
) -> email.message.Message:
    sdist = _sdist_of(checkout / "packages" / package, tmp_path / "sdist")
    with tarfile.open(sdist) as tar:
        tar.extractall(tmp_path / "unpacked", filter="data")
    (unpacked,) = (tmp_path / "unpacked").iterdir()
    _run(
        [
            "uv",
            "build",
            "--wheel",
            "--no-build-isolation",
            "--out-dir",
            str(tmp_path / "wheel"),
            str(unpacked),
        ],
        unpacked,
    )
    (wheel,) = (tmp_path / "wheel").glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        (name,) = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
        return email.message_from_bytes(archive.read(name))


def _requirements(metadata: email.message.Message) -> list[str]:
    requirements = metadata.get_all("Requires-Dist")
    assert requirements is not None, "the wheel's metadata names no requirement"
    return requirements


def _requirement_names(metadata: email.message.Message) -> set[str]:
    return {
        requirement.split(";")[0]
        .split("[")[0]
        .split("=")[0]
        .split(">")[0]
        .split("<")[0]
        .strip()
        .lower()
        for requirement in _requirements(metadata)
    }


def _requires_python(package: str) -> str:
    project = tomllib.loads((PACKAGES / package / "pyproject.toml").read_text())
    requires_python = project["project"]["requires-python"]
    assert isinstance(requires_python, str), "pyproject.toml's requires-python is not a string"
    return requires_python


@pytest.mark.parametrize(
    ("package", "own", "sibling"),
    [
        ("opal-common", "gitpython", None),
        ("opal-client", "aiofiles", "opal-common==0.0.0"),
        ("opal-server", "pygit2", "opal-common==0.0.0"),
    ],
)
def test_a_wheel_builds_from_the_sdist_alone(
    checkout: Path, tmp_path: Path, package: str, own: str, sibling: str | None
) -> None:
    metadata = _metadata_of_a_wheel_built_from_the_sdist(checkout, package, tmp_path)

    names = _requirement_names(metadata)
    assert metadata["Name"] == package
    assert metadata["Requires-Python"] == _requires_python(package)
    # What PyPI's page credits and links to; tools find the repository by these links.
    assert metadata["Author"] == "Permit.io Ltd."
    assert metadata["Author-email"] == "support@permit.io"
    assert metadata.get_all("Project-URL") == [
        f"Homepage, {SOURCE_URL}",
        f"Repository, {SOURCE_URL}",
    ]
    # The package's own requirements, and the ones all three share.
    assert own in names
    assert {"fastapi", "pydantic", "idna"} <= names
    if sibling is not None:
        assert sibling in _requirements(metadata)
    assert "OPAL" in metadata.get_payload()


@pytest.mark.parametrize(
    ("package", "dependency", "release"),
    [
        # click.ParamType takes a type argument from 8.4.0 on, and confi.py gives it one at import.
        ("opal-common", "click", "8.3.1"),
        ("opal-server", "click", "8.3.1"),
        # With click 8.2 or later, typer before 0.16.0 fails to build or to describe the commands.
        ("opal-common", "typer", "0.15.3"),
        ("opal-client", "typer", "0.15.3"),
        ("opal-server", "typer", "0.15.3"),
    ],
)
def test_the_declared_range_leaves_out_a_release_opal_fails_with(
    package: str, dependency: str, release: str
) -> None:
    """An installer that upgrades OPAL keeps an installed release that the range allows."""
    project = tomllib.loads((PACKAGES / package / "pyproject.toml").read_text())
    (declared,) = (
        requirement
        for requirement in map(Requirement, project["project"]["dependencies"])
        if requirement.name == dependency
    )

    assert not declared.specifier.contains(release)


def _packages_shipped(names: list[str], root: str) -> set[str]:
    """The import packages an archive ships.

    They are the folders, under root, of its __init__.py files, as dotted names.
    """
    return {
        name[len(root) :].rsplit("/", 1)[0].replace("/", ".")
        for name in names
        if name.startswith(root) and name.endswith("/__init__.py")
    }


@pytest.mark.parametrize("package", PACKAGE_NAMES)
def test_the_wheel_and_the_sdist_ship_every_package_but_the_tests(
    checkout_with_tests: Path, tmp_path: Path, package: str
) -> None:
    source = checkout_with_tests / "packages" / package
    module = source / package.replace("-", "_")
    dist = tmp_path / "dist"
    sdist = _sdist_of(source, dist)
    _run(
        ["uv", "build", "--wheel", "--no-build-isolation", "--out-dir", str(dist), str(source)],
        source,
    )
    (wheel,) = dist.glob("*.whl")
    with zipfile.ZipFile(wheel) as archive:
        wheel_names = archive.namelist()
    with tarfile.open(sdist) as archive:
        sdist_names = archive.getnames()
    top = sdist.name.removesuffix(".tar.gz") + "/"
    # Every package in the source, but the tests packages and theirs.
    expected = {
        init.parent.relative_to(source).as_posix().replace("/", ".")
        for init in module.rglob("__init__.py")
        if "tests" not in init.parent.relative_to(source).parts
    }

    assert [n for n in wheel_names + sdist_names if "tests" in n.split("/")] == []
    assert _packages_shipped(wheel_names, "") == expected
    assert _packages_shipped(sdist_names, top) == expected


@pytest.mark.parametrize("package", PACKAGE_NAMES)
def test_each_sdist_carries_the_readme_and_the_license(
    checkout: Path, tmp_path: Path, package: str
) -> None:
    sdist = _sdist_of(checkout / "packages" / package, tmp_path / "sdist")
    with tarfile.open(sdist) as tar:
        names = set(tar.getnames())
    top = sdist.name.removesuffix(".tar.gz")

    assert f"{top}/README.md" in names
    assert f"{top}/LICENSE" in names
