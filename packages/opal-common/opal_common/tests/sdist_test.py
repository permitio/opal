"""The distributions the release uploads to PyPI.

The sdists build on their own, and neither the sdists nor the wheels carry the
packages' tests.

Each package's setup.py reads files the three packages share, which the
repository keeps outside the package's folder: ``packages/__packaging__.py``,
``packages/requirements.txt`` and the root README.md. A build from an sdist
(pip install --no-binary, a source-only mirror, a distro build) has only what
the sdist holds, so the sdist must carry them.

Each test copies the packages to a temporary folder and builds there as the
release does (``python setup.py sdist bdist_wheel``). The sdist tests unpack
the sdist elsewhere and build a wheel from the unpacked folder alone, as pip
does when it installs the sdist, then read the wheel's metadata. The test of
what they ship builds from a copy that holds the tests, as the release's
checkout does, and lists the files of the sdist and of the wheel.
"""

import email
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest
from setuptools import find_packages

REPOSITORY = Path(__file__).resolve().parents[4]
PACKAGES = REPOSITORY / "packages"


def _run(command: list[str], cwd: Path) -> None:
    result = subprocess.run(  # noqa: S603  # this interpreter, running a package's setup.py
        command, cwd=cwd, capture_output=True, text=True, timeout=300, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture(scope="module")
def checkout(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The packages and the README, as the release builds them."""
    root = tmp_path_factory.mktemp("checkout")
    shutil.copytree(
        PACKAGES,
        root / "packages",
        ignore=shutil.ignore_patterns("tests", "__pycache__", "*.egg-info", "build", "dist"),
    )
    shutil.copy(REPOSITORY / "README.md", root / "README.md")
    return root


def _metadata_of_a_wheel_built_from_the_sdist(
    checkout: Path, package: str, tmp_path: Path
) -> email.message.Message:
    source = checkout / "packages" / package
    _run(
        [sys.executable, "setup.py", "-q", "sdist", "-d", str(tmp_path / "sdist")],
        source,
    )
    (sdist,) = (tmp_path / "sdist").glob("*.tar.gz")
    with tarfile.open(sdist) as tar:
        tar.extractall(tmp_path / "unpacked", filter="data")
    (unpacked,) = (tmp_path / "unpacked").iterdir()
    _run(
        [
            sys.executable,
            "setup.py",
            "-q",
            "bdist_wheel",
            "-d",
            str(tmp_path / "wheel"),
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
    assert metadata["Requires-Python"] == next(
        line.split('"')[1]
        for line in (PACKAGES / package / "setup.py").read_text().splitlines()
        if line.strip().startswith("python_requires=")
    )
    # The package's own requirements, and the ones all three share.
    assert own in names
    assert {"fastapi", "pydantic", "idna"} <= names
    if sibling is not None:
        assert sibling in _requirements(metadata)
    assert "OPAL" in metadata.get_payload()


@pytest.fixture(scope="module")
def checkout_with_tests(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The packages, their tests included, and the README, as the release's checkout holds them."""
    root = tmp_path_factory.mktemp("checkout-with-tests")
    shutil.copytree(
        PACKAGES,
        root / "packages",
        ignore=shutil.ignore_patterns("__pycache__", "*.egg-info", "build", "dist"),
    )
    shutil.copy(REPOSITORY / "README.md", root / "README.md")
    return root


def _packages_shipped(names: list[str], root: str) -> set[str]:
    """The import packages an archive ships.

    They are the folders, under root, of its __init__.py files, as dotted names.
    """
    return {
        name[len(root) :].rsplit("/", 1)[0].replace("/", ".")
        for name in names
        if name.startswith(root) and name.endswith("/__init__.py")
    }


@pytest.mark.parametrize("package", ["opal-common", "opal-client", "opal-server"])
def test_the_wheel_and_the_sdist_ship_every_package_but_the_tests(
    checkout_with_tests: Path, tmp_path: Path, package: str
) -> None:
    source = checkout_with_tests / "packages" / package
    module = package.replace("-", "_")
    dist = tmp_path / "dist"
    _run(
        [
            sys.executable,
            "setup.py",
            "-q",
            "sdist",
            "-d",
            str(dist),
            "bdist_wheel",
            "-d",
            str(dist),
        ],
        source,
    )
    (wheel,) = dist.glob("*.whl")
    (sdist,) = dist.glob("*.tar.gz")
    with zipfile.ZipFile(wheel) as archive:
        wheel_names = archive.namelist()
    with tarfile.open(sdist) as archive:
        sdist_names = archive.getnames()
    top = sdist.name.removesuffix(".tar.gz") + "/"
    # Every package setuptools finds in the source, but the tests packages and theirs.
    expected = {
        name
        for name in find_packages(where=str(source), include=(f"{module}*",))
        if "tests" not in name.split(".")
    }

    assert [n for n in wheel_names + sdist_names if "tests" in n.split("/")] == []
    assert _packages_shipped(wheel_names, "") == expected
    assert _packages_shipped(sdist_names, top) == expected
