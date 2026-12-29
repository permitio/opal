from opal_common.confi.confi import UnreadableSettingError
from opal_common.start_refusal import exit_refused

try:
    # Imported here: the client's modules read its settings when imported.
    from opal_client.client import OpalClient

    client = OpalClient()
except (UnreadableSettingError, ValueError) as error:
    exit_refused(error)
# expose app for Uvicorn
app = client.app
