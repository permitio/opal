"""The docs install permit-broadcaster at the version opal-server pins.

A backbone whose backend opal-server does not install, such as Apache Pulsar, needs
``pip install 'permit-broadcaster[<backend>]==<version>'`` beside opal-server. At another
version pip replaces opal-server's permit-broadcaster with one its pub/sub library does not
support, so each such command in the docs names the version opal-server pins, and moves with it.
"""

import re
import tomllib
from pathlib import Path
from typing import cast

import opal_server
from opal_server.tests.conftest import require_in_checkout

_REPO_ROOT = Path(opal_server.__file__).parents[3]
_DOCS = _REPO_ROOT / "documentation" / "docs"
_PYPROJECT = _REPO_ROOT / "packages" / "opal-server" / "pyproject.toml"
_PULSAR = _DOCS / "tutorials" / "run_opal_with_pulsar.mdx"
# The release notes name the versions of earlier releases.
_RELEASE_NOTES = _DOCS / "release-updates.mdx"
_PIN = re.compile(r"permit-broadcaster(?:\[[a-z,]*\])?==([0-9][0-9a-z.]*)")


def _pinned_version() -> str:
    project = tomllib.loads(_PYPROJECT.read_text())["project"]
    dependencies = cast("list[str]", project["dependencies"])
    [version] = [line.partition("==")[2] for line in dependencies if _PIN.fullmatch(line)]
    return version


def test_the_docs_install_the_broadcaster_that_opal_server_pins() -> None:
    require_in_checkout(_PYPROJECT, _PULSAR, _RELEASE_NOTES)
    pinned = _pinned_version()
    pins = [
        (page.relative_to(_DOCS).as_posix(), version)
        for page in sorted(_DOCS.rglob("*.md*"))
        if page != _RELEASE_NOTES
        for version in _PIN.findall(page.read_text())
    ]

    assert ("tutorials/run_opal_with_pulsar.mdx", pinned) in pins
    assert [pin for pin in pins if pin[1] != pinned] == []
