import pytest
from opal_client.engine.options import (
    AuthenticationScheme,
    AuthorizationScheme,
    LogLevel,
    OpaServerOptions,
)


@pytest.mark.parametrize(
    "options",
    [
        # the default production path - INLINE_OPA_CONFIG resolves to
        # OpaServerOptions.model_validate({}), so every option is a default
        OpaServerOptions.model_validate({}),
        OpaServerOptions(),
        OpaServerOptions(log_level="debug"),
        OpaServerOptions(log_level=LogLevel.debug),
        OpaServerOptions(authentication=AuthenticationScheme.token),
        OpaServerOptions(authorization=AuthorizationScheme.basic),
    ],
)
def test_opa_cli_options_are_all_exactly_str(options: OpaServerOptions) -> None:
    """Every value handed to the OPA cli must be exactly ``str``.

    ``runner.py`` builds argv with ``f"{k}={v}"``, so an enum member surviving
    the dump renders as ``LogLevel.info`` and OPA rejects the flag at parse
    time.

    Note this asserts ``type(value) is str`` rather than ``isinstance``: these
    enums are ``str`` mixins, so ``isinstance(LogLevel.info, str)`` is True and
    an ``isinstance`` check would pass on exactly the broken value. Guards the
    whole class of regression, not just the fields set above.
    """
    for key, value in options.get_cli_options_dict().items():
        assert type(value) is str, f"{key} is {type(value).__name__}, not str"


def test_opa_cli_argv_for_all_defaults() -> None:
    """The default production path: ``OpaServerOptions.model_validate({})``."""
    options = OpaServerOptions.model_validate({})

    argv = [f"{k}={v}" for k, v in options.get_cli_options_dict().items()]

    assert argv == [
        "--addr=127.0.0.1:8181",
        "--authentication=off",
        "--authorization=off",
        "--log-level=info",
    ]


def test_opa_cli_explicit_value_does_not_leak_other_defaults() -> None:
    """Setting one option must not leave the untouched ones as enum members."""
    options = OpaServerOptions(log_level=LogLevel.debug)

    argv = [f"{k}={v}" for k, v in options.get_cli_options_dict().items()]

    assert argv == [
        "--addr=127.0.0.1:8181",
        "--authentication=off",
        "--authorization=off",
        "--log-level=debug",
    ]
