import pytest
from opal_client.config import opal_client_config
from opal_common.confi import Confi
from opal_common.config import opal_common_config
from opal_server.config import opal_server_config


@pytest.mark.parametrize(
    "config",
    [opal_common_config, opal_client_config, opal_server_config],
    ids=["opal_common", "opal_client", "opal_server"],
)
def test_every_setting_has_a_description(config: Confi) -> None:
    for name, entry in config.entries.items():
        assert entry.description is not None, f"{name} is missing a description"
