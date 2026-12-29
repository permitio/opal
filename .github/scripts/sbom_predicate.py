"""Print the in-toto predicate type that actions/attest gives an SPDX JSON SBOM.

actions/attest names an SPDX document's predicate by its version, as
``https://spdx.dev/Document/v<version>``, where the version is the SBOM's ``spdxVersion``
without its ``SPDX-`` prefix (``SPDX-2.3`` gives ``v2.3``). The release verifies the attestation
with this name, so it reads the name from the SBOM rather than hard-coding a version.
``sbom_predicate.py <sbom file>`` exits 2 when the file is not an SPDX JSON document.
"""

import json
import sys
from pathlib import Path

PREFIX = "SPDX-"
PREDICATE = "https://spdx.dev/Document/v{}"


def predicate_type(sbom: Path) -> str:
    """The predicate type of the SPDX JSON document at ``sbom``.

    Raises:
        ValueError: The file is not JSON, or it lacks an SPDX ``spdxVersion`` of the form
            ``SPDX-<version>``.
    """
    try:
        document: object = json.loads(sbom.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        message = f"{sbom} is not a readable JSON file: {error}"
        raise ValueError(message) from error
    spdx_version: object = document.get("spdxVersion") if isinstance(document, dict) else None
    if not isinstance(spdx_version, str) or not spdx_version.startswith(PREFIX):
        message = f"{sbom} has no spdxVersion of the form SPDX-<version>"
        raise ValueError(message)
    version: str = spdx_version.removeprefix(PREFIX)
    if not version:
        message = f"{sbom} has an empty spdxVersion"
        raise ValueError(message)
    return PREDICATE.format(version)


def main(argv: list[str]) -> int:
    """Print the predicate type of the SBOM named by the one argument; exit 2 on a bad file."""
    arguments = argv[1:]
    if len(arguments) != 1:
        sys.stderr.write("usage: sbom_predicate.py <sbom file>\n")
        return 2
    try:
        predicate = predicate_type(Path(arguments[0]))
    except ValueError as error:
        sys.stderr.write(f"sbom_predicate: {error}\n")
        return 2
    sys.stdout.write(f"{predicate}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
