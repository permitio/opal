"""Hatchling metadata hook: the long description is the repository README.

The README lives at the repository root, outside each package's folder. The sdist carries a copy
beside pyproject.toml, so the sdist builds on its own; the hook prefers that copy. Each OPAL
package has an identical copy of this file, because pyproject.toml must name it by a path that
exists both in the repository and in the sdist.
"""

from pathlib import Path
from typing import override

from hatchling.metadata.plugin.interface import MetadataHookInterface


class ReadmeMetadataHook(MetadataHookInterface):
    """Sets the long description to the README: the sdist's copy, else the repository's."""

    PLUGIN_NAME = "custom"

    @override
    def update(self, metadata: dict[str, object]) -> None:
        """Read the README into the metadata's readme field."""
        root = Path(self.root)
        readme = root / "README.md"
        if not readme.exists():
            readme = root / ".." / ".." / "README.md"
        metadata["readme"] = {
            "content-type": "text/markdown",
            "text": readme.read_text(encoding="utf-8"),
        }
