"""Print what outside code can import and call in the OPAL packages, one sorted line an item.

``api_snapshot.py [packages-directory]`` prints the lines, and ``--write`` writes them to
api-snapshots/, one file a package. test_api_snapshot.py fails while those files are out of date, so
a pull request that changes the public API shows the change in its diff.

griffe reads the source without importing it. An item is public when no part of its path starts
with an underscore; a class's special methods count too, since a call of the class is a call of its
``__init__``. What a public class inherits from a private one is listed as its own. Docstrings,
annotations, default values and line numbers are left out.
"""

import argparse
import difflib
import inspect
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import griffe

if TYPE_CHECKING:
    from collections.abc import Iterator

REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ("opal_client", "opal_common", "opal_server")
SNAPSHOTS = REPO_ROOT / "api-snapshots"
WRITE_COMMAND = "uv run --locked python .github/scripts/api_snapshot.py --write"
# Bases that say nothing about a class: one is every class's, the other is a spelling of class C[T].
PLAIN_BASES = {"object", "typing.Generic"}
# Bases that make a constructor of the class's fields. griffe adds a dataclass's by itself.
FIELD_BASES = {"pydantic.BaseModel", "typing.NamedTuple"}
PARAMETER_KINDS = {
    griffe.ParameterKind.positional_only: inspect.Parameter.POSITIONAL_ONLY,
    griffe.ParameterKind.positional_or_keyword: inspect.Parameter.POSITIONAL_OR_KEYWORD,
    griffe.ParameterKind.var_positional: inspect.Parameter.VAR_POSITIONAL,
    griffe.ParameterKind.keyword_only: inspect.Parameter.KEYWORD_ONLY,
    griffe.ParameterKind.var_keyword: inspect.Parameter.VAR_KEYWORD,
}
# No call names these two parameters, so every function shows the same names for them.
VARIADIC_NAMES = {
    griffe.ParameterKind.var_positional: "args",
    griffe.ParameterKind.var_keyword: "kwargs",
}


def _is_private(path: str) -> bool:
    return any(part.startswith("_") for part in path.split("."))


def _is_test_module(name: str) -> bool:
    return name in {"tests", "conftest"} or name.endswith("_test")


def _signature(function: griffe.Function, *, bound: bool) -> str:
    """The parameters as a call sees them: without ``self``, and ``=...`` for any default."""
    parameters = [
        inspect.Parameter(
            VARIADIC_NAMES.get(parameter.kind, parameter.name),
            PARAMETER_KINDS[parameter.kind],
            default=inspect.Parameter.empty
            if parameter.required or parameter.kind in VARIADIC_NAMES
            else ...,
        )
        for parameter in function.parameters
        if parameter.kind is not None
    ]
    return str(inspect.Signature(parameters[bound:])).replace("=Ellipsis", "=...")


def _is_required(field: griffe.Attribute) -> bool:
    """Whether a field has no default, so that a call of its class must pass it."""
    if field.annotation is None:
        return False
    if not (isinstance(field.value, griffe.ExprCall) and str(field.value.function) == "Field"):
        return field.value is None
    defaults = [
        str(argument.value if isinstance(argument, griffe.ExprKeyword) else argument)
        for argument in field.value.arguments
        if not isinstance(argument, griffe.ExprKeyword)
        or argument.name in {"default", "default_factory"}
    ]
    return defaults in ([], ["..."])


class _Surface:
    """The public items of the packages in one directory."""

    def __init__(self, packages: Path) -> None:
        loader = griffe.GriffeLoader(
            search_paths=[packages / name.replace("_", "-") for name in PACKAGES],
            allow_inspection=False,
        )
        for name in PACKAGES:
            loader.load(name, try_relative_path=False)
        self._modules = loader.modules_collection

    def lines(self, package: str) -> list[str]:
        """The sorted lines of one package."""
        return sorted(self._module_lines(self._modules[package]))

    def _module_lines(self, module: griffe.Module) -> Iterator[str]:
        yield f"{module.path} module"
        for name in module.exports or ():
            yield f"{module.path}:{name} export"
        for name, member in module.members.items():
            if member.is_alias or name.startswith("_") or not member.runtime:
                continue
            if isinstance(member, griffe.Module):
                if not _is_test_module(name):
                    yield from self._module_lines(member)
            else:
                yield from self._item_lines(f"{module.path}:{name}", member)

    def _item_lines(self, path: str, item: griffe.Object | griffe.Alias) -> Iterator[str]:
        if isinstance(item, griffe.Class):
            yield from self._class_lines(path, item)
        elif isinstance(item, griffe.Function):
            bound = isinstance(item.parent, griffe.Class) and "staticmethod" not in item.labels
            kinds = [
                label for label in ("async", "classmethod", "staticmethod") if label in item.labels
            ]
            yield f"{path} {' '.join([*kinds, 'function'])} {_signature(item, bound=bound)}"
        else:
            yield f"{path} {item.kind.value}"

    def _class_lines(self, path: str, class_: griffe.Class) -> Iterator[str]:
        bases, members = self._public_shape(class_)
        yield f"{path} class ({', '.join(bases)})"
        has_fields = self._has_fields(class_)
        for name, member in members.items():
            special = name.startswith("__") and name.endswith("__") and member.is_function
            if member.is_alias or (name.startswith("_") and not special):
                continue
            for line in self._item_lines(f"{path}.{name}", member):
                required = (
                    has_fields and isinstance(member, griffe.Attribute) and _is_required(member)
                )
                yield f"{line} required" if required else line

    def _public_shape(
        self, class_: griffe.Class
    ) -> tuple[list[str], dict[str, griffe.Object | griffe.Alias]]:
        """The class's bases and members, with each private base replaced by its own."""
        bases: list[str] = []
        members = dict(class_.members)
        for base in class_.bases:
            bound_to = class_.module.members.get(str(base))
            if bound_to is not None and not bound_to.runtime:
                continue  # imported under TYPE_CHECKING: the class has another base when it runs
            found = self._find(base)
            if isinstance(found, griffe.Class) and _is_private(found.path):
                inherited_bases, inherited = self._public_shape(found)
                bases += inherited_bases
                members = inherited | members
            else:
                bases.append(found if isinstance(found, str) else found.path)
        return [base for base in bases if base not in PLAIN_BASES], members

    def _has_fields(self, class_: griffe.Class) -> bool:
        found = [self._find(base) for base in class_.bases]
        return any(
            self._has_fields(base) if isinstance(base, griffe.Class) else base in FIELD_BASES
            for base in found
        )

    def _find(self, base: griffe.Expr | str) -> griffe.Class | str:
        """The class a base names, or its import path when another package defines it."""
        path = base if isinstance(base, str) else base.canonical_path
        try:
            found = self._modules.get_member(path)
            target = found.final_target if isinstance(found, griffe.Alias) else found
        except KeyError, griffe.AliasResolutionError:
            return path
        return target if isinstance(target, griffe.Class) else path


def snapshots(packages: Path) -> dict[str, str]:
    """Each snapshot file's name and what it must hold for the packages in this directory."""
    surface = _Surface(packages)
    return {
        f"{name}.txt": "".join(f"{line}\n" for line in surface.lines(name)) for name in PACKAGES
    }


def out_of_date(packages: Path, directory: Path) -> str:
    """The lines that differ between the snapshot files and the packages; empty when none do."""
    changes: list[str] = []
    for name, text in snapshots(packages).items():
        file = directory / name
        old = file.read_text(encoding="utf-8") if file.exists() else ""
        changes += difflib.unified_diff(
            old.splitlines(), text.splitlines(), f"api-snapshots/{name}", "the code", "", "", 0, ""
        )
    return "\n".join(changes)


def main(argv: list[str] | None = None) -> None:
    """Print the snapshots, or write them."""
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("packages", nargs="?", type=Path, default=REPO_ROOT / "packages")
    parser.add_argument("--write", action="store_true", help="write the files in api-snapshots/")
    arguments = parser.parse_args(argv)
    for name, text in snapshots(arguments.packages).items():
        if arguments.write:
            SNAPSHOTS.mkdir(exist_ok=True)
            (SNAPSHOTS / name).write_text(text, encoding="utf-8")
        else:
            sys.stdout.write(text)


if __name__ == "__main__":
    main()
