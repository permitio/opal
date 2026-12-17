# ruff: noqa: INP001  # engine/tests has no __init__.py (outside this change)
from pathlib import Path

from opal_common.engine.paths import is_data_module, is_policy_module


def test_is_data_module() -> None:
    """Test is_data_module() on different paths."""
    # files that are named data.json are data modules
    assert is_data_module(Path("data.json")) is True
    assert is_data_module(Path("some/dir/to/data.json")) is True

    # json files that are not named data.json are not data modules
    assert is_data_module(Path("other.json")) is False
    assert is_data_module(Path("some/dir/to/other.json")) is False

    # files with other extensions are not data modules
    assert is_data_module(Path("data.txt")) is False

    # directories are not data modules
    assert is_data_module(Path()) is False
    assert is_data_module(Path("some/dir/to")) is False


def test_is_policy_module() -> None:
    """Test is_policy_module() on different paths."""
    # files with rego extension are rego modules
    assert is_policy_module(Path("some/dir/to/file.rego")) is True
    assert is_policy_module(Path("rbac.rego")) is True

    # files with other extensions are not rego modules
    assert is_policy_module(Path("rbac.json")) is False

    # directories are not data modules
    assert is_policy_module(Path()) is False
    assert is_policy_module(Path("some/dir/to")) is False
