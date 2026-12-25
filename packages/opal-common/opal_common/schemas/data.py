from collections.abc import Iterator  # noqa: TC003  # inspect.signature evaluates signatures at runtime
from typing import Any, ClassVar, Self, override

from opal_common.fetcher.events import coerce_config_model_to_dict
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig
from opal_common.http_utils import redact_url
from opal_common.logger import logger
from opal_common.logging_utils.redaction import RedactedReprMixin
from opal_common.schemas.store import JSONPatchAction
from pydantic import (
    AnyHttpUrl,
    BaseModel,
    ConfigDict,
    Field,
    SerializeAsAny,
    ValidationInfo,
    field_validator,
    model_validator,
)

JsonableValue = list[JSONPatchAction] | list[Any] | dict[str, Any]


DEFAULT_DATA_TOPIC = "policy_data"

# The shortest periodic_update_interval, in seconds, a data source entry takes.
MIN_PERIODIC_UPDATE_INTERVAL = 1.0


class DataSourceEntry(RedactedReprMixin, BaseModel):
    """Data source configuration.

    Where client's should retrieve data from and how they should store it.
    """

    # ``config`` may carry fetcher auth (e.g. Authorization headers) and
    # ``data`` an inline payload - mask both in repr/str so they never leak into
    # logs (entries are frequently interpolated into log messages).
    _redacted_repr_fields: ClassVar[set[str]] = {"config", "data"}
    # ``url`` can embed credentials (``user:token@host`` / ``?token=``); strip
    # them via redact_url while keeping host/path visible for debugging.
    _redacted_url_fields: ClassVar[set[str]] = {"url"}
    # pydantic v2 renders the rejected input into a ValidationError's text
    # (``input_value=...``) - for these models, a config with its auth headers.
    model_config = ConfigDict(hide_input_in_errors=True)

    @field_validator("config", mode="before")
    @classmethod
    def _coerce_model_config(cls, value: object) -> object:
        """Accept a ``FetcherConfig`` where a plain ``dict`` is declared.

        ``DataSourceEntry(config=HttpFetcherConfig(...))`` is the pattern
        ``configure_external_data_sources.mdx`` tells integrators to use.
        """
        return coerce_config_model_to_dict(cls, value)

    @field_validator("data")
    @classmethod
    def validate_save_method(
        cls, value: JsonableValue | None, info: ValidationInfo
    ) -> JsonableValue | None:
        """Require save_method PUT or PATCH, and a JSON patch list as ``data`` with PATCH.

        No ``data`` means the patch is fetched from ``url``. The server sends such an
        entry on with ``"data": null``, which must pass like a missing field.
        """
        save_method = info.data.get("save_method")
        if save_method not in ["PUT", "PATCH"]:
            msg = "'save_method' must be either PUT or PATCH"
            raise ValueError(msg)
        if (
            save_method == "PATCH"
            and value is not None
            and (
                not isinstance(value, list)
                or not all(isinstance(elem, JSONPatchAction) for elem in value)
            )
        ):
            # NOTE: raise ValueError (not TypeError) - pydantic v2 only wraps
            # ValueError/AssertionError into a ValidationError, while v1 also
            # wrapped TypeError. This keeps the v1 caller contract.
            msg = "'data' must be of type JSON patch request when save_method is PATCH"
            raise ValueError(msg)
        return value

    # How to obtain the data
    url: str = Field(..., description="Url source to query for data")
    config: dict[Any, Any] | None = Field(
        None,
        description="Suggested fetcher configuration (e.g. auth or method) to fetch data with",
    )
    # How to catalog data
    topics: list[str] = Field([DEFAULT_DATA_TOPIC], description="topics the data applies to")
    # How to save the data
    # see https://www.openpolicyagent.org/docs/latest/rest-api/#data-api path is the path nested
    # under <OPA_SERVER>/<version>/data
    dst_path: str = Field("", description="OPA data api path to store the document at")
    save_method: str = Field(
        "PUT",
        description="Method used to write into OPA - PUT/PATCH, when using the PATCH method the "
        "data field should conform to the JSON patch schema defined in RFC "
        "6902(https://datatracker.ietf.org/doc/html/rfc6902#section-3)",
    )
    data: JsonableValue | None = Field(
        None,
        # ``JsonableValue`` is an ordered union: a JSON-patch list must win over
        # the catch-all ``List[Any]``. pydantic v2 defaults to "smart" union
        # mode, which would match ``List[Any]`` first and leave raw dicts -
        # breaking the ``isinstance(elem, JSONPatchAction)`` check below and the
        # PATCH save_method path. v1 semantics == left-to-right.
        union_mode="left_to_right",
        description="Data payload to embed within the data update (instead of having "
        "the client fetch it from the url).",
    )


class DataSourceEntryWithPollingInterval(DataSourceEntry):
    """A data source entry the server can have clients fetch again periodically."""

    # Periodic Update Interval
    # If set, tells OPAL server how frequently to send message to clients that they need to
    # refresh their data store from a data source
    # Time in Seconds
    periodic_update_interval: float | None = Field(
        None,
        description="Polling interval to refresh data from data source, in seconds "
        f"(at least {MIN_PERIODIC_UPDATE_INTERVAL:g})",
    )

    @field_validator("periodic_update_interval")
    @classmethod
    def _at_least_the_minimum(cls, value: float | None) -> float | None:
        """Raise an interval below ``MIN_PERIODIC_UPDATE_INTERVAL`` to it, with a warning.

        An interval that is not a number is raised too. opal-client fetches
        the entry again every interval, so 0 or a fraction of a second would
        have every client fetch in a tight loop. The config is not refused, so
        a client still loads one written before the minimum.
        """
        if value is None or value >= MIN_PERIODIC_UPDATE_INTERVAL:
            return value
        logger.warning(
            "periodic_update_interval {value} in a data source entry is raised to "
            "{minimum:g}: an interval must be at least 1 second",
            value=value,
            minimum=MIN_PERIODIC_UPDATE_INTERVAL,
        )
        return MIN_PERIODIC_UPDATE_INTERVAL


class DataSourceConfig(BaseModel):
    """Static list of Data Source Entries returned to client.

    Answers this question for the client: from where should i get the
    full picture of data i need? (as opposed to incremental data
    updates)
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    entries: list[DataSourceEntryWithPollingInterval] = Field(
        [], description="list of data sources and how to fetch from them"
    )

    @field_validator("entries", mode="before")
    @classmethod
    def _accept_base_entries(cls, value: object) -> object:
        """Accept plain ``DataSourceEntry`` instances in the list.

        ``DataSourceEntryWithPollingInterval`` is a strict superset of
        ``DataSourceEntry`` - it only adds the optional
        ``periodic_update_interval`` - and pydantic v1 validated a parent
        instance into the child by reading its fields. v2 requires an instance
        of the declared type or a mapping, which broke the
        ``DataSourceConfig(entries=[DataSourceEntry(...)])`` form used in
        ``configure_external_data_sources.mdx``. Flattening the parent is
        lossless; an instance that is already the child type is left alone.
        """
        if not isinstance(value, (list, tuple)):
            return value
        return [
            (
                dict(entry)
                if isinstance(entry, DataSourceEntry)
                and not isinstance(entry, DataSourceEntryWithPollingInterval)
                else entry
            )
            for entry in value
        ]


class ServerDataSourceConfig(RedactedReprMixin, BaseModel):
    """The OPAL server's data source configuration.

    As its data source configuration, the server can either hold:

    1) A static DataSourceConfig returned to all clients regardless of
    identity. If all clients need the same config, this is the way to
    go.

    2) An external url (external_source_url), to which the opal server
    redirects each client that requests its DataSourceConfig, with the JWT
    token identifying the client in the url's token query param (with
    OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH on, the server fetches the
    config there itself instead, sending the token in an Authorization:
    Bearer header). This option is good if each client must receive a
    different base data configuration, for example for a multi-tenant
    deployment.

    By providing the server that serves external_source_url the value of
    OPAL_AUTH_PUBLIC_KEY, that server can validate the JWT and get it's
    claims, in order to apply authorization and/or other conditions
    before returning the data sources relevant to said client.
    """

    _redacted_url_fields: ClassVar[set[str]] = {"external_source_url"}
    model_config = ConfigDict(hide_input_in_errors=True)

    config: DataSourceConfig | None = Field(
        None, description="static list of data sources and how to fetch from them"
    )
    external_source_url: AnyHttpUrl | None = Field(
        None,
        description="external url to serve data sources dynamically."
        " if set, the server redirects each client to this url for its data sources"
        " (or, with OPAL_DATA_CONFIG_EXTERNAL_SOURCE_FETCH on, gets them from it itself).",
    )

    @model_validator(mode="after")
    def check_passwords_match(self) -> Self:
        """Require exactly one of ``config`` and ``external_source_url``."""
        config, redirect_url = self.config, self.external_source_url
        if config is None and redirect_url is None:
            msg = "you must provide one of these fields: config, external_source_url"
            raise ValueError(msg)
        if config is not None and redirect_url is not None:
            msg = "you must provide ONLY ONE of these fields: config, external_source_url"
            raise ValueError(msg)
        return self


class CallbackEntry(RedactedReprMixin, BaseModel):
    """An entry in the callbacks register.

    this schema is used by the callbacks api
    """

    _redacted_url_fields: ClassVar[set[str]] = {"url"}
    model_config = ConfigDict(hide_input_in_errors=True)

    key: str | None = Field(None, description="unique id to identify this callback (optional)")
    url: str = Field(..., description="http/https url to call back on update")
    config: HttpFetcherConfig | None = Field(
        None,
        description="optional http config for the target url (i.e: http method, headers, etc)",
    )


class UpdateCallback(BaseModel):
    """Configuration of callbacks upon completion of a FetchEvent.

    Allows notifying other services on the update flow.

    Each callback is either a URL (str) or a tuple of a url and
    HttpFetcherConfig defining how to approach the URL
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    callbacks: list[str | tuple[str, HttpFetcherConfig]]

    @override
    def __repr_args__(self) -> Iterator[tuple[str | None, Any]]:
        # Callback urls can embed credentials; the configs mask their own fields.
        for key, value in super().__repr_args__():
            if key == "callbacks":
                yield (
                    key,
                    [
                        (
                            redact_url(callback)
                            if isinstance(callback, str)
                            else (redact_url(callback[0]), *callback[1:])
                        )
                        for callback in value
                    ],
                )
            else:
                yield key, value


class DataUpdate(BaseModel):
    """DataSources used as OPAL-server configuration Data update sent to clients."""

    model_config = ConfigDict(hide_input_in_errors=True)

    # a UUID to identify this update (used as part of an updates completion callback)
    id: str | None = None
    # ``SerializeAsAny`` because pydantic v2 serializes a nested model with the
    # DECLARED type's serializer, so a ``DataSourceEntryWithPollingInterval``
    # assigned here would silently lose ``periodic_update_interval``. v1
    # serialized the runtime instance and kept it. Do not drop the wrapper
    # without checking the wire form against a v1 peer.
    entries: SerializeAsAny[list[DataSourceEntry]] = Field(
        ..., description="list of related updates the OPAL client should perform"
    )
    reason: str | None = Field(None, description="Reason for triggering the update")
    # Configuration for how to notify other services on the status of Update
    callback: UpdateCallback = UpdateCallback(callbacks=[])


class DataEntryReport(BaseModel):
    """A report of the processing of a single DataSourceEntry."""

    model_config = ConfigDict(hide_input_in_errors=True)

    # ``SerializeAsAny`` for the same reason as ``DataUpdate.entries`` above -
    # and this is the one that reaches the wire, since the report is POSTed to
    # the callback URL by ``CallbacksReporter``.
    entry: SerializeAsAny[DataSourceEntry] = Field(..., description="The entry that was processed")
    # Was the entry successfully fetched
    fetched: bool | None = False
    # Was the entry successfully saved into the policy-data-store
    saved: bool | None = False
    # Hash of the returned data
    hash: str | None = None
    # The source answered a conditional fetch with "not modified", so the data in the store was
    # kept: fetched and saved are true, and hash is that of the data saved before. Left out of
    # a dump while false, so that the report's wire form stays as it was.
    not_modified: bool = Field(default=False, exclude_if=lambda value: not value)


class DataUpdateReport(BaseModel):
    """A report of the processing of a data update, one entry report per DataSourceEntry."""

    model_config = ConfigDict(hide_input_in_errors=True)

    # the UUID of the update this report is for
    update_id: str | None = None
    # Each DataSourceEntry and how it was processed
    reports: list[DataEntryReport]
    # in case this is a policy update, the new hash committed the policy store.
    policy_hash: str | None = None
    user_data: dict[str, Any] = {}
