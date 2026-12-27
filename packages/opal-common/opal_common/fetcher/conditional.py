"""Conditional fetches: send the validators of the last fetch, and skip data that did not change.

A fetch provider is made for each fetch, so it keeps nothing between two of them: the caller
passes the validators it kept on the ``FetchEvent``, and gets the new ones back with the data. A
provider returns these types only for a fetch whose config asks for conditional requests, so a
caller that does not ask is not affected.
"""

from dataclasses import dataclass
from typing import Any, ClassVar

from opal_common.logging_utils.redaction import RedactedReprMixin
from pydantic import BaseModel, ConfigDict


class CacheValidators(RedactedReprMixin, BaseModel):
    """The validators a source sent with its data: its ``ETag`` and ``Last-Modified`` headers."""

    # a redirect may lead to a signed URL
    _redacted_url_fields: ClassVar[set[str]] = {"url"}
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    etag: str | None = None
    last_modified: str | None = None
    #: The URL a redirect led to, whose data they describe: they say nothing about the data at
    #: another one. None when the URL that was fetched answered itself.
    url: str | None = None

    def is_empty(self) -> bool:
        """Whether the source sent neither header, so that no request can be conditional."""
        return self.etag is None and self.last_modified is None

    def request_headers(self) -> dict[str, str]:
        """The headers of a request that the source answers with 304 while the data is the same."""
        headers = {}
        if self.etag is not None:
            headers["If-None-Match"] = self.etag
        if self.last_modified is not None:
            headers["If-Modified-Since"] = self.last_modified
        return headers


@dataclass(frozen=True)
class ValidatedData:
    """Fetched data, with the validators that came with it."""

    # the provider's own data type
    data: Any
    validators: CacheValidators


@dataclass(frozen=True)
class NotModified:
    """The source answered 304: the data did not change since the validators that were sent.

    It stands in place of the data, which a None would not: a fetch that brings None failed.
    """

    validators: CacheValidators
