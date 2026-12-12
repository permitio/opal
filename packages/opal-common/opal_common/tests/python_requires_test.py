"""The Python versions each OPAL package installs on.

TarSafe extracts API policy bundles with tarfile's ``data`` filter, which
CPython 3.11 has from 3.11.4 on: an older 3.11 would fail every bundle. The
packages require 3.14 or later, which has it from 3.14.0.
"""

import ast
from pathlib import Path

import pytest
from packaging.specifiers import SpecifierSet

PACKAGES = Path(__file__).resolve().parents[3]


def _python_requires(package: str) -> SpecifierSet:
    tree = ast.parse((PACKAGES / package / "setup.py").read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "python_requires":
            return SpecifierSet(ast.literal_eval(node.value))
    raise AssertionError(f"{package}/setup.py sets no python_requires")


@pytest.mark.parametrize("package", ["opal-common", "opal-client", "opal-server"])
def test_no_package_installs_on_a_python_without_the_tar_data_filter(package):
    supported = _python_requires(package)

    assert [v for v in ("3.10.18", "3.11.0", "3.11.3") if v in supported] == []
    assert [v for v in ("3.14.0", "3.14.4") if v not in supported] == []


@pytest.mark.parametrize("package", ["opal-common", "opal-client", "opal-server"])
def test_every_package_installs_on_a_python_newer_than_the_one_ci_tests(package):
    """pip does not report an upper limit: on a Python above it, pip installs
    the newest older release that admits that Python, without a word."""
    supported = _python_requires(package)

    assert [v for v in ("3.15.0", "3.16.0") if v not in supported] == []
    assert "3.13.9" not in supported
