"""Regression tests for credential redaction in repr/str of credential-bearing models.

They follow up #901 / #902.

OPAL logs via loguru. Credentials leaked because log statements interpolated
whole models (e.g. ``logger.info("... {entry}", entry=entry)``) or relied on
loguru's ``serialize=True`` sink, which dumps ``record["extra"]`` as JSON and
falls back to ``str()`` for non-JSON objects. ``RedactedReprMixin`` masks the
secret-bearing fields at the model layer so every current and future log site is
protected at once - while leaving ``.model_dump()`` / ``.model_dump_json()`` (the wire format)
untouched.
"""

from typing import TYPE_CHECKING, Never

import pytest
from loguru import logger
from opal_common.config import opal_common_config
from opal_common.fetcher.events import FetchEvent
from opal_common.fetcher.providers.fastapi_rpc_fetch_provider import (
    FastApiRpcFetchConfig,
)
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig
from opal_common.git_utils import env
from opal_common.http_utils import redact_url, redact_url_in_text
from opal_common.schemas.data import DataSourceEntry, DataUpdate
from opal_common.tests.redaction_fixtures import without_log_patcher

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from pydantic import BaseModel

SECRET_TOKEN = "Bearer super-secret-token-must-not-leak"


@pytest.fixture(autouse=True)
def _no_global_log_patcher() -> Iterator[None]:
    """The sinks below must see the models' own rendering.

    Not what the patcher an earlier ``configure_logs()`` installed makes of it.
    """
    with without_log_patcher():
        yield


def _models() -> dict[str, BaseModel]:
    """One instance of each credential-bearing model, all carrying SECRET_TOKEN."""
    return {
        "HttpFetcherConfig": HttpFetcherConfig(
            headers={"Authorization": SECRET_TOKEN}, data={"payload": SECRET_TOKEN}
        ),
        "DataSourceEntry": DataSourceEntry(
            url="http://data.example.com",
            save_method="PUT",
            config={"headers": {"Authorization": SECRET_TOKEN}},
            data={"payload": SECRET_TOKEN},
        ),
        "FetchEvent": FetchEvent(
            fetcher="HttpFetchProvider",
            url="http://data.example.com",
            config={"headers": {"Authorization": SECRET_TOKEN}},
        ),
        # rpc_arguments is a secret-bearing field on a different FetcherConfig
        # subclass; it must be redacted too (regression for a missed subclass).
        "FastApiRpcFetchConfig": FastApiRpcFetchConfig(
            rpc_method_name="publish",
            rpc_arguments={"token": SECRET_TOKEN},
        ),
    }


@pytest.mark.parametrize(("name", "model"), list(_models().items()))
def test_repr_and_str_redact_secrets(name: str, model: BaseModel) -> None:
    """Repr() / str() (used by f-strings and ``"{}".format``) must never expose the secret.

    They must also show it was redacted.
    """
    assert SECRET_TOKEN not in repr(model), f"secret leaked in repr({name})"
    assert SECRET_TOKEN not in str(model), f"secret leaked in str({name})"
    assert SECRET_TOKEN not in f"{model}", f"secret leaked in f-string of {name}"
    assert "<redacted>" in repr(model), f"{name} did not redact anything"


def test_wire_serialization_is_not_redacted() -> None:
    """Redaction is only for human/log rendering.

    ``.model_dump()`` (the transport format) must still carry the real values so
    fetching keeps working.
    """
    cfg = HttpFetcherConfig(headers={"Authorization": SECRET_TOKEN})
    entry = DataSourceEntry(
        url="http://data.example.com",
        save_method="PUT",
        config={"headers": {"Authorization": SECRET_TOKEN}},
    )
    assert cfg.model_dump()["headers"]["Authorization"] == SECRET_TOKEN
    assert entry.model_dump()["config"]["headers"]["Authorization"] == SECRET_TOKEN


def test_nested_container_models_redact_transitively() -> None:
    """The objects actually published on the wire are containers like ``DataUpdate``.

    Those containers hold ``DataSourceEntry`` objects. They carry no mixin
    themselves but must still redact via nested repr.
    """
    update = DataUpdate(
        reason="test",
        entries=[
            DataSourceEntry(
                url="http://data.example.com",
                save_method="PUT",
                config={"headers": {"Authorization": SECRET_TOKEN}},
                data={"payload": SECRET_TOKEN},
            )
        ],
    )
    assert SECRET_TOKEN not in repr(update)
    assert SECRET_TOKEN not in str(update)
    assert SECRET_TOKEN not in f"{update}"
    # wire format still carries the real value
    assert update.model_dump()["entries"][0]["config"]["headers"]["Authorization"] == (SECRET_TOKEN)


def test_loguru_serialize_does_not_leak() -> None:
    """The actual #901 scenario: a sink with ``serialize=True`` dumps the full record as JSON.

    The record it dumps includes ``extra``. Interpolating or binding any of
    these models must not put the secret on the wire.
    """
    captured: list[str] = []
    sink_id = logger.add(
        lambda message: captured.append(str(message)),
        level="DEBUG",
        serialize=True,
    )
    try:
        for model in _models().values():
            logger.info("logging model {model}", model=model)
            logger.bind(bound=model).info("bound model")
    finally:
        logger.remove(sink_id)

    combined = "\n".join(captured)
    assert SECRET_TOKEN not in combined, "secret leaked through loguru serialize=True"


def test_loguru_diagnose_does_not_leak_model_value() -> None:
    """With ``diagnose=True`` loguru renders local variable *values* in tracebacks.

    That is the #901-class vector. The model's own value must render redacted.
    """
    captured: list[str] = []
    sink_id = logger.add(
        lambda message: captured.append(str(message)),
        level="DEBUG",
        backtrace=True,
        diagnose=True,
    )
    try:
        entry = _models()["DataSourceEntry"]
        try:
            # The raising line must *reference* ``entry`` (the whole model) so
            # loguru's diagnose renders its repr in the traceback - otherwise the
            # test is a tautology (an unprotected model would pass too). We must
            # NOT reach into a credential field here (e.g. ``entry.config[...]``):
            # diagnose evaluates that sub-expression and renders the raw dict,
            # which the model-layer mixin documents it cannot protect. Rendering
            # ``entry`` exercises exactly what the mixin defends.
            _raise_value_error(entry)
        except ValueError:
            logger.exception("failed while handling entry")
    finally:
        logger.remove(sink_id)

    combined = "\n".join(captured)
    assert SECRET_TOKEN not in combined, "secret leaked through loguru diagnose=True"


def _raise_value_error(value: object) -> Never:
    raise ValueError(value)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        # userinfo (user:password) is stripped
        ("https://user:tok@host/path", "https://***@host/path"),
        (
            "https://x-access-token:tok@github.com/o/r.git",
            "https://***@github.com/o/r.git",
        ),
        # username-only userinfo is still stripped (the user can be a token)
        ("ssh://gittok@host/repo.git", "ssh://***@host/repo.git"),
        # IPv6 literal must keep its brackets and stay a valid URL
        ("https://u:p@[::1]:8443/x", "https://***@[::1]:8443/x"),
        # sensitive query params are masked, non-sensitive kept
        (
            "https://host/p?token=secret&page=2",
            "https://host/p?token=***&page=2",
        ),
        ("https://host/p?access_token=secret", "https://host/p?access_token=***"),
        # sensitive params in the *fragment* are masked too
        ("https://host/p#access_token=secret", "https://host/p#access_token=***"),
        # non-sensitive params keep their exact original encoding (no urlencode
        # round-trip normalizing "%20" -> "+")
        (
            "https://host/p?name=John%20Doe&token=secret",
            "https://host/p?name=John%20Doe&token=***",
        ),
        # nothing sensitive -> returned byte-for-byte unchanged
        ("https://host:8443/p?q=1#frag", "https://host:8443/p?q=1#frag"),
        ("http://plain.example.com/data/", "http://plain.example.com/data/"),
        # GitLab's private_token query param
        (
            "https://gl.example/o/r.git?private_token=glpat-S3CR3T",
            "https://gl.example/o/r.git?private_token=***",
        ),
        # scp-style git url with a password: the whole userinfo goes, a password
        # holding @ or : included
        ("git:pw-S3CR3T@github.com:org/repo.git", "***@github.com:org/repo.git"),
        ("git:p@ss-S3CR3T@10.0.0.5:org/repo.git", "***@10.0.0.5:org/repo.git"),
        ("git:p:w-S3CR3T@[::1]:org/repo.git", "***@[::1]:org/repo.git"),
        (
            "git:pw-S3CR3T@github.com:org/repo.git?private_token=glpat-S3CR3T",
            "***@github.com:org/repo.git?private_token=***",
        ),
        # scp-style git url has no parseable userinfo and no password -> untouched
        ("git@github.com:org/repo.git", "git@github.com:org/repo.git"),
        ("/srv/git/org/repo.git", "/srv/git/org/repo.git"),
        ("ssh://git@host:2222/r.git", "ssh://***@host:2222/r.git"),
        ("", ""),
    ],
)
def test_redact_url(url: str, expected: str) -> None:
    # expected values never contain a secret, so equality fully validates
    assert redact_url(url) == expected


def test_redact_url_in_text_masks_query_token_with_userinfo() -> None:
    """When a known URL carries *both* userinfo and a sensitive query param.

    The query token must still be masked (regression: the userinfo regex used
    to run first and destroy the verbatim URL before the query scrub could
    match).
    """
    url = "https://user:SECRETTOK@host/path?token=SECRETTOK2"
    text = "fatal: could not read from '" + url + "'"
    scrubbed = redact_url_in_text(text, url)
    assert "SECRETTOK" not in scrubbed
    assert "SECRETTOK2" not in scrubbed
    assert "https://***@host/path?token=***" in scrubbed


def test_redact_url_in_text_scrubs_creds_not_in_known_url() -> None:
    """The regex scrub must catch a credentialed URL even when it differs from the URL we passed.

    For example, git injected creds / normalized the string.
    """
    # self.url has no creds, but git prints a credentialed variant
    text = "fatal: could not read from 'https://x-access-token:LEAKED@github.com/o/r.git/'"
    scrubbed = redact_url_in_text(text, "https://github.com/o/r.git")
    assert "LEAKED" not in scrubbed
    assert "https://***@github.com/o/r.git/" in scrubbed


def test_git_ssh_env_gates_verbose_tracing_on_log_diagnose(tmp_path: Path) -> None:
    """On SSH clones GIT_TRACE/GIT_CURL_VERBOSE add verbose protocol/host disclosure to logs.

    They must only be set when LOG_DIAGNOSE is explicitly enabled.
    """
    ssh_url = "git@github.com:org/repo.git"
    original_diagnose = opal_common_config.LOG_DIAGNOSE
    original_key_file = opal_common_config.GIT_SSH_KEY_FILE
    # point the pem-file writer at a throwaway path so we never touch a real key
    opal_common_config.GIT_SSH_KEY_FILE = str(tmp_path / "id_test")
    try:
        opal_common_config.LOG_DIAGNOSE = False
        off = env.provide_git_ssh_environment(ssh_url, "DUMMY_KEY")
        assert "GIT_TRACE" not in off
        assert "GIT_CURL_VERBOSE" not in off
        assert "GIT_SSH_COMMAND" in off

        opal_common_config.LOG_DIAGNOSE = True
        on = env.provide_git_ssh_environment(ssh_url, "DUMMY_KEY")
        assert on.get("GIT_TRACE") == "1"
        assert on.get("GIT_CURL_VERBOSE") == "1"
    finally:
        opal_common_config.LOG_DIAGNOSE = original_diagnose
        opal_common_config.GIT_SSH_KEY_FILE = original_key_file
