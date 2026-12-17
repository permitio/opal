"""Credential values are masked in the command line logged for the inline
engine, and left out of its options' validation errors.
"""

import pytest
from opal_client.engine.options import CedarServerOptions, OpaServerOptions
from opal_client.engine.runner import redact_engine_arguments
from pydantic import ValidationError

FAKE_KEY = "FAKE-KEY-123"


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (["-a", FAKE_KEY, "--addr", "0.0.0.0"], ["-a", "***", "--addr", "0.0.0.0"]),
        (["--authentication", FAKE_KEY], ["--authentication", "***"]),
        (
            ["--api-token", FAKE_KEY, "--port", "1"],
            ["--api-token", "***", "--port", "1"],
        ),
        (["--db-password=" + FAKE_KEY], ["--db-password=***"]),
        (["-a"], ["-a"]),
        # OPA's flags: a scheme name, a key *path* and file arguments stay readable
        (
            [
                "run",
                "--authentication=token",
                "--tls-private-key-file=/k.pem",
                "p.rego",
            ],
            [
                "run",
                "--authentication=token",
                "--tls-private-key-file=/k.pem",
                "p.rego",
            ],
        ),
    ],
)
def test_redact_engine_arguments(arguments, expected) -> None:
    assert redact_engine_arguments(arguments) == expected


@pytest.mark.parametrize(
    ("model", "payload"),
    [
        (
            CedarServerOptions,
            {"authentication": "token", "authentication_token": [FAKE_KEY]},
        ),
        (CedarServerOptions, {"authentication": FAKE_KEY}),
        (OpaServerOptions, {"log_level": FAKE_KEY}),
    ],
)
def test_engine_options_validation_error_omits_the_input(model, payload) -> None:
    with pytest.raises(ValidationError) as exc_info:
        model.model_validate(payload)
    assert FAKE_KEY in str(exc_info.value.errors(include_url=False))

    assert FAKE_KEY not in str(exc_info.value)
