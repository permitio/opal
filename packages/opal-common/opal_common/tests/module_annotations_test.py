"""Every opal_common module imports, and the annotations of its functions and classes evaluate.

So do those of the methods of the classes that outside packages subclass.

Python 3.14 evaluates annotations only when something reads them (typing,
pydantic, FastAPI, inspect), so an annotation naming an attribute Python
removed imports cleanly and fails later, in whoever reads it first.
"""

import importlib
import inspect
import pkgutil
from collections.abc import Iterator
from types import FunctionType, ModuleType

import opal_common
import pytest
from opal_client.policy_store.base_policy_store_client import (
    AbstractPolicyStore,
    BasePolicyStoreClient,
)
from opal_common.confi import Confi, ConfiDelay
from opal_common.fetcher.fetch_provider import BaseFetchProvider
from opal_common.fetcher.providers.http_fetch_provider import HttpFetchProvider
from opal_common.logging_utils.filter import ModuleFilter
from opal_common.logging_utils.formatter import Formatter
from opal_common.logging_utils.scrubbing import CredentialScrubbingFileSink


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


def _functions_of(cls: type) -> Iterator[FunctionType]:
    """The functions behind the methods and the properties that ``cls`` itself defines."""
    for member in vars(cls).values():
        function = member.fget if isinstance(member, property) else inspect.unwrap(member)
        if isinstance(function, FunctionType):
            yield function


@pytest.mark.parametrize(
    "cls",
    [
        AbstractPolicyStore,
        BaseFetchProvider,
        BasePolicyStoreClient,
        Confi,
        ConfiDelay,
        CredentialScrubbingFileSink,
        Formatter,
        HttpFetchProvider,
        ModuleFilter,
    ],
)
def test_the_signature_of_every_method_evaluates(cls: type) -> None:
    """A documentation generator or a dependency injector reads them, of a subclass too."""
    failures: list[str] = []
    for function in _functions_of(cls):
        try:
            inspect.signature(function)
        except Exception as error:  # noqa: BLE001  # every failure is collected and reported
            failures.append(f"{function.__qualname__}: {error!r}")

    assert not failures, "\n".join(failures)
