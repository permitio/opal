"""Credentials that log masking used to miss.

They are signed-URL and OAuth parameters, names for a passphrase, a private key
or an SSH key, passwords holding ``/``, ``?`` or ``#``, credential-named keys in
dict reprs, and loguru's report of a failing sink.
"""

import ast
import itertools
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any, Never

import pytest
from loguru import logger
from opal_common.http_utils import redact_sensitive_text, redact_url
from opal_common.logging_utils import scrubbing

SECRET = "FAKE-SECRET-123"

PASSPHRASE_AND_KEY_NAMES = [
    "passphrase",
    "key_passphrase",
    "PASSPHRASE",
    "private_key",
    "PRIVATE-KEY",
    "ssh_key",
    "deploy-ssh-key",
]

SENSITIVE_PARAMS = [
    "X-Amz-Signature",
    "X-Amz-Credential",
    "X-Amz-Security-Token",
    "X-Goog-Signature",
    "X-Goog-Credential",
    "client_secret",
    "refresh_token",
    "id_token",
    "access_token",
    "ACCESS_TOKEN",
    "access%5Ftoken",
    "db_password",
    "sas_signature",
    "token",
    "key",
    "apikey",
    "api_key",
    "sig",
    "auth",
    "jwt",
    "passwd",
    "pwd",
    "credentials",
    "authorization",
    "Authorization",
    *PASSPHRASE_AND_KEY_NAMES,
]


@pytest.mark.parametrize("name", SENSITIVE_PARAMS)
def test_a_credential_named_query_parameter_is_masked_in_a_url(name: str) -> None:
    url = f"https://bucket.example.com/b.tar.gz?X-Amz-Date=20260101T000000Z&{name}={SECRET}&page=2"

    redacted = redact_url(url)

    assert SECRET not in redacted
    assert redacted == (
        f"https://bucket.example.com/b.tar.gz?X-Amz-Date=20260101T000000Z&{name}=***&page=2"
    )


@pytest.mark.parametrize("name", SENSITIVE_PARAMS)
def test_a_credential_named_query_parameter_is_masked_in_text(name: str) -> None:
    text = f"GET https://h/p?{name}={SECRET}&X-Amz-Expires=300 failed: 403"

    assert redact_sensitive_text(text) == (
        f"GET https://h/p?{name}=***&X-Amz-Expires=300 failed: 403"
    )


@pytest.mark.parametrize(
    "name",
    [
        "page",
        "X-Amz-Date",
        "X-Amz-Expires",
        "monkey",
        "tokens_count",
        "keyword",
        "author",
        "public_key",
        "keys",
        "passphrase_hint",
    ],
)
def test_other_parameters_are_kept(name: str) -> None:
    url = f"https://h/p?{name}=value"

    assert redact_url(url) == url
    assert redact_sensitive_text(f"see {url}") == f"see {url}"


@pytest.mark.parametrize("password", ["pa/ss", "pa?ss", "pa#ss", "p@ss/w?rd#x", "a/b@c", "/"])
def test_a_password_with_url_delimiters_is_masked(password: str) -> None:
    url = f"https://user:{password}@git.example.com:8443/org/repo.git?ref=main"

    assert redact_url(url) == "https://***@git.example.com:8443/org/repo.git?ref=main"
    assert redact_sensitive_text(f"clone of {url} failed") == (
        "clone of https://***@git.example.com:8443/org/repo.git?ref=main failed"
    )


def test_an_at_sign_in_the_path_is_not_taken_for_userinfo() -> None:
    url = "https://registry.example.com/@scope/pkg"

    assert redact_url(url) == url
    assert redact_sensitive_text(f"fetching {url}") == f"fetching {url}"


def test_with_a_password_userinfo_runs_to_the_last_at_sign() -> None:
    """A password may hold ``@``: the last ``@`` before a host ends it.

    In a URL with an ``@`` in its path that takes the host too, rather than
    leave part of the password.
    """
    url = f"https://user:{SECRET}@registry.example.com/@scope/pkg"

    assert redact_url(url) == "https://***@scope/pkg"
    assert redact_sensitive_text(url) == "https://***@scope/pkg"


@pytest.mark.parametrize(
    "rendered",
    [
        "{'X-Amz-Security-Token': '%s', 'Content-Type': 'application/json'}",
        '{"client_secret": "%s", "client_id": "opal"}',
        "{'x-api-key': '%s'}",
        '{\\"refresh_token\\": \\"%s\\"}',
        "{'Private-Token': '%s'}",
    ],
)
def test_a_credential_named_key_in_a_dict_repr_or_json_is_masked(rendered: str) -> None:
    text = "fetch config: " + rendered % SECRET

    scrubbed = redact_sensitive_text(text)

    assert SECRET not in scrubbed
    assert "***" in scrubbed
    assert redact_sensitive_text(scrubbed) == scrubbed


# A quoted key is not percent-encoded, and the value of one named ``key`` is kept (see the tests
# below).
SENSITIVE_QUOTED_KEYS = [
    *(name for name in SENSITIVE_PARAMS if name not in {"access%5Ftoken", "key"}),
    "api-key",
    "password",
    "private_token",
    "secret",
    "signature",
    "x-api-key",
    "Proxy-Authorization",
    "Cookie",
    "Set-Cookie",
]


@pytest.mark.parametrize("name", SENSITIVE_QUOTED_KEYS)
def test_its_value_is_masked_in_a_dict_repr_and_in_json(name: str) -> None:
    as_repr = f"{{'{name}': '{SECRET}', 'user': 'git'}}"
    as_json = f'{{"{name}": "{SECRET}", "user": "git"}}'

    assert redact_sensitive_text(as_repr) == f"{{'{name}': '***', 'user': 'git'}}"
    assert redact_sensitive_text(as_json) == f'{{"{name}": "***", "user": "git"}}'


def test_a_decision_log_line_keeps_the_keys_of_its_user_and_resource() -> None:
    """``?key=`` in a URL is an API key, but ``"key"`` in data says which user or resource."""
    line = {
        "msg": "Decision Log",
        "input": {
            "user": {"key": "jane", "attributes": {"api_key": SECRET}},
            "action": "read",
            "resource": {"type": "doc", "key": "doc-12", "tenant": "acme"},
        },
        "result": {"allow": True},
    }

    # The last is a sink with serialize=True: the line is JSON in a JSON string.
    for text in (json.dumps(line), repr(line), json.dumps({"text": json.dumps(line)})):
        assert redact_sensitive_text(text) == text.replace(SECRET, "***")


@pytest.mark.parametrize("name", ["url", "key"])
def test_an_api_key_in_a_url_is_masked_in_json(name: str) -> None:
    text = f'{{"{name}": "https://api.example.com/v1/data?key={SECRET}&page=2"}}'

    assert redact_sensitive_text(text) == (
        f'{{"{name}": "https://api.example.com/v1/data?key=***&page=2"}}'
    )


@pytest.mark.parametrize("name", ["msg", "key"])
@pytest.mark.parametrize("levels", [1, 2, 3, 4])
def test_every_credential_of_json_in_a_json_string_is_masked(name: str, levels: int) -> None:
    """The first pair too, which follows the quote that opens the string."""
    text = json.dumps({"token": SECRET, "user": "git", "password": SECRET})
    for _ in range(levels):
        text = json.dumps({name: text, "client_secret": SECRET})

    assert redact_sensitive_text(text) == text.replace(SECRET, "***")


def test_every_credential_of_json_in_a_dict_repr_is_masked() -> None:
    body = json.dumps({"token": SECRET, "user": "git", "password": SECRET})
    text = repr({"body": body, "nested": json.dumps({"body": body})})

    assert redact_sensitive_text(text) == text.replace(SECRET, "***")


def test_json_that_is_a_credential_is_masked_in_json_in_a_dict_repr() -> None:
    credentials = json.dumps({"password": SECRET, "user": "git", "id": SECRET})
    text = repr({"body": json.dumps({"token": credentials, "user": "git"})})

    scrubbed = redact_sensitive_text(text)

    assert SECRET not in scrubbed
    assert scrubbed.endswith('"user": "git"}\'}')


@pytest.mark.parametrize("name", ["token", "Authorization", "Proxy-Authorization", "Cookie"])
@pytest.mark.parametrize(
    "value",
    [
        json.dumps({"password": SECRET}),
        f'Token token="{SECRET}"',
        f'pa"ss{SECRET}',
        f"pa'ss{SECRET}",
        f"pa'ss\"{SECRET}",
        f'pa\\"ss{SECRET}',
        f"{SECRET}\\",
        f'{SECRET}\\"',
    ],
)
def test_a_value_with_quotes_or_backslashes_is_masked_whole(name: str, value: str) -> None:
    line = {name: value, "user": "git", "password": SECRET}
    masked = {name: "***", "user": "git", "password": "***"}
    as_json, masked_json = json.dumps(line), json.dumps(masked)

    assert redact_sensitive_text(as_json) == masked_json
    assert redact_sensitive_text(json.dumps({"text": as_json})) == json.dumps({"text": masked_json})
    assert ast.literal_eval(redact_sensitive_text(repr(line))) == masked


@pytest.mark.parametrize("text", ['{"token": "%s', '{"token": "%s\\"', "{'a': '{\"token\": \"%s"])
def test_a_value_that_is_cut_off_is_masked_to_the_end_of_its_line(text: str) -> None:
    text = text % f"{SECRET} {SECRET}"

    scrubbed = redact_sensitive_text(f"{text}\nnext line")

    assert SECRET not in scrubbed
    assert scrubbed.endswith('***"\nnext line')
    assert redact_sensitive_text(scrubbed) == scrubbed


@pytest.mark.parametrize("value", [SECRET, f"{SECRET}\\", f"{SECRET}\\\\"])
@pytest.mark.parametrize(
    "layout", [{}, {"separators": (",", ":")}, {"separators": (" , ", " : ")}, {"indent": 1}]
)
def test_a_credential_is_masked_in_every_layout_of_json(layout: dict[str, Any], value: str) -> None:
    def line(shown: str) -> str:
        name = "my.oauth2.service_account.client_secret"
        sources = [{name: shown, "id": 1}, {"password": shown}]
        return json.dumps({"Key": "jane", "sources": sources}, **layout)

    assert redact_sensitive_text(line(value)) == line("***")
    assert redact_sensitive_text(json.dumps([line(value)])) == json.dumps([line("***")])


@pytest.mark.parametrize(
    "around",
    [
        str,
        repr,
        json.dumps,
        "<CIMultiDictProxy({})>".format,
        lambda text: json.dumps([json.dumps(text)]),
    ],
    ids=["nothing", "repr", "JSON", "multidict", "JSON in JSON"],
)
def test_a_credential_that_ends_in_a_backslash_ends_at_its_quote(
    around: Callable[[str], str],
) -> None:
    assert redact_sensitive_text(around(f'"token": "{SECRET}\\\\"')) == around('"token": "***"')


@pytest.mark.parametrize("levels", [1, 2, 3])
@pytest.mark.parametrize(
    "cut",
    ['{"user": "git", "token": "%s', "{'user': 'git', 'token': '%s", '{"token": "%s\\'],
    ids=["JSON", "dict repr", "JSON, after a backslash"],
)
def test_a_record_with_a_credential_that_is_cut_off_stays_json(cut: str, levels: int) -> None:
    """The record repeats its message, so the quote that closes the first is not the last one."""
    line = cut % SECRET
    for _ in range(levels):
        line = json.dumps({"text": line, "record": {"message": line, "level": "INFO"}})

    scrubbed = redact_sensitive_text(line)

    assert SECRET not in scrubbed
    record = json.loads(scrubbed)
    assert record["record"]["level"] == "INFO"
    assert "***" in record["text"]
    assert "***" in record["record"]["message"]
    assert redact_sensitive_text(scrubbed) == scrubbed


@pytest.mark.parametrize("levels", [1, 2, 3])
def test_each_record_around_json_that_is_cut_off_keeps_its_other_fields(levels: int) -> None:
    def line(shown: str) -> str:
        text = f'{{"user": "git", "token": "{shown}'
        for _ in range(levels):
            text = json.dumps({"text": text, "level": "INFO"})
        return text

    assert redact_sensitive_text(line(SECRET)) == line('***"')


def test_a_credential_that_is_cut_off_does_not_run_into_the_next_field() -> None:
    def line(shown: str) -> str:
        return json.dumps({"text": f"got {{'token': '{shown}", "extra": "a'}", "level": "INFO"})

    assert redact_sensitive_text(line(SECRET)) == line("***'")


def test_a_credential_after_another_value_that_is_cut_off_is_masked_whole() -> None:
    text = f"got {{'user': 'half and {{\"token\": \"a'{SECRET}\"}}"

    assert redact_sensitive_text(text) == 'got {\'user\': \'half and {"token": "***"}'


@pytest.mark.parametrize("text", ["missing 'token': ", 'default "token": ', "a 'password':"])
def test_a_message_that_ends_in_a_key_is_kept_in_a_record(text: str) -> None:
    line = json.dumps({"message": text, "level": "INFO"})

    assert redact_sensitive_text(line) == line


def test_the_lines_after_a_credential_that_is_cut_off_stay_once_they_are_escaped() -> None:
    """The message is masked, its line breaks are escaped, and the sink masks the record again."""
    message = redact_sensitive_text(f'refused: {{"token": "{SECRET}\nretry 3').replace("\n", "\\n")

    assert message == 'refused: {"token": "***"\\nretry 3'
    assert redact_sensitive_text(message) == message
    record = json.dumps({"message": message, "level": "INFO"})
    assert redact_sensitive_text(record) == record


@pytest.mark.parametrize(
    "line",
    [
        json.dumps({"text": repr({"client_secret": f"it's-{SECRET}\\", "api_key": f'a"{SECRET}'})}),
        json.dumps({"err": f"got {{'token': '{SECRET}", "password": f"a'{SECRET}"}),
    ],
    ids=["ends in a backslash", "cut off"],
)
def test_a_credential_after_one_that_runs_into_it_is_masked_whole(line: str) -> None:
    scrubbed = redact_sensitive_text(line)

    assert SECRET not in scrubbed
    json.loads(scrubbed)
    assert redact_sensitive_text(scrubbed) == scrubbed


def test_a_pair_in_a_masked_value_does_not_end_the_next_credential() -> None:
    headers = {"Cookie": 'p={"id": "x', "Authorization": f'a"}}{SECRET}'}

    assert redact_sensitive_text(repr(headers)) == repr(dict.fromkeys(headers, "***"))


def test_an_end_after_a_backslash_may_be_a_quote_in_the_credential() -> None:
    def line(shown: str) -> str:
        return f"""b'{{"msg": "{{\\'Authorization\\': \\'{shown}\\'}}"}}'"""

    assert redact_sensitive_text(line(f'a\\\\"}}{SECRET}')) == line("***")


@pytest.mark.parametrize(
    "around",
    [
        json.dumps,
        repr,
        lambda body: json.dumps({"body": json.dumps(body), "id": 1}),
        lambda body: repr({"body": json.dumps(body), "id": 1}),
        lambda body: repr(json.dumps(body)),
    ],
    ids=["JSON", "dict repr", "JSON in JSON", "JSON in a dict repr", "repr of JSON"],
)
@pytest.mark.parametrize("gap", ["", "x"])
@pytest.mark.parametrize("quotes", list(itertools.permutations("\\\"'")))
def test_a_value_with_both_quotes_and_a_backslash_is_masked_whole(
    quotes: tuple[str, ...], gap: str, around: Callable[[dict[str, str]], str]
) -> None:
    def line(shown: str) -> str:
        return around({"password": shown, "user": "git"})

    assert redact_sensitive_text(line(f"a{gap.join(quotes)}{SECRET}")) == line("***")


def test_a_quote_before_many_others_does_not_end_a_value_in_json_in_a_dict_repr() -> None:
    """No line has that many strings around a value, so these quotes are in it."""

    def line(shown: str) -> str:
        return repr({"body": json.dumps({"password": shown})})

    assert redact_sensitive_text(line(f"""a"{"'" * 9}}}{SECRET}""")) == line("***")


@pytest.mark.parametrize("value", [f"]{SECRET}", f"'a\"]{SECRET}]", f"}}{SECRET}"])
@pytest.mark.parametrize("indent", [None, 2])
def test_a_value_that_looks_like_the_end_of_the_string_around_it_is_masked_whole(
    value: str, indent: int | None
) -> None:
    def line(shown: str) -> str:
        text = json.dumps({"headers": {"Cookie": shown}, "n": 1}, indent=indent)
        return repr(json.dumps({"text": f"failed: {text}", "level": "INFO"}).encode())

    assert redact_sensitive_text(line(value)) == line("***")


def test_a_message_that_is_cut_off_after_a_backslash_is_kept_in_a_record() -> None:
    text = json.dumps({"body": json.dumps({"token": "x"})})
    message = f"OPA refused: {text[: text.index('x')]}"
    message = message[: message.rindex('"')]
    assert message.endswith("\\")
    line = json.dumps({"text": message, "record": {"level": "INFO"}})

    assert redact_sensitive_text(line) == line


def test_a_mask_stands_in_for_a_value_that_looks_like_an_end_and_is_cut_off() -> None:
    line = repr(json.dumps({"text": json.dumps({"id": 7, "password": f"]{SECRET}"})}).encode())
    cut = line[: line.index(SECRET) + len(SECRET)] + "'"

    assert SECRET not in redact_sensitive_text(cut)


@pytest.mark.parametrize("quote", ['"', "'"])
@pytest.mark.parametrize("after", ["Q, QxQ: Q1Q}", "Q}", "Q", "Q,\n  QxQ: Q1Q\n}"])
def test_a_value_with_line_breaks_is_masked_whole(quote: str, after: str) -> None:
    def text(shown: str) -> str:
        return f"{{Qprivate_keyQ: Q{shown}{after}".replace("Q", quote)

    assert redact_sensitive_text(text(f"BEGIN\n{SECRET}\nit is `one`\nEND")) == text("***")
    assert redact_sensitive_text(text("***")) == text("***")


@pytest.mark.parametrize(
    "lines",
    [
        'retry "main", attempt 3',
        "{'branch': 'main'}",
        '{"token": "***"}',
        'Traceback (most recent call last):\n  File "/opal/fetch.py", line 3\nValueError: 1',
        """  File "/opal/get.py", line 3\n    raise ValueError(f"none of {', '.join(names)}")""",
        '    return ", ".join(names)',
        "no quote",
    ],
)
def test_the_lines_after_a_value_that_is_cut_off_are_kept(lines: str) -> None:
    text = f'refused: {{"token": "{SECRET}\n{lines}\ndone'

    assert redact_sensitive_text(text) == f'refused: {{"token": "***"\n{lines}\ndone'


def test_a_value_that_is_cut_off_takes_the_lines_up_to_a_quote_that_looks_like_its_end() -> None:
    text = f'refused: {{"token": "{SECRET}\nexpected "}} here\ndone'

    assert redact_sensitive_text(text) == 'refused: {"token": "***"} here\ndone'


def test_a_value_with_line_breaks_and_a_quote_is_masked_to_the_end_of_its_line() -> None:
    """The quote can be one of the lines after a value that is cut off."""
    text = f"""{{"private_key": "{SECRET}\nit's\nEND", "x": "1"}}"""

    assert redact_sensitive_text(text) == """{"private_key": "***"\nit's\nEND", "x": "1"}"""


def test_a_value_with_line_breaks_that_is_very_long_is_masked_to_the_end_of_its_line() -> None:
    """A wrong end then hides no more of the record than a long key has."""

    def text(shown: str, lines: int) -> str:
        return f'{{"private_key": "{shown}' + "\nMIIEvQIBADANBg" * lines + '", "x": "1"}'

    assert redact_sensitive_text(text(SECRET, 1_000)) == '{"private_key": "***", "x": "1"}'
    assert redact_sensitive_text(text(SECRET, 1_200)) == text('***"', 1_200)


@pytest.mark.parametrize("last", ["", "\\\\"], ids=["plain", "a backslash"])
def test_a_value_in_a_string_does_not_take_the_lines_after_the_string(last: str) -> None:
    text = f"""{{"msg": "got {{'token': '{SECRET}{last}", "n": "1"\n}} and\n'}}'"""

    assert redact_sensitive_text(text) == """{"msg": "got {'token': '***'", "n": "1"\n} and\n'}'"""


def test_a_value_with_line_breaks_is_masked_whole_in_a_text_with_line_breaks() -> None:
    text = f"""{{"msg": "got\n{{'token': 'BEGIN\n{SECRET}'}}", "n": "1"}}"""

    assert redact_sensitive_text(text) == """{"msg": "got\n{'token': '***'}", "n": "1"}"""


@pytest.mark.parametrize("codes", ["\x1b[0m", "\x1b[0m \x1b[1;31m\x1b[0m"])
@pytest.mark.parametrize(
    "text",
    [
        f"refused: {{'token': 'BEGIN\n{SECRET}'",
        f"""{{'body': "{{'token': '{SECRET}\\\\'""",
        f"""{{'body': '{{"token": "{SECRET}'""",
        'b\'{"text": "{\\\\"token\\\\": \\\\"',
    ],
    ids=["line breaks", "a backslash", "cut off in a string", "cut off before the value"],
)
def test_the_colour_codes_at_the_end_of_a_line_change_nothing(text: str, codes: str) -> None:
    """Loguru puts them after a message and after a traceback, where OPAL logs in colour."""
    plain = redact_sensitive_text(text)

    assert SECRET not in plain
    assert redact_sensitive_text(f"{text}{codes}\n") == f"{plain}{codes}\n"


def test_a_colour_code_in_the_lines_after_a_value_that_is_cut_off_is_no_end() -> None:
    lines = """    raise ValueError(\x1b[36mf"\x1b[0m{name}\x1b[36m"\x1b[0m)\nValueError: main"""

    text = f'refused: {{"token": "{SECRET}\n{lines}\x1b[0m\n'

    assert redact_sensitive_text(text) == f'refused: {{"token": "***"\n{lines}\x1b[0m\n'


@pytest.mark.parametrize("nested", [False, True])
def test_a_url_in_compact_json_does_not_take_a_later_at_sign(*, nested: bool) -> None:
    def line(url: str) -> str:
        data = {"url": url, "user": "jane@acme.example", "urls": [url, "a@b"]}
        text = json.dumps(data, separators=(",", ":"))
        return json.dumps({"text": text}, separators=(",", ":")) if nested else text

    plain = line("https://idp.example.com")
    assert redact_sensitive_text(plain) == plain
    assert redact_sensitive_text(line(f"https://{SECRET}@idp.example.com")) == line(
        "https://***@idp.example.com"
    )


@pytest.mark.parametrize("userinfo", [f'a"{SECRET}', f'git:a"{SECRET}', f'git:a",{SECRET}'])
def test_a_quote_in_the_userinfo_of_a_url_does_not_end_it(userinfo: str) -> None:
    text = f"cannot clone https://{userinfo}@git.example.com/repo"

    assert redact_sensitive_text(text) == "cannot clone https://***@git.example.com/repo"


def test_other_keys_in_a_dict_repr_are_kept() -> None:
    text = "{'Content-Type': 'application/json', 'client_id': 'opal', 'keys': 'a'}"

    assert redact_sensitive_text(text) == text


def test_the_report_of_a_failing_sink_masks_credentials(capsys: pytest.CaptureFixture[str]) -> None:
    """Loguru writes a failing sink's record to stderr.

    Its extra values and the exception were not masked by the patcher. The
    masked report is written once, however many times it is installed.
    """
    scrubbing.scrub_handler_error_reports()
    scrubbing.scrub_handler_error_reports()

    def failing_sink(_message: object) -> Never:
        msg = f"cannot write https://user:{SECRET}@host/p?token={SECRET}"
        raise OSError(msg)

    sink_id = logger.add(failing_sink, catch=True)
    try:
        logger.bind(config={"url": f"https://user:{SECRET}@host/p"}).info("hello")
    finally:
        logger.remove(sink_id)

    err = capsys.readouterr().err
    assert err.count(f"Logging error in Loguru Handler #{sink_id} ---") == 1
    assert "OSError" in err
    assert SECRET not in err


def test_a_long_word_is_scanned_in_linear_time() -> None:
    """A scheme is at most 32 characters.

    A long run of letters with no ``://`` used to be scanned once from each of
    its positions. Sixteen times the letters take about 16 times the CPU time,
    and took about 250 times.
    """

    def cpu_seconds(letters: int) -> float:
        text = "'n': '" + "a" * letters
        started = time.thread_time()
        assert redact_sensitive_text(text) == text
        return time.thread_time() - started

    short = min(cpu_seconds(4_000) for _ in range(3))
    assert min(cpu_seconds(64_000) for _ in range(3)) < 64 * short


@pytest.mark.parametrize(
    "interceptor_module",
    [None, type(sys)("loguru._error_interceptor")],
    ids=["module gone", "class gone"],
)
def test_a_loguru_without_the_private_error_report_still_starts(
    monkeypatch: pytest.MonkeyPatch, interceptor_module: ModuleType | None
) -> None:
    """The replacement of loguru's failing-sink report reaches into a private module.

    A loguru release that moves it must not stop OPAL (or an app built on it)
    from starting: the report is then left as loguru writes it, and a WARNING
    says so, once.
    """
    monkeypatch.setitem(sys.modules, "loguru._error_interceptor", interceptor_module)
    monkeypatch.setattr(scrubbing, "_warned_about_the_error_report", False)
    warnings: list[str] = []
    sink_id = logger.add(warnings.append, level="WARNING")
    try:
        scrubbing.scrub_handler_error_reports()
        scrubbing.scrub_handler_error_reports()
    finally:
        logger.remove(sink_id)

    assert len(warnings) == 1
    assert "not masked" in warnings[0]


def _raise_os_error(message: str) -> Never:
    raise OSError(message)


def test_a_report_without_a_handler_id_is_still_written(capsys: pytest.CaptureFixture[str]) -> None:
    class Interceptor:
        pass

    try:
        _raise_os_error(f"cannot write https://user:{SECRET}@host/p")
    except OSError as error:
        scrubbing._report_handler_error(Interceptor(), {"message": "m"}, exception=error)

    err = capsys.readouterr().err
    assert "Logging error in Loguru Handler" in err
    assert SECRET not in err


def test_file_logging_without_loguru_file_sink_names_the_fix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The masked log file is built on loguru's private FileSink.

    Without it, file logging stops with an error that says what to change,
    rather than an ImportError from inside loguru, and no file is written
    unmasked.
    """
    monkeypatch.setitem(sys.modules, "loguru._file_sink", None)

    with pytest.raises(RuntimeError, match="OPAL_LOG_TO_FILE") as refused:
        scrubbing.CredentialScrubbingFileSink(tmp_path / "opal.log")

    assert "loguru<0.9" in str(refused.value)
    assert not (tmp_path / "opal.log").exists()


#: URLs ``urlsplit`` refuses (an unclosed ``[``) or whose port it cannot read,
#: and what is logged for each: the userinfo and every credential-named
#: parameter are masked as they are in a URL that parses.
UNPARSABLE_URLS = [
    (
        f"https://u:{SECRET}@h.example:99999/x?token={SECRET}&page=2",
        "https://***@h.example:99999/x?token=***&page=2",
    ),
    (
        f"https://u:{SECRET}@h.example:abc/x?token={SECRET}",
        "https://***@h.example:abc/x?token=***",
    ),
    (f"https://u:{SECRET}@[bad/x?token={SECRET}", "https://***@[bad/x?token=***"),
    (
        f"https://[bad/x?page=2#access_token={SECRET}",
        "https://[bad/x?page=2#access_token=***",
    ),
    (f"https://[bad/x;token={SECRET}?page=2", "https://[bad/x;token=***?page=2"),
]


@pytest.mark.parametrize(("url", "expected"), UNPARSABLE_URLS)
def test_a_url_that_cannot_be_parsed_has_its_query_token_masked(url: str, expected: str) -> None:
    assert redact_url(url) == expected
    assert SECRET not in redact_sensitive_text(f"fetch {url} failed")


@pytest.mark.parametrize(
    "url",
    ["http://[bad", "https://[bad/x?page=2;lang=en#top", "https://[bad/x;v=1"],
)
def test_a_url_that_cannot_be_parsed_and_holds_no_credential_is_kept(url: str) -> None:
    assert redact_url(url) == url


#: A credential in a ``;name=value`` parameter, of the path or among the query
#: or fragment parameters. Its value is masked to the end of the path, or to
#: the next ``&``, as a query parameter's value is.
SEMICOLON_PARAMETERS = [
    (f"https://h.example/p;token={SECRET}", "https://h.example/p;token=***"),
    (
        f"https://h.example/p;v=1;api_key={SECRET}?page=2",
        "https://h.example/p;v=1;api_key=***?page=2",
    ),
    (
        f"https://h.example/o/r.git;token={SECRET}/info/refs",
        "https://h.example/o/r.git;token=***",
    ),
    (
        f"https://h.example/p?page=2;token={SECRET}&lang=en",
        "https://h.example/p?page=2;token=***&lang=en",
    ),
    (
        f"https://h.example/p#page=2;access_token={SECRET}",
        "https://h.example/p#page=2;access_token=***",
    ),
    (
        f"https://u:{SECRET}@h.example/p;private_token={SECRET}",
        "https://***@h.example/p;private_token=***",
    ),
    (f"https://h.example/p?token={SECRET};page=2", "https://h.example/p?token=***"),
]


@pytest.mark.parametrize(("url", "expected"), SEMICOLON_PARAMETERS)
def test_a_semicolon_parameter_named_as_a_credential_is_masked(url: str, expected: str) -> None:
    assert redact_url(url) == expected
    assert SECRET not in redact_sensitive_text(f"fetch {url} failed")


@pytest.mark.parametrize(
    "url",
    [
        "https://h.example/p;v=1/q?page=2;lang=en#a=1;b=2",
        "https://h.example/p;jsessionid=abc",
        "https://h.example/token=abc/x",
        "https://h.example/p;v/token=abc",
        "https://h.example/p;token",
    ],
)
def test_other_semicolon_parameters_are_kept(url: str) -> None:
    assert redact_url(url) == url
    assert redact_sensitive_text(url) == url


#: ``user:password@host/path`` with no scheme, or git's scp-like
#: ``user:password@host:path``, as free text and as a URL. The password may
#: hold ``@`` or ``/``.
SCHEMELESS_URLS = [
    (f"u:{SECRET}@h.example/x", "***@h.example/x"),
    (
        f"x-access-token:{SECRET}@github.com/org/repo.git?ref=main",
        "***@github.com/org/repo.git?ref=main",
    ),
    (f"u:{SECRET}@[2001:db8::1]/x?token={SECRET}", "***@[2001:db8::1]/x?token=***"),
    (f"u:p@ss-{SECRET}@h.example/x", "***@h.example/x"),
    (f"user:p/{SECRET}@github.com:org/repo.git", "***@github.com:org/repo.git"),
    (f"user:p/a@{SECRET}@h.example/x", "***@h.example/x"),
    (f"u:a//{SECRET}@h.example/x", "***@h.example/x"),
]


@pytest.mark.parametrize(("url", "expected"), SCHEMELESS_URLS)
def test_a_url_without_a_scheme_is_masked_in_text_as_in_a_url(url: str, expected: str) -> None:
    assert redact_url(url) == expected
    assert redact_sensitive_text(f"fetching {url} failed") == (f"fetching {expected} failed")
    assert redact_sensitive_text(f"url='{url}'") == f"url='{expected}'"
    assert redact_sensitive_text(url) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"u:{SECRET}@h.example", "***@h.example"),
        (f"u:{SECRET}@h.example?ref=main", "***@h.example?ref=main"),
    ],
)
def test_a_url_without_a_scheme_or_a_path_has_its_password_masked(url: str, expected: str) -> None:
    assert redact_url(url) == expected


@pytest.mark.parametrize(
    "text",
    [
        "git@github.com/org/repo.git",
        "see a:b@c.example, not a URL",
        "user@h.example/x",
        "source_url:https://***@h.example/x",
    ],
)
def test_text_with_no_password_before_a_host_and_path_is_kept(text: str) -> None:
    assert redact_sensitive_text(text) == text
