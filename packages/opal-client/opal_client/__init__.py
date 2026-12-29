"""opal-client.

Importing the package reads no setting: ``opal_client.main`` imports it before
it can stop on a setting the client cannot read. ``OpalClient`` is imported
from ``opal_client.client``, which reads the client's settings, when the name
is first read.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from opal_client.client import OpalClient

__all__ = ["OpalClient"]


def __getattr__(name: str) -> type[OpalClient]:
    if name == "OpalClient":
        from opal_client.client import OpalClient  # noqa: PLC0415  # lazy: it reads the settings

        return OpalClient
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)
