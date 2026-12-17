"""Realistic third-party fetch-provider shapes, written the way v1 taught.

Custom fetch providers are pydantic models that live OUTSIDE this repo, so the
population is unbounded and cannot be grepped. What we can do is characterise
it: take provider code written against pydantic v1 - the only way it could have
been written, since every released opal-common pins v1 - and see which shapes
still work under v2.

Each shape is built inside a function rather than at module import, because the
whole point is that some of them RAISE while the class is being defined (a bare
``@root_validator`` is the one hard break). A module-level definition would take
the sweep down with it.

Every shape returns a dict describing what happened, so the same file produces a
comparable matrix under either pydantic version. ``provider_conformance.py``
runs it; ``provider_conformance_test.py`` asserts the v2 column in CI.
"""

import warnings
from typing import TYPE_CHECKING, Any, cast

import pydantic
from opal_common.fetcher.events import FetcherConfig, FetchEvent
from pydantic import Field

if TYPE_CHECKING:
    from collections.abc import Callable

V1 = pydantic.VERSION.startswith("1.")


def _ok(**extra: Any) -> dict[str, Any]:
    return dict(status="ok", **extra)


def _broken(exc: BaseException, when: str) -> dict[str, Any]:
    return {
        "status": "broken",
        "when": when,  # "import" is the severe one: the provider cannot load
        "error": f"{type(exc).__name__}: {str(exc).splitlines()[0][:120]}",
    }


# --- shapes -----------------------------------------------------------------


def shape_optional_config_annotated() -> dict[str, Any]:
    """The correct form: ``Optional[X] = None``."""
    try:

        class Cfg(FetcherConfig):
            dsn: str | None = None

        class Ev(FetchEvent):
            fetcher: str = "P"
            config: Cfg | None = None  # ty: ignore[incompatible-attribute-override]  # the shape

    except Exception as exc:  # noqa: BLE001  # a class that fails to define is the result
        return _broken(exc, "import")

    try:
        empty = Ev(url="u")
        filled = Ev(url="u", config=Cfg(dsn="postgres://h/db"))
    except Exception as exc:  # noqa: BLE001  # a shape that fails to run is the result
        return _broken(exc, "runtime")
    # Built with a Cfg just above.
    filled_config = cast("Cfg", filled.config)
    return _ok(config_optional=empty.config is None, value=filled_config.dsn)


def shape_bare_config_default_none() -> dict[str, Any]:
    """``config: X = None`` without Optional - trap 1.

    v1 made a field with a ``None`` default implicitly optional. v2 does not, so
    the field becomes REQUIRED and constructing the event without it raises.
    """
    try:

        class Cfg(FetcherConfig):
            dsn: str = None  # ty: ignore[invalid-assignment]  # trap 1, the shape under test

        class Ev(FetchEvent):
            fetcher: str = "P"
            config: Cfg = None  # ty: ignore[incompatible-attribute-override, invalid-assignment]  # trap 1

    except Exception as exc:  # noqa: BLE001  # a class that fails to define is the result
        return _broken(exc, "import")

    try:
        event = Ev(url="u")
    except Exception as exc:  # noqa: BLE001  # a shape that fails to run is the result
        return _broken(exc, "runtime")
    return _ok(config_optional=event.config is None)


def shape_optional_without_default() -> dict[str, Any]:
    """``Optional[X]`` with NO default - the actual trap 1.

    Distinct from ``shape_bare_config_default_none``: an explicit ``= None`` is
    a default and stays optional under both versions. A BARE ``Optional[X]``
    defaulted to None in v1 and is REQUIRED in v2, so a provider whose config
    was constructible with no arguments stops being so.
    """
    try:

        class Cfg(FetcherConfig):
            dsn: str | None  # no default - this is the trap

    except Exception as exc:  # noqa: BLE001  # a class that fails to define is the result
        return _broken(exc, "import")

    try:
        built = Cfg()  # ty: ignore[missing-argument]  # trap 1: v1 defaulted dsn to None
    except Exception as exc:  # noqa: BLE001  # a shape that fails to run is the result
        return _broken(exc, "runtime")
    return _ok(constructible_with_no_args=True, value=built.dsn)


def shape_inner_class_config() -> dict[str, Any]:
    """An inner ``class Config`` instead of ``model_config``."""
    try:

        class Cfg(FetcherConfig):
            token: str | None = None

            class Config:
                allow_population_by_field_name = True
                use_enum_values = True

    except Exception as exc:  # noqa: BLE001  # a class that fails to define is the result
        return _broken(exc, "import")

    try:
        return _ok(value=Cfg(token="t").token)
    except Exception as exc:  # noqa: BLE001  # a shape that fails to run is the result
        return _broken(exc, "runtime")


def shape_v1_validator() -> dict[str, Any]:
    """``@validator`` rather than ``@field_validator``."""
    try:
        from pydantic import validator  # noqa: PLC0415  # ty: ignore[deprecated]  # the v1 shape under test

        class Cfg(FetcherConfig):
            port: int | None = None

            @validator("port")  # ty: ignore[deprecated]  # the v1 shape under test
            def _check(cls, v: int | None) -> int | None:  # noqa: N805  # v1 validators take cls
                if v is not None and v < 0:
                    msg = "port must be >= 0"
                    raise ValueError(msg)  # noqa: TRY301  # the validator's own raise
                return v

    except Exception as exc:  # noqa: BLE001  # a class that fails to define is the result
        return _broken(exc, "import")

    try:
        good = Cfg(port=5432).port
        try:
            Cfg(port=-1)
            enforced = False
        except Exception:  # noqa: BLE001  # the validator firing is the point
            enforced = True
    except Exception as exc:  # noqa: BLE001  # a shape that fails to run is the result
        return _broken(exc, "runtime")
    return _ok(value=good, validator_enforced=enforced)


def shape_bare_root_validator() -> dict[str, Any]:
    """A bare ``@root_validator`` - the one break that happens at IMPORT."""
    try:
        from pydantic import root_validator  # noqa: PLC0415  # ty: ignore[deprecated]  # the v1 shape under test

        class Cfg(FetcherConfig):
            a: str | None = None
            b: str | None = None

            @root_validator  # ty: ignore[deprecated, no-matching-overload]  # the v1 shape under test
            def _both_or_neither(cls, values: dict[str, Any]) -> dict[str, Any]:  # noqa: N805  # v1 validators take cls
                return values

    except Exception as exc:  # noqa: BLE001  # a class that fails to define is the result
        return _broken(exc, "import")

    try:
        return _ok(value=Cfg(a="x").a)
    except Exception as exc:  # noqa: BLE001  # a shape that fails to run is the result
        return _broken(exc, "runtime")


def shape_root_validator_pre_true() -> dict[str, Any]:
    """``@root_validator(pre=True)`` - the explicitly-parameterised form."""
    try:
        from pydantic import root_validator  # noqa: PLC0415  # ty: ignore[deprecated]  # the v1 shape under test

        class Cfg(FetcherConfig):
            a: str | None = None

            @root_validator(pre=True)  # ty: ignore[deprecated]  # the v1 shape under test
            def _normalise(cls, values: dict[str, Any]) -> dict[str, Any]:  # noqa: N805  # v1 validators take cls
                return values

    except Exception as exc:  # noqa: BLE001  # a class that fails to define is the result
        return _broken(exc, "import")

    try:
        return _ok(value=Cfg(a="x").a)
    except Exception as exc:  # noqa: BLE001  # a shape that fails to run is the result
        return _broken(exc, "runtime")


def shape_dict_based_parse_event() -> dict[str, Any]:
    """``parse_event`` built on ``.dict()``, as the tutorial showed."""
    try:

        class Cfg(FetcherConfig):
            dsn: str | None = None

        class Ev(FetchEvent):
            fetcher: str = "P"
            config: Cfg | None = None  # ty: ignore[incompatible-attribute-override]  # the shape

        def parse_event(event: FetchEvent) -> Ev:
            return Ev(**event.dict(exclude={"config"}), config=event.config)  # ty: ignore[deprecated]  # the v1 shape

    except Exception as exc:  # noqa: BLE001  # a class that fails to define is the result
        return _broken(exc, "import")

    try:
        base = FetchEvent(url="u", fetcher="P", config={"dsn": "d"})
        parsed = parse_event(base)
    except Exception as exc:  # noqa: BLE001  # a shape that fails to run is the result
        return _broken(exc, "runtime")
    return _ok(value=getattr(parsed.config, "dsn", None))


def shape_alias_only_config() -> dict[str, Any]:
    """A config populated only by alias - the silent-credential-loss case."""
    try:

        class Cfg(FetcherConfig):
            api_key: str | None = Field(None, alias="apiKey")

        class Ev(FetchEvent):
            fetcher: str = "P"
            config: Cfg | None = None  # ty: ignore[incompatible-attribute-override]  # the shape

    except Exception as exc:  # noqa: BLE001  # a class that fails to define is the result
        return _broken(exc, "import")

    try:
        event = Ev(url="u", config=Cfg(apiKey="SECRET"))
    except Exception as exc:  # noqa: BLE001  # a shape that fails to run is the result
        return _broken(exc, "runtime")
    # Built with a Cfg just above.
    config = cast("Cfg", event.config)
    return _ok(value=config.api_key, preserved=config.api_key == "SECRET")


def shape_subclassed_config_extra_field() -> dict[str, Any]:
    """A config subclass adding a field the declared type does not know."""
    try:

        class Base(FetcherConfig):
            dsn: str | None = None

        class Extended(Base):
            extra: str | None = None

        class Ev(FetchEvent):
            fetcher: str = "P"
            config: Base | None = None  # ty: ignore[incompatible-attribute-override]  # the shape

    except Exception as exc:  # noqa: BLE001  # a class that fails to define is the result
        return _broken(exc, "import")

    try:
        event = Ev(url="u", config=Extended(dsn="d", extra="keepme"))
    except Exception as exc:  # noqa: BLE001  # a shape that fails to run is the result
        return _broken(exc, "runtime")
    return _ok(
        value=getattr(event.config, "extra", None),
        preserved=getattr(event.config, "extra", None) == "keepme",
    )


def shape_config_model_where_dict_declared() -> dict[str, Any]:
    """Passing a config MODEL to the base event, whose field is a dict."""
    try:

        class Cfg(FetcherConfig):
            dsn: str | None = None

    except Exception as exc:  # noqa: BLE001  # a class that fails to define is the result
        return _broken(exc, "import")

    try:
        event = FetchEvent(url="u", fetcher="P", config=Cfg(dsn="d"))
    except Exception as exc:  # noqa: BLE001  # a shape that fails to run is the result
        return _broken(exc, "runtime")
    return _ok(value=(event.config or {}).get("dsn"))


SHAPES = {
    "optional_config_annotated": shape_optional_config_annotated,
    "bare_config_default_none": shape_bare_config_default_none,
    "optional_without_default": shape_optional_without_default,
    "inner_class_config": shape_inner_class_config,
    "v1_validator": shape_v1_validator,
    "bare_root_validator": shape_bare_root_validator,
    "root_validator_pre_true": shape_root_validator_pre_true,
    "dict_based_parse_event": shape_dict_based_parse_event,
    "alias_only_config": shape_alias_only_config,
    "subclassed_config_extra_field": shape_subclassed_config_extra_field,
    "config_model_where_dict_declared": shape_config_model_where_dict_declared,
}


def _run(shape: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Runs one shape, recording the warnings it raises instead of letting the caller's filters act.

    A v1 shape warns under v2 (PydanticDeprecatedSince20) and still works: under ``-W error`` the
    warning would raise and read as a break. The record lists each warning under ``warned``.
    """
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        record = shape()
    if caught:
        record["warned"] = sorted(
            {f"{w.category.__name__}: {str(w.message).splitlines()[0][:120]}" for w in caught}
        )
    return record


def run_all() -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for name, fn in SHAPES.items():
        try:
            out[name] = _run(fn)
        except Exception as exc:  # noqa: BLE001  # a shape must never kill the sweep
            out[name] = _broken(exc, "harness")
    return out


def shape_names() -> list[str]:
    return list(SHAPES)
