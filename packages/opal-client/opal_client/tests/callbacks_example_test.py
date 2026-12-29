"""The callback settings that the example compose file shows are ones the client reads."""

import json
import re
from pathlib import Path

import pytest
from opal_client.config import OpalClientConfig

COMPOSE_FILE = Path(__file__).parents[4] / "docker" / "docker-compose-with-callbacks.yml"
SETTING = re.compile(r"- (OPAL_DEFAULT_UPDATE_CALLBACKS)=(.*)")


def test_the_example_callback_settings_are_read(monkeypatch: pytest.MonkeyPatch) -> None:
    examples = SETTING.findall(COMPOSE_FILE.read_text())

    read = []
    for name, value in examples:
        monkeypatch.setenv(name, value)
        config = OpalClientConfig(prefix="OPAL_")
        read.append(config.DEFAULT_UPDATE_CALLBACKS.model_dump(mode="json", exclude_unset=True))

    assert len(examples) == 2
    assert read == [json.loads(value) for _, value in examples]
