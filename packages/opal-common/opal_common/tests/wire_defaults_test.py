"""OmitNewFieldsWhenDefaultMixin: a field added after the pydantic v1 wire
contract stays off the wire while it holds its default, and appears once set.

See tests/wire_compat/README.md ("New opt-in fields: absent while default").
"""

import json
from typing import ClassVar, Optional, Set

from opal_common.fetcher.conditional import CacheValidators
from opal_common.fetcher.events import FetchEvent, coerce_config_model_to_dict
from opal_common.fetcher.providers.http_fetch_provider import HttpFetcherConfig
from opal_common.schemas.data import DataSourceEntry
from opal_common.schemas.wire_defaults import OmitNewFieldsWhenDefaultMixin


class _Base(OmitNewFieldsWhenDefaultMixin):
    _omit_when_default_fields: ClassVar[Set[str]] = {"new_flag"}

    old: int = 1
    new_flag: bool = False


class _Child(_Base):
    _omit_when_default_fields: ClassVar[Set[str]] = {"new_list"}

    new_list: Optional[list] = None


def test_new_field_absent_while_default_in_both_modes():
    model = _Base()
    assert model.model_dump() == {"old": 1}
    assert json.loads(model.model_dump_json()) == {"old": 1}


def test_new_field_present_once_set():
    model = _Base(new_flag=True)
    assert model.model_dump() == {"old": 1, "new_flag": True}
    assert json.loads(model.model_dump_json()) == {"old": 1, "new_flag": True}


def test_old_fields_stay_even_when_default():
    assert "old" in _Base().model_dump()


def test_field_sets_are_the_union_across_the_mro():
    assert _Child().model_dump() == {"old": 1}
    assert _Child(new_flag=True, new_list=[1]).model_dump() == {
        "old": 1,
        "new_flag": True,
        "new_list": [1],
    }


def test_a_dump_round_trips():
    for model in (_Child(), _Child(new_flag=True, new_list=[1])):
        assert _Child.model_validate_json(model.model_dump_json()) == model


def test_http_fetcher_config_keeps_the_v1_wire_while_off():
    dumped = json.loads(HttpFetcherConfig().model_dump_json())
    assert "conditional_requests" not in dumped


def test_http_fetcher_config_with_the_flag_on():
    config = HttpFetcherConfig(conditional_requests=True)
    dumped = json.loads(config.model_dump_json())
    assert dumped["conditional_requests"] is True
    assert HttpFetcherConfig.model_validate(dumped).conditional_requests is True


def test_the_dict_model_path_omits_the_default():
    """coerce_config_model_to_dict uses dict(model), which bypasses the
    serializer: DataSourceEntry(config=HttpFetcherConfig(...)) must not carry
    the new field while it is off."""
    off = DataSourceEntry(url="https://example.com/data", config=HttpFetcherConfig())
    assert "conditional_requests" not in off.config
    assert "conditional_requests" not in json.loads(off.model_dump_json())["config"]

    on = DataSourceEntry(
        url="https://example.com/data",
        config=HttpFetcherConfig(conditional_requests=True),
    )
    assert on.config["conditional_requests"] is True
    wire = json.loads(on.model_dump_json())
    assert wire["config"]["conditional_requests"] is True
    # what a client reads back from the wire enables the option again
    assert HttpFetcherConfig.model_validate(wire["config"]).conditional_requests


def test_coerce_keeps_other_fields_as_dict_model_did():
    config = HttpFetcherConfig(headers={"Authorization": "x"}, is_json=False)
    coerced = coerce_config_model_to_dict(DataSourceEntry, config)
    assert coerced == {
        k: v for k, v in dict(config).items() if k != "conditional_requests"
    }


def test_fetch_event_validators_on_the_wire_only_once_set():
    event = FetchEvent(fetcher="HttpFetchProvider", url="https://example.com/data")
    assert "validators" not in json.loads(event.model_dump_json())

    event = FetchEvent(
        fetcher="HttpFetchProvider",
        url="https://example.com/data",
        validators=CacheValidators(etag='"v1"'),
    )
    wire = json.loads(event.model_dump_json())
    assert wire["validators"] == {"etag": '"v1"', "last_modified": None}
    assert FetchEvent.model_validate(wire).validators.etag == '"v1"'
