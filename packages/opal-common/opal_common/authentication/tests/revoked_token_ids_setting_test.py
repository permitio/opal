"""How ``OPAL_AUTH_REVOKED_TOKEN_IDS`` is written, for the server and the client.

The setting takes comma-separated ids or a JSON list of strings.
Anything else (ids separated by spaces or semicolons, a JSON list that
does not parse, quotes or brackets left in an id) is refused, with an
ERROR naming the setting and not the ids, so that a value read wrongly
cannot revoke nothing without a word.
"""

import pytest
from opal_common.authentication.revoked_token_ids import (
    parse_revoked_token_ids,
    read_revoked_token_ids,
)
from opal_common.tests.log_capture import capture_records


@pytest.mark.parametrize(
    ("written", "ids"),
    [
        ("", []),
        ("[]", []),
        ("a1", ["a1"]),
        ("a1, b2", ["a1", "b2"]),
        (" a1 ,b2, ", ["a1", "b2"]),
        ('["a1"]', ["a1"]),
        ('["a1", "b2"]', ["a1", "b2"]),
        (' [ "a1" ] ', ["a1"]),
    ],
)
def test_a_comma_separated_or_json_list_is_read(written: str, ids: list[str]) -> None:
    assert parse_revoked_token_ids(written) == ids


@pytest.mark.parametrize(
    "written",
    [
        "a1;b2",
        "a1 b2",
        "[a1]",
        '["a1"',
        '["a1", 2]',
        '{"a1": 1}',
        '"a1"',
        '["a 1"]',
        "a1, 'b2'",
        '[""]',
    ],
)
def test_anything_else_is_refused(written: str) -> None:
    with pytest.raises(ValueError, match="OPAL_AUTH_REVOKED_TOKEN_IDS"):
        parse_revoked_token_ids(written)


@pytest.mark.parametrize("written", ["abc123;def456", "abc123 def456", '["abc123"'])
def test_reading_a_value_that_cannot_be_parsed_logs_an_error_without_the_ids(
    written: str,
) -> None:
    with (
        capture_records() as logs,
        pytest.raises(ValueError, match="OPAL_AUTH_REVOKED_TOKEN_IDS"),
    ):
        read_revoked_token_ids(written)
    [line] = [r for r in logs.emitted if r["level"].name == "ERROR"]
    assert "OPAL_AUTH_REVOKED_TOKEN_IDS" in line["message"]
    assert "abc123" not in line["message"]


def test_reading_says_how_many_ids_are_revoked_without_them() -> None:
    with capture_records() as logs:
        assert read_revoked_token_ids('["a1", "b2"]') == ["a1", "b2"]
    [line] = [r for r in logs.emitted if "revoked" in r["message"]]
    assert line["level"].name == "INFO"
    assert "2 token ids" in line["message"]
    assert "a1" not in line["message"]


def test_reading_an_empty_list_logs_nothing() -> None:
    with capture_records() as logs:
        assert read_revoked_token_ids("[]") == []
    assert not [r for r in logs.emitted if "revoked" in r["message"]]
