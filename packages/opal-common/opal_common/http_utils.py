import asyncio
import codecs
import json
import re
import ssl
from collections.abc import Callable, Mapping  # noqa: TC003  # module_annotations_test evaluates annotations
from typing import TYPE_CHECKING, Any, TypedDict, cast
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import aiohttp
import httpx
from aiohttp.helpers import get_env_proxy_for_url
from yarl import URL

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

#: Query-string parameter names whose values may carry credentials.
SENSITIVE_QUERY_PARAMS = frozenset(
    {
        "token",
        "access_token",
        "api_key",
        "apikey",
        "key",
        "password",
        "passwd",
        "pwd",
        "private_token",
        "secret",
        "sig",
        "signature",
        "auth",
        "authorization",
        "credentials",
        "jwt",
    }
)

#: Name endings, after ``-`` is read as ``_`` and in any case, of query
#: parameters and keys whose values are masked as well as
#: ``SENSITIVE_QUERY_PARAMS``: ``X-Amz-Signature``, ``X-Amz-Credential``,
#: ``X-Amz-Security-Token``, ``client_secret``, ``refresh_token``,
#: ``x-api-key``, ``key_passphrase``, ``deploy_ssh_key`` and the like.
SENSITIVE_NAME_SUFFIXES = (
    "token",
    "secret",
    "signature",
    "credential",
    "password",
    "passphrase",
    "api_key",
    "apikey",
    "private_key",
    "ssh_key",
)


def is_sensitive_name(name: str) -> bool:
    """Whether a query parameter or key named ``name`` may carry a credential.

    It may when its name, percent-decoded, in any case and with ``-`` read as ``_``, is
    one of ``SENSITIVE_QUERY_PARAMS`` or ends with one of
    ``SENSITIVE_NAME_SUFFIXES``. ``key`` is one of ``SENSITIVE_QUERY_PARAMS``, since in a URL
    it is an API key; ``_is_sensitive_key`` leaves it out for quoted keys.
    """
    normalized = unquote(name).lower().replace("-", "_")
    return normalized in SENSITIVE_QUERY_PARAMS or normalized.endswith(SENSITIVE_NAME_SUFFIXES)


#: A host as it follows userinfo: a bracketed IP literal or a name.
_HOST = r"(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9_][A-Za-z0-9_.\-]*)"

#: Matches ``scheme://userinfo@`` anywhere in free text. A ``user:password``
#: runs to the last ``@`` that a host and then a ``/``, ``:``, ``?``, ``#``,
#: a quote, a bracket, whitespace or the end follow, so a password holding
#: ``/``, ``?``, ``#`` or ``@`` goes whole (an ``@`` in the path of such a URL
#: takes the host with it). A userinfo without ``:`` (a token) ends at the
#: first ``/`` or ``@``. A quote that ends a string of compact JSON, with the
#: next string after it, ends the URL too, so an ``@`` in a later value
#: (``{"url":"https://host","user":"a@b"}``) does not take what is between.
_USERINFO_RE = re.compile(
    r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.\-]{0,31}://)"
    r"(?:[^\s/@:'\"<>]{1,256}:[^\s'\"<>]{0,512}@"
    rf"(?={_HOST}(?:[/:?#'\"<>)\]}}\s]|$))"
    r"|(?:[^/@\s\"]|\"(?!(?:[}\]]*,|:)\\*[\"{\[]))+@)"
)

#: The ``user:password@`` of git's scp-like ``user:password@host:path`` or of
#: a URL with no scheme, ``user:password@host/path``. The password runs to the
#: last ``@`` that a host and then a ``:`` or ``/`` follow, so one holding
#: ``@``, ``:`` or ``/`` goes whole. One that starts with ``//``, or has
#: ``://`` before its first ``@``, belongs to a ``scheme://`` URL, which
#: ``_USERINFO_RE`` masks. A ``user@host:path`` with no password does not
#: match. The user and the password are bounded in length, so text with many
#: ``:`` and no ``@`` is scanned in linear time.
_SCP_USERINFO = (
    r"[^\s'\"/@:=]{1,256}:(?!//)(?![^\s'\"@]{0,512}://)[^\s'\"]{0,512}@"
    rf"(?={_HOST}[:/])"
)

#: ``_SCP_USERINFO`` in free text, where it starts the text or follows
#: whitespace, a quote, ``=`` or ``(``, with or without a ``//`` between.
_SCP_USERINFO_RE = re.compile(rf"(?P<prefix>(?:^|[\s'\"=(])(?://)?){_SCP_USERINFO}")

#: ``_SCP_USERINFO`` at the start of a URL.
_SCP_URL_USERINFO_RE = re.compile(_SCP_USERINFO)

#: A percent-encoded URL from its ``://`` on, such as the value of another
#: URL's parameter.
_ENCODED_URL_RE = re.compile(
    r"(?P<slashes>%3A%2F%2F)(?P<rest>[A-Za-z0-9_.~%+!*()\-]+)", re.IGNORECASE
)

#: A ``;name=`` parameter, as a URL's path or a query parameter holds it.
_SEMICOLON_PARAM_RE = re.compile(r";(?P<name>[^/;=]*)=")

#: Matches ``?name=value`` (or ``&``/``#``/``;``) in free text; the value is
#: masked when ``is_sensitive_name(name)``. An already-masked ``***`` value
#: matches alone, so text right after it (e.g. a ``:``) survives a second pass.
_PARAM_RE = re.compile(
    r"(?P<prefix>[?&#;](?P<name>[A-Za-z0-9_.%\-]{1,128})=)"
    r"(?:\*\*\*|[^\s&#;'\"<>\\)\]}]*)"
)

#: The backslashes before a quote: none, or 1, 3, 7 or 15 in JSON that is in up to four JSON
#: strings, one in the other. Bounded, so a long run of backslashes is scanned in linear time.
_QUOTE_ESCAPE = r"\\{0,15}+"

#: A quoted key up to its quoted value, as a dict repr or JSON renders them, including JSON in a
#: JSON string. The value is not part of the match, since it can hold pairs of its own.
_QUOTED_KEY_RE = re.compile(
    rf"(?P<quote>{_QUOTE_ESCAPE}[\"'])(?P<name>[A-Za-z0-9_.\-]{{1,128}}+)(?P=quote)\s*:\s*"
    rf"(?={_QUOTE_ESCAPE}[\"'])"
)

#: A backslash at the end of a value whose quotes have the backslashes ``escape`` before them: JSON
#: writes it as twice ``escape`` and two more. A quote in the value has twice ``escape`` and one
#: more before it, so it does not end the value.
_VALUE_BACKSLASH = r"(?:(?P=escape)(?P=escape)\\\\)"

#: What is between a string and the next key, also where a line break is written as ``\n``.
_NEXT_KEY = r",(?:\s|\\++[nrt])*+"

#: The end of the text, also after the codes that end the colours of a log line.
_TEXT_END = r"(?:\x1b\[[0-9;]*+m\s*+)*+$"

#: What follows a value that is the last of its object or its string.
_NO_KEY = rf"(?:[}}\])]|\\++[nrt]|{_TEXT_END})"

#: The closing quotes of the strings around a value that is the last of them, and what follows.
#: Bounded, so a long run of quotes is scanned in linear time.
_OUTER_END = rf"(?:\\*+[\"']){{1,8}}+\s*(?:{_NEXT_KEY}\\*+[\"']|{_NO_KEY})"

#: Where a value ends: its closing quote, after the backslashes the value itself ends with. In the
#: repr of JSON a quote in a value looks like that too, so the next key or an end has to follow.
#: The same quote with fewer backslashes ends the string around a value that is cut off.
_VALUE_END = (
    r"(?:(?P=escape)(?P=mark)"
    rf"|{_VALUE_BACKSLASH}++(?P=escape)(?P=mark)"
    rf"(?=\s*(?:{_NEXT_KEY}(?P=escape)[\"']|{_NO_KEY}|{_OUTER_END}))"
    r"|(?!(?P=escape))\\*+(?P=mark))"
)

#: A quoted value without its closing quote. One that is cut off runs to the end of its line, or
#: of the string around it.
_QUOTED_VALUE_RE = re.compile(
    rf"(?P<open>(?P<escape>{_QUOTE_ESCAPE})(?P<mark>[\"']))"
    rf"(?:[^\\\"'\n]++|(?!{_VALUE_END})(?:\\++[\"']?|[\"']))*+"
    rf"(?:{_VALUE_BACKSLASH}*+(?=(?P=escape)(?P=mark)))?"
)

#: A quoted value with line breaks and no quote in it, up to its closing quote. The next key or an
#: end has to follow. A quote in the lines after a value that is cut off is no closing quote, such
#: as one in the source lines of a traceback.
_QUOTED_LINES_RE = re.compile(
    rf"(?P<open>(?P<escape>{_QUOTE_ESCAPE})(?P<mark>[\"']))"
    r"(?:[^\\\"']++|\\++(?![\\\"']))*+(?=(?P=escape)(?P=mark)\s*"
    rf"(?:{_NEXT_KEY}(?P=escape)[\"'][A-Za-z0-9_.\-]{{1,128}}+(?P=escape)[\"']\s*:"
    rf"|[}}\]]|{_TEXT_END}))"
)

#: The most characters of a value with line breaks in it, so that a wrong end hides no more of a log
#: record. A private key of 4,096 bits has about 3,300.
_MAX_QUOTED_LINES = 16 * 1024

#: What follows the value of a key that is whole: its closing quote, then the next key or an end,
#: also where the line breaks between them are written as ``\n``.
_VALUE_IS_WHOLE_RE = re.compile(
    rf"{_QUOTE_ESCAPE}[\"'](?:\s|\\++[nrt])*+"
    rf"(?:{_NEXT_KEY}{_QUOTE_ESCAPE}[\"']|[}}\]]|{_TEXT_END})"
)

#: A credential in a header's value: an optional auth scheme plus one token.
_HEADER_VALUE = r"(?:(?:bearer|basic|token|digest)\s+)?[^\s'\",;\\]+"

#: The value of an Authorization header with another auth scheme: the scheme, one
#: token and any ``, name=value`` after it (``AWS4-HMAC-SHA256 Credential=...,
#: SignedHeaders=..., Signature=...``). A short lowercase word or a ``name:``
#: after the first word is the text that follows a value of one token.
_HEADER_OTHER_SCHEME = (
    r"[a-z][\w\-]{0,31}[ \t]+(?=[a-z0-9+/_])"
    r"(?!(?-i:[a-z]{1,15})(?![\w+/=.\-])|[\w\-]+:(?:\s|$))"
    r"[^\s'\",;\\]+(?:,\s*[\w\-]{1,64}=[^\s'\",\\]*)*"
)

#: An Authorization header in ``name: value`` form, also after a line break that
#: a repr wrote as ``\n`` or ``\r`` (or with an already-masked ``***``, as above).
_HEADER_AUTH_RE = re.compile(
    r"(?P<prefix>(?:\b|(?<=\\[nr]))(?:proxy-)?authorization\s*:\s*)"
    rf"(?:\*\*\*|{_HEADER_OTHER_SCHEME}|{_HEADER_VALUE})",
    re.IGNORECASE,
)

#: Another header that carries a credential, in ``name: value`` form: its name
#: holds a ``-`` and ends with one of ``SENSITIVE_NAME_SUFFIXES``
#: (``PRIVATE-TOKEN``, ``X-Api-Key``). A name with no ``-`` is left, since prose
#: has it too (``invalid token: expected a string``).
_HEADER_CREDENTIAL_RE = re.compile(
    r"(?P<prefix>(?<![\w\-])(?=[a-z0-9]+-)[a-z0-9\-]{0,64}"
    rf"(?:{'|'.join(SENSITIVE_NAME_SUFFIXES).replace('_', '-')})[ \t]*:[ \t]*)"
    rf"(?P<token>\*\*\*|{_HEADER_VALUE})",
    re.IGNORECASE,
)

#: The headers, next to those ``is_sensitive_name`` knows, whose quoted values are masked.
_CREDENTIAL_HEADERS = frozenset({"proxy-authorization", "cookie", "set-cookie"})

#: A header that carries cookies in ``name: value`` form; its value starts with
#: a ``name=`` and runs to the end of the line or to a quote.
_HEADER_COOKIE_RE = re.compile(
    r"(?P<prefix>(?:set-)?cookie[ \t]*:[ \t]*)[^\s=;,'\"\\]{1,256}=[^\r\n'\"\\]*",
    re.IGNORECASE,
)

#: A ``Bearer``/``Basic`` credential anywhere in free text.
_AUTH_SCHEME_RE = re.compile(
    r"(?P<prefix>\b(?:bearer|basic)\s+)(?P<token>[A-Za-z0-9][A-Za-z0-9\-._~+/]*=*)",
    re.IGNORECASE,
)

#: The value of an XML element in which Amazon S3's SignatureDoesNotMatch error echoes the
#: request's credentials: its signature, which is a pre-signed URL's own, and its access key ID.
_XML_CREDENTIAL_RE = re.compile(
    r"(?P<open><(?P<name>SignatureProvided|AWSAccessKeyId)>)[^<]*(?=</(?P=name)>)",
    re.IGNORECASE,
)


#: A lowercase word after Bearer/Basic at least this long is taken for a
#: credential rather than prose.
_CREDENTIAL_WORD_MIN_LEN = 16


#: What follows a string that ends for sure, also after a backslash: its quote, then the next key or
#: the end of the text.
_STRING_ENDS_RE = re.compile(rf"[\"']\s*(?:{_NEXT_KEY}[\"']|{_TEXT_END})")


def _mask_sensitive_param(match: re.Match[str]) -> str:
    if is_sensitive_name(match.group("name")):
        return f"{match.group('prefix')}***"
    return match.group(0)


def _is_sensitive_key(name: str) -> bool:
    """Whether the quoted value of a key named ``name`` may carry a credential."""
    # In a URL, ``key`` is an API key. In data it is what identifies a thing, such as the user and
    # the resource in the input of OPA's decision log.
    if name.lower() == "key":
        return False
    return is_sensitive_name(name) or name.lower() in _CREDENTIAL_HEADERS


def _quoted_value(text: str, start: int) -> re.Match[str] | None:
    """The quoted value at ``start``, over several lines if its closing quote is on a later one."""
    value = _QUOTED_VALUE_RE.match(text, start)
    if value is None or not text.startswith("\n", value.end()):
        return value
    lines = _QUOTED_LINES_RE.match(text, start)
    return lines if lines and lines.end() - start <= _MAX_QUOTED_LINES else value


def _mask_quoted_values(text: str) -> str:
    """Mask the quoted values of the credential-named keys of dict reprs and JSON in ``text``.

    Every value is searched too, since it can be JSON itself, or run past its own end where its
    closing quote is missing. A value that is cut off gets a closing quote: a log record is masked
    again once it is JSON, and the text after the value must stay then.
    """
    out = []
    copied = searched = 0
    closing = ""
    # Where the value of the last key that is in no other value ends: a value in it that is cut
    # off ends there too, so that the rest of the record stays.
    string_end = 0
    # An end after a backslash may be a quote in the value (see _VALUE_END).
    end_is_sure = True
    while key := _QUOTED_KEY_RE.search(text, searched):
        searched = key.end()
        in_string = key.start() < string_end
        is_sensitive = _is_sensitive_key(key.group("name"))
        if (in_string or key.start() < copied) and not is_sensitive:
            continue
        value = _quoted_value(text, searched)
        # A value that opens after the end of the string is no value of the key, unless that end is
        # a quote in the string.
        if value is None or (in_string and end_is_sure and value.end("open") > string_end):
            continue
        if not is_sensitive:
            if _VALUE_IS_WHOLE_RE.match(text, value.end()):
                string_end = value.end()
                end_is_sure = (
                    text[string_end - 1] != "\\"
                    or _STRING_ENDS_RE.match(text, string_end) is not None
                )
            continue
        end = value.end()
        opens_in_string = value.end("open") <= string_end
        if opens_in_string and (end_is_sure or not _VALUE_IS_WHOLE_RE.match(text, end)):
            end = min(end, string_end)
        if end <= copied:
            continue
        start = value.end("open")
        # A value that starts in the one before and ends after it is masked to its own end.
        out += [text[copied:start] if start > copied else closing, "***"]
        copied, closing = end, value.group("open")
        if not text.startswith(closing, copied):
            out.append(closing)
    return "".join([*out, text[copied:]])


def _mask_auth_scheme_token(match: re.Match[str]) -> str:
    token = match.group("token")
    # A short lowercase word is prose ("Bearer token is not valid", "X-Api-Key:
    # missing"), not a credential.
    is_word = token.isalpha() and token.islower()
    if is_word and len(token) < _CREDENTIAL_WORD_MIN_LEN:
        return match.group(0)
    return f"{match.group('prefix')}***"


def _mask_semicolon_params(text: str) -> tuple[str, bool]:
    """Mask the value of the first credential-named ``;name=value`` in ``text``.

    ``text`` is a URL's path or one ``&``-separated query parameter. The
    value runs to the end of ``text``, since a credential may hold ``;`` or
    ``/``. Returns the (possibly rewritten) text and whether anything changed.
    """
    for match in _SEMICOLON_PARAM_RE.finditer(text):
        if is_sensitive_name(match.group("name")):
            return f"{text[: match.end()]}***", True
    return text, False


def _mask_sensitive_params(component: str) -> tuple[str, bool]:
    """Mask values of known sensitive params in a raw query/fragment component.

    Operates directly on the raw ``key=value&...`` text (rather than
    ``parse_qsl`` + ``urlencode``) so the encoding of untouched params is
    preserved byte-for-byte - only the sensitive values are replaced with
    ``***``. A sensitive value runs to the next ``&``, and a parameter may
    also start after a ``;`` (``page=2;token=...``). Returns the (possibly
    rewritten) component and whether anything changed.
    """
    changed = False
    out = []
    for pair in component.split("&"):
        key, sep, _ = pair.partition("=")
        if sep and is_sensitive_name(key):
            out.append(f"{key}=***")
            changed = True
            continue
        masked_pair, pair_changed = _mask_semicolon_params(pair)
        out.append(masked_pair)
        changed = changed or pair_changed
    return "&".join(out), changed


def _mask_unsplit_url(url: str) -> str:
    """Mask the parameters of a URL ``urlsplit`` refuses.

    Such a URL is one with an unclosed ``[`` in its host. The fragment starts
    at the first ``#`` and the query at the first ``?`` before it, as
    ``urlsplit`` reads them. Returns ``url`` unchanged if no parameter is
    sensitive.
    """
    head, hash_mark, fragment = url.partition("#")
    head, question_mark, query = head.partition("?")
    head, _ = _mask_semicolon_params(head)
    query, _ = _mask_sensitive_params(query)
    fragment, _ = _mask_sensitive_params(fragment)
    return f"{head}{question_mark}{query}{hash_mark}{fragment}"


def _mask_scp_userinfo(url: str) -> str:
    """``url`` with the userinfo of git's scp-like ``user:password@host:path`` replaced by ``***``.

    The userinfo runs to the last ``@`` that a host and then a ``:`` or ``/``
    follow, as in free text, so a password holding ``/`` goes whole. Failing
    that, it is everything before the last ``@`` ahead of the first ``/``.
    Without a ``:`` in it there is no password, and ``url`` is returned
    unchanged.
    """
    match = _SCP_URL_USERINFO_RE.match(url)
    if match:
        return f"***@{url[match.end() :]}"
    head, slash, rest = url.partition("/")
    userinfo, at, host = head.rpartition("@")
    if not at or ":" not in userinfo:
        return url
    return f"***@{host}{slash}{rest}"


def redact_url(url: str) -> str:
    """Strip embedded credentials from a URL so it is safe to log.

    Data source / policy repo URLs may be of the form
    ``https://user:token@host/path``, git's scp-like
    ``user:password@host:path``, or carry a credential in a parameter
    (e.g. ``?token=...`` or ``;token=...``). We replace any
    ``user:password@`` userinfo with ``***@`` and mask the values of known
    sensitive parameters of the path (``;name=value``), the query and the
    fragment, while keeping the host, port, path and non-sensitive params
    intact for debugging. A URL ``urlsplit`` cannot read, such as one with a
    port out of range or an unclosed ``[``, is masked the same way. Returns
    the input byte-for-byte unchanged if it is empty or carries nothing
    sensitive.

    Never raises: this helper is called from log/except paths.
    """
    if not url:
        return url
    if "://" in url:
        # Before urlsplit, which ends the userinfo at a / ? or # in a password.
        masked = _USERINFO_RE.sub(lambda m: f"{m.group('scheme')}***@", url, count=1)
    else:
        masked = _mask_scp_userinfo(url)
    try:
        parts = urlsplit(masked)
    except ValueError:
        return _mask_unsplit_url(masked)

    changed = masked != url
    netloc = parts.netloc
    try:
        username, password = parts.username, parts.password
        if (username is not None and username) or (password is not None and password):
            host = parts.hostname or ""
            if ":" in host:  # IPv6 literal - urlsplit strips the surrounding brackets
                host = f"[{host}]"
            if parts.port is not None:
                host = f"{host}:{parts.port}"
            netloc = f"***@{host}"
            changed = True
    except ValueError:
        # ``urlsplit`` is lazy: ``.port`` raises for a port out of range or
        # not a number. Keep the host and port as written.
        netloc = f"***@{parts.netloc.rpartition('@')[2]}"
        changed = True

    path, path_changed = _mask_semicolon_params(parts.path)
    query, query_changed = _mask_sensitive_params(parts.query)
    fragment, fragment_changed = _mask_sensitive_params(parts.fragment)
    changed = changed or path_changed or query_changed or fragment_changed

    if not changed:
        return url
    return urlunsplit((parts.scheme, netloc, path, query, fragment))


def _mask_encoded_url(match: re.Match[str]) -> str:
    url = f"https://{unquote(match.group('rest'))}"
    masked = redact_url(url)
    if masked == url:
        return match.group(0)
    return f"{match.group('slashes')}{quote(masked.removeprefix('https://'), safe='*')}"


def redact_url_in_text(text: str, url: str = "") -> str:
    """Redact embedded credentials from free text such as a git error message.

    Replaces verbatim occurrences of a known ``url`` with its fully redacted
    form, then scrubs any remaining ``scheme://user:password@`` userinfo, the
    ``user:password@`` of a scp-like ``user:password@host:path`` or of a URL
    with no scheme (``user:password@host/path``), and the values of
    credential-named parameters (``?token=...``, ``&key=...``,
    ``;token=...``) found anywhere in the text - regexes, so they are robust
    to the exact URL form git or aiohttp happens to print. A percent-encoded
    URL in the text is masked as ``redact_url`` masks the URL it encodes.

    The known-URL replacement runs *first*: the regex rewrites
    ``user:pw@`` -> ``***@``, which would otherwise destroy the verbatim ``url``
    before its query tokens could be masked.
    """
    if not text:
        return text
    scrubbed = text
    if url:
        scrubbed = scrubbed.replace(url, redact_url(url))
    if "@" in scrubbed:
        scrubbed = _USERINFO_RE.sub(lambda m: f"{m.group('scheme')}***@", scrubbed)
        scrubbed = _SCP_USERINFO_RE.sub(lambda m: f"{m.group('prefix')}***@", scrubbed)
    scrubbed = _ENCODED_URL_RE.sub(_mask_encoded_url, scrubbed)
    return _PARAM_RE.sub(_mask_sensitive_param, scrubbed)


def redact_sensitive_text(text: str, url: str = "") -> str:
    """Mask credentials anywhere in free text, e.g. a formatted log record.

    On top of ``redact_url_in_text`` this masks Authorization /
    Proxy-Authorization header values - as rendered in dict and multidict
    reprs (``'Authorization': '...'``), JSON (``"Authorization": "..."``) and
    header form (``Authorization: ...``) - the values of the other headers that
    carry a credential (``X-Api-Key``, ``Cookie``) in the same forms, the quoted
    values of all other credential-named keys but ``key``, also in JSON in a JSON
    string (one with line breaks and no quote in it is masked to its closing quote, and
    one that is cut off to the end of its line or of the string around it),
    ``Bearer``/``Basic`` credentials wherever they appear, and the signature and
    access key ID that an Amazon S3 error echoes (``<SignatureProvided>``,
    ``<AWSAccessKeyId>``). Matching is case-insensitive and the result is
    idempotent. A known ``url`` is redacted as a whole first, as in
    ``redact_url_in_text``.

    Never raises: this runs on every log record, so a non-string input is
    returned unchanged rather than breaking logging.
    """
    # The annotation is the callers'; at run time a log record can hand over anything.
    if not text or not isinstance(text, str):  # ty: ignore[redundant-condition-strict]  # see above
        return text
    scrubbed = redact_url_in_text(text, url)
    scrubbed = _mask_quoted_values(scrubbed)
    scrubbed = _HEADER_AUTH_RE.sub(lambda m: f"{m.group('prefix')}***", scrubbed)
    scrubbed = _HEADER_COOKIE_RE.sub(lambda m: f"{m.group('prefix')}***", scrubbed)
    scrubbed = _HEADER_CREDENTIAL_RE.sub(_mask_auth_scheme_token, scrubbed)
    scrubbed = _XML_CREDENTIAL_RE.sub(lambda m: f"{m.group('open')}***", scrubbed)
    return _AUTH_SCHEME_RE.sub(_mask_auth_scheme_token, scrubbed)


_FIRST_ERROR_STATUS = 400


def is_http_error_response(
    response: aiohttp.ClientResponse | httpx.Response,
) -> bool:
    """HTTP 400 and above are considered error responses."""
    status: int = (
        response.status if isinstance(response, aiohttp.ClientResponse) else response.status_code
    )

    return status >= _FIRST_ERROR_STATUS


#: The schemes of the URLs whose requests aiohttp sends through a proxy's CONNECT tunnel.
_TUNNELED_SCHEMES = frozenset({"https", "wss"})
#: The statuses of a redirect, which aiohttp follows.
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
#: The most redirects one request follows.
_MAX_REDIRECTS = 10


class ProxyOptions(TypedDict):
    """The headers and proxy options of an aiohttp request, from ``env_proxy_options``."""

    headers: dict[str, str]
    proxy: URL | None
    proxy_headers: dict[str, str] | None


async def env_proxy_options(url: str | URL, headers: Mapping[str, str]) -> ProxyOptions:
    """The headers and proxy options of a request to ``url`` through the environment's proxy.

    For an aiohttp session without ``trust_env``. The proxy is the one HTTP_PROXY, HTTPS_PROXY
    and NO_PROXY give ``url``, and its credentials are those ``trust_env`` would use: from the
    proxy's URL, else from ``~/.netrc`` (or the file ``NETRC`` names) for the proxy's host.
    Unlike ``trust_env``, nothing is read from ``~/.netrc`` for ``url``'s own host. The lookup
    reads that file, so it runs in a thread, as aiohttp runs it. A ``url`` that is not a URL
    is given no proxy, and aiohttp refuses it with its own InvalidURL, as it does without one.

    The proxy's URL is given without its credentials: aiohttp shows that URL in some errors,
    such as the ClientHttpProxyError of a CONNECT the proxy refuses. They go in a
    Proxy-Authorization header instead, where aiohttp sends it to the proxy: in
    ``proxy_headers``, sent with the CONNECT of an https request, or, for an http request,
    which goes to the proxy whole, in the request's own headers, in place of any it has.
    aiohttp 3.14 deprecates its ``proxy_auth`` parameter.

    The options are those of ``url`` only, unlike ``trust_env``, which looks the proxy up for
    each URL. aiohttp sends each redirect it follows through the proxy it was given, whatever
    the redirect's URL, and drops the Proxy-Authorization of an http request at a redirect to
    another origin, so that a proxy that asks for credentials refuses that request. A GET
    that may be redirected to another origin is made with ``get_through_env_proxy``.

    Args:
        url: The URL requested.
        headers: The request's own headers.

    Returns:
        The request's headers; the proxy's URL, None when ``url`` goes to its host directly;
        and the headers of the CONNECT, None when there is none or the proxy has no credentials.
    """
    direct: ProxyOptions = {"headers": dict(headers), "proxy": None, "proxy_headers": None}
    try:
        target = URL(url)
    except ValueError:
        return direct
    try:
        proxy, credentials = await asyncio.to_thread(get_env_proxy_for_url, target)
    except LookupError:
        return direct
    if credentials is None:
        return {"headers": dict(headers), "proxy": proxy, "proxy_headers": None}
    authorization = {"Proxy-Authorization": credentials.encode()}
    if target.scheme in _TUNNELED_SCHEMES:
        return {"headers": dict(headers), "proxy": proxy, "proxy_headers": authorization}
    own = {name: value for name, value in headers.items() if name.lower() != "proxy-authorization"}
    return {"headers": own | authorization, "proxy": proxy, "proxy_headers": None}


async def get_through_env_proxy(
    session: aiohttp.ClientSession,
    url: str | URL,
    headers: Mapping[str, str],
    *,
    params: Mapping[str, str | list[str]] | None = None,
    ssl: ssl.SSLContext | bool = True,
) -> aiohttp.ClientResponse:
    """GETs ``url``, and each URL it is redirected to, through the environment's proxy for it.

    With the session's ``trust_env``, aiohttp follows the redirects, and looks the proxy up for
    each URL itself. Without, they are followed here one at a time, with the proxy, and its
    credentials, that the environment gives each URL (see ``env_proxy_options``): aiohttp would
    send every redirect through the proxy given for ``url``, and drop that proxy's credentials
    from a request to another origin. As aiohttp does, a redirect to another origin goes without
    the Authorization header.

    Args:
        session: The session to send the requests with.
        url: The URL requested.
        headers: The request's own headers.
        params: Query parameters to add to ``url``. A redirect goes without them.
        ssl: How to check the certificate of each https URL, as aiohttp's ``ssl``.

    Returns:
        The first response that redirects nowhere, its body not yet read.

    Raises:
        aiohttp.TooManyRedirects: The server redirected more than ``_MAX_REDIRECTS`` times.
        aiohttp.InvalidUrlRedirectClientError: The server redirected to something that is no URL.
    """
    if session.trust_env:
        return await session.get(url, headers=headers, params=params, ssl=ssl)
    other_origin_headers = {
        name: value for name, value in headers.items() if name.lower() != "authorization"
    }
    for _ in range(_MAX_REDIRECTS + 1):
        proxy_options = await env_proxy_options(url, headers)
        response = await session.get(
            url, params=params, allow_redirects=False, ssl=ssl, **proxy_options
        )
        location = response.headers.get("Location", "")
        if response.status not in _REDIRECT_STATUSES or not location:
            return response
        response.release()
        requested = URL(url)
        url, params = _redirected_url(requested, location), None
        if url.origin() != requested.origin():
            headers = other_origin_headers
    raise aiohttp.TooManyRedirects(
        response.request_info, response.history, message=f"more than {_MAX_REDIRECTS} redirects"
    )


def _redirected_url(requested: URL, location: str) -> URL:
    """The URL that a redirect of ``requested`` to ``location`` leads to.

    As in aiohttp, the user and the password in ``requested`` go with a redirect within its
    origin.

    Raises:
        aiohttp.InvalidUrlRedirectClientError: ``location`` is no URL, or one without a host.
    """
    try:
        url = requested.join(URL(location))
        within_origin = url.origin() == requested.origin()
    except ValueError as error:
        raise aiohttp.InvalidUrlRedirectClientError(location) from error
    if within_origin and url.raw_user is None and url.raw_password is None:
        return url.with_user(requested.user).with_password(requested.password)
    return url


# aiohttp's test for a JSON content type (ClientResponse.json)
_JSON_CONTENT_TYPE = re.compile(r"^application/(?:[\w.+-]+?\+)?json")
_READ_CHUNK_BYTES = 64 * 1024


class FetchedResponseTooLargeError(Exception):
    """A response is larger than OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES."""


class UnexpectedStatusError(ValueError):
    """A server answered with an HTTP status the caller does not take."""

    def __init__(self, message: str, status: int) -> None:
        """Sets the error's message, and the status the server answered with."""
        super().__init__(message)
        self.status = status


class FetchCertificateError(Exception):
    """The TLS certificate of the server a fetch connected to did not verify.

    Not retried: the same certificate would fail again.
    """


def _failed_verification(
    error: BaseException,
) -> tuple[ssl.SSLCertVerificationError, str | None] | None:
    """The certificate verification failure ``error`` is, or was raised from or while handling.

    With it, the host:port whose certificate failed, when the error names it:
    aiohttp keeps the failure as ``certificate_error``, beside the host it
    connected to, and httpx raises its ConnectError from httpcore's, raised
    while handling the failure.
    """
    seen = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, aiohttp.ClientConnectorCertificateError):
            # aiohttp raises it only for an ssl.CertificateError, the same class.
            failure = cast("ssl.SSLCertVerificationError", current.certificate_error)
            return failure, f"{current.host}:{current.port}"
        if isinstance(current, ssl.SSLCertVerificationError):
            return current, None
        current = current.__cause__ or current.__context__
    return None


def _trusted_ca_file() -> str | None:
    """OPAL_CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE when fetches trust the CAs in it; else None.

    Fetches then trust them (get_custom_ssl_context), and with them no other.
    """
    # imported here: opal_common.config imports this module, through confi; and
    # opal_common.security.sslcontext imports opal_common.config
    from opal_common.config import opal_common_config  # noqa: PLC0415  # see above
    from opal_common.security.sslcontext import get_custom_ssl_context  # noqa: PLC0415  # see above

    if get_custom_ssl_context() is None:
        return None
    return opal_common_config.CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE


def _trust_advice(whose: str) -> str:
    ca_file = _trusted_ca_file()
    if ca_file is None:
        return (
            "To trust a private CA, set OPAL_CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE "
            "to its certificate file and OPAL_CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED "
            "to true"
        )
    return (
        f"OPAL_CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE ({ca_file}) is in use: only the "
        "CA certificates in it are trusted, not the system's, so it must also "
        f"hold the CA certificate that issued {whose}"
    )


def certificate_failure(error: BaseException, url: str) -> FetchCertificateError | None:
    """The FetchCertificateError to raise for a fetch from ``url`` that failed with ``error``.

    It is one when ``error`` is a TLS certificate that did not verify.

    Args:
        error: What the fetch raised.
        url: The URL fetched; the message masks its credentials.

    Returns:
        The error naming the URL, the server whose certificate failed when a
        redirect led to another one, and why the certificate did not verify.
        It names the settings that trust a private CA or, when they are in
        use, says that only the CAs in OPAL_CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE
        are trusted. None when ``error`` is any other failure.
    """
    failed = _failed_verification(error)
    if failed is None:
        return None
    verification, server = failed
    reason = verification.verify_message or verification.reason or str(verification)
    whose = "the server's TLS certificate"
    if server is not None:
        fetched = URL(url)
        if server != f"{fetched.raw_host}:{fetched.port}":
            whose = f"the TLS certificate of {server}"
    return FetchCertificateError(
        f"Fetching {redact_url(url)} failed, not retried: {whose} did not verify "
        f"({reason}). {_trust_advice(whose)}"
    )


def _too_large(url: str, size: str, limit: int) -> FetchedResponseTooLargeError:
    return FetchedResponseTooLargeError(
        f"Refused the response from {redact_url(url)}: {size}, more than "
        f"OPAL_HTTP_FETCHER_MAX_RESPONSE_BYTES ({limit} bytes)"
    )


async def read_limited_body(
    response: aiohttp.ClientResponse | httpx.Response,
    url: str,
    limit: int,
    *,
    on_chunk: Callable[[], None] | None = None,
) -> bytes:
    """Reads a response body, decompressed, up to ``limit`` bytes.

    A Content-Length above the limit is refused before reading, and a body
    that grows past it while it is read is refused at that point, so it is
    never held whole in memory. The response is released (aiohttp) or
    closed (a streamed httpx response) either way.

    Args:
        response: the response, its body not yet read.
        url: the requested URL, named (masked) in the error.
        limit: the most bytes to read; 0 or less for no limit.
        on_chunk: called with each part of the body that comes.

    Returns:
        The decompressed body.

    Raises:
        FetchedResponseTooLargeError: if the body is larger than the limit.
    """
    try:
        declared = response.headers.get("Content-Length", "")
        if limit > 0 and declared.isdigit() and int(declared) > limit:
            raise _too_large(url, f"Content-Length {declared}", limit)
        chunks: AsyncIterator[bytes] = (
            response.aiter_bytes()
            if isinstance(response, httpx.Response)
            else response.content.iter_chunked(_READ_CHUNK_BYTES)
        )
        body = bytearray()
        async for chunk in chunks:
            body += chunk
            if on_chunk is not None:
                on_chunk()
            if limit > 0 and len(body) > limit:
                raise _too_large(url, f"over {limit} bytes", limit)
        return bytes(body)
    finally:
        if isinstance(response, httpx.Response):
            await response.aclose()
        else:
            response.release()


def aiohttp_body_encoding(response: aiohttp.ClientResponse) -> str:
    """The encoding ClientResponse.get_encoding gives a body: the charset if known, else utf-8."""
    charset = response.charset
    if charset is not None and charset:
        try:
            return codecs.lookup(charset).name
        except LookupError:
            pass
    return "utf-8"


def decode_aiohttp_json(response: aiohttp.ClientResponse, body: bytes) -> Any:  # noqa: ANN401  # any JSON, as json.loads gives it
    """Decodes a body read by read_limited_body as ClientResponse.json() would.

    A JSON content type is required, and an empty body is None.
    """
    content_type = response.headers.get("Content-Type", "").lower()
    if not _JSON_CONTENT_TYPE.match(content_type):
        raise aiohttp.ContentTypeError(
            response.request_info,
            response.history,
            status=response.status,
            message=f"Attempt to decode JSON with unexpected mimetype: {content_type}",
            headers=response.headers,
        )
    stripped = body.strip()
    if not stripped:
        return None
    return json.loads(stripped.decode(aiohttp_body_encoding(response)))


async def read_limited_json(response: aiohttp.ClientResponse, url: str, limit: int) -> Any:  # noqa: ANN401  # any JSON, as json.loads gives it
    """ClientResponse.json(), reading at most ``limit`` bytes (see read_limited_body)."""
    return decode_aiohttp_json(response, await read_limited_body(response, url, limit))
