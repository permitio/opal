from opal_client.client import OpalClient
from opal_common.start_refusal import exit_refused

try:
    client = OpalClient()
except ValueError as error:
    exit_refused(error)
# expose app for Uvicorn
app = client.app
