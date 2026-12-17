from typing import Any

from opal_common.confi.confi import UnreadableSettingError
from opal_common.start_refusal import exit_refused


def create_app(*args: Any, **kwargs: Any):
    from opal_server.server import OpalServer

    server = OpalServer(*args, **kwargs)
    return server.app


try:
    app = create_app()
except (UnreadableSettingError, ValueError) as error:
    exit_refused(error)
