"""POST /data/callback_report takes the token an opal-client has.

opal-client's built-in default callback reports there with
``OPAL_CLIENT_TOKEN``: a client token, with an ``allowed_scopes`` claim for a
scoped client. With authentication on, a report without a token is refused.
"""

import pytest
from opal_common.schemas.data import DataUpdateReport
from opal_server.config import opal_server_config
from opal_server.tests.data_config_scoped_token_test import CONFIG, _client, _token

REPORT = DataUpdateReport(update_id="u1", reports=[]).model_dump(mode="json")


@pytest.mark.parametrize(
    "claims",
    [
        {"peer_type": "client"},
        {"peer_type": "client", "allowed_scopes": ["tenant-a"]},
    ],
    ids=["client", "scoped client"],
)
def test_a_clients_report_is_taken(claims: dict[str, object]) -> None:
    response = _client(CONFIG).post(
        opal_server_config.DATA_CALLBACK_DEFAULT_ROUTE,
        json=REPORT,
        headers={"Authorization": f"Bearer {_token(**claims)}"},
    )

    assert response.status_code == 200


def test_a_report_without_a_token_is_refused() -> None:
    response = _client(CONFIG).post(opal_server_config.DATA_CALLBACK_DEFAULT_ROUTE, json=REPORT)

    assert response.status_code == 401
