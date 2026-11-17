"""The source distributions the release uploads to PyPI build on their own.

Each package's setup.py reads files the three packages share, which the
repository keeps outside the package's folder: ``packages/__packaging__.py``,
``packages/requirements.txt`` and the root README.md. A build from an sdist
(pip install --no-binary, a source-only mirror, a distro build) has only what
the sdist holds, so the sdist must carry them.

Each test copies the packages to a temporary folder, builds the sdist as the
release does (``python setup.py sdist``), unpacks it elsewhere and builds a
wheel from the unpacked folder alone, as pip does when it installs the sdist,
then reads the wheel's metadata.
"""

import email
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

REPOSITORY = Path(__file__).resolve().parents[4]
PACKAGES = REPOSITORY / "packages"


def _run(command, cwd: Path):
    result = subprocess.run(
        command, cwd=cwd, capture_output=True, text=True, timeout=300
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.fixture(scope="module")
def checkout(tmp_path_factory) -> Path:
    """The packages and the README, as the release builds them."""
    root = tmp_path_factory.mktemp("checkout")
    shutil.copytree(
        PACKAGES,
        root / "packages",
        ignore=shutil.ignore_patterns(
            "tests", "__pycache__", "*.egg-info", "build", "dist"
        ),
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


def _requirement_names(metadata: email.message.Message) -> set:
    return {
        requirement.split(";")[0]
        .split("[")[0]
        .split("=")[0]
        .split(">")[0]
        .split("<")[0]
        .strip()
        .lower()
        for requirement in metadata.get_all("Requires-Dist")
    }


@pytest.mark.parametrize(
    "package, own, sibling",
    [
        ("opal-common", "gitpython", None),
        ("opal-client", "aiofiles", "opal-common==0.0.0"),
        ("opal-server", "pygit2", "opal-common==0.0.0"),
    ],
)
def test_a_wheel_builds_from_the_sdist_alone(checkout, tmp_path, package, own, sibling):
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
        assert sibling in metadata.get_all("Requires-Dist")
    assert "OPAL" in metadata.get_payload()
