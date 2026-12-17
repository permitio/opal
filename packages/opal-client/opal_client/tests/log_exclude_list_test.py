"""Loading the client's settings leaves the log module exclude list naming modules that exist.

That holds whatever the inline OPA log format.

With OPAL_INLINE_OPA_LOG_FORMAT=none the engine logger writes nothing, so
nothing has to be excluded for it.
"""

import importlib.util

import pytest
from opal_client.config import EngineLogFormat, OpalClientConfig
from opal_common.config import opal_common_config


def _exists(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except ModuleNotFoundError:
        return False


@pytest.mark.parametrize("log_format", list(EngineLogFormat))
def test_exclude_list_names_only_modules_that_exist(
    monkeypatch: pytest.MonkeyPatch, log_format: EngineLogFormat
) -> None:
    monkeypatch.setattr(
        opal_common_config,
        "LOG_MODULE_EXCLUDE_LIST",
        list(opal_common_config.LOG_MODULE_EXCLUDE_LIST),
    )
    monkeypatch.setenv("OPAL_INLINE_OPA_LOG_FORMAT", log_format.value)

    OpalClientConfig(prefix="OPAL_")

    missing = [name for name in opal_common_config.LOG_MODULE_EXCLUDE_LIST if not _exists(name)]
    assert missing == []
