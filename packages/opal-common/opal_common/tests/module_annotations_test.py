"""Every opal_common module imports, and the annotations of its functions and classes evaluate.

Python 3.14 evaluates annotations only when something reads them (typing,
pydantic, FastAPI, inspect), so an annotation naming an attribute Python
removed imports cleanly and fails later, in whoever reads it first.
"""

import importlib
import inspect
import pkgutil
from typing import TYPE_CHECKING

import opal_common

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import ModuleType


def _modules() -> Iterator[ModuleType]:
    for info in pkgutil.walk_packages(opal_common.__path__, "opal_common."):
        if ".tests" not in info.name:
            yield importlib.import_module(info.name)


def test_every_function_and_class_annotation_evaluates() -> None:
    failures: list[str] = []
    for module in _modules():
        for name, obj in vars(module).items():
            defined_here = getattr(obj, "__module__", None) == module.__name__
            if defined_here and (inspect.isfunction(obj) or inspect.isclass(obj)):
                try:
                    inspect.get_annotations(obj)
                except Exception as error:  # noqa: BLE001  # every failure is collected and reported
                    failures.append(f"{module.__name__}.{name}: {error!r}")

    assert not failures, "\n".join(failures)
