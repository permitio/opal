from typing import TYPE_CHECKING, Any

from opal_common.confi.confi import UnreadableSettingError
from opal_common.start_refusal import exit_refused

if TYPE_CHECKING:
    from fastapi import FastAPI

# Importing the server reads settings, so a setting it cannot read ends the process here too.
try:
    from opal_server.server import OpalServer
except (UnreadableSettingError, ValueError) as error:
    exit_refused(error)


def create_app(**kwargs: Any) -> FastAPI:
    """Create an OPAL server and return its FastAPI app.

    Args:
        **kwargs: Arguments for ``OpalServer``, which takes them by name only.

    Returns:
        The server's FastAPI app.
    """
    server = OpalServer(**kwargs)
    return server.app


try:
    app = create_app()
except (UnreadableSettingError, ValueError) as error:
    exit_refused(error)
