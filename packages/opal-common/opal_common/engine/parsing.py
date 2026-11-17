import re
from typing import Optional

# A rego module's package declaration: its first statement, which may be
# indented and followed by a comment.
REGO_PACKAGE_DECLARATION = re.compile(
    r"^\s*package\s+([a-zA-Z0-9_\.\"\[\]\-]+)\s*(?:#.*)?$"
)
# What may come before it: blank lines and comments.
_BLANK_OR_COMMENT = re.compile(r"^\s*(?:#.*)?$")


def get_rego_package(contents: str) -> Optional[str]:
    """The package a rego module declares, or None.

    Only the module's first statement, after blank lines and comments, is
    read: a later line that reads as a package declaration (in a raw
    string, say) is not the module's package. None when that statement is
    not a package declaration (probably an invalid .rego file).
    """
    for line in contents.splitlines():
        if _BLANK_OR_COMMENT.match(line):
            continue
        match = REGO_PACKAGE_DECLARATION.match(line)
        return match.group(1) if match is not None else None
    return None
