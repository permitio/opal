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


@pytest.mark.parametrize(
    "config", [opal_client_config, opal_server_config], ids=["opal_client", "opal_server"]
)
def test_no_setting_is_a_second_copy_of_a_common_one(config: Confi) -> None:
    """OPAL reads one of the two, so code that sets the other changes nothing.

    Mutation: with ALLOWED_ORIGINS in OpalServerConfig too, the CORS
    middleware still reads OpalCommonConfig's.
    """
    common = {name for name in dir(opal_common_config) if name.isupper()}

    assert {name for name in dir(config) if name.isupper()} & common == set()
