"""A full policy bundle leaves OPA's ``system.*`` modules in place.

It removes every other module the bundle no longer has: which is which follows each
module's package declaration only.
"""

from opal_client.policy_store.opa_client import OpaClient

APP_MODULE_WITH_A_SYSTEM_LINE = """# owned by team-a
package app.my_policy  # rules for the app

banner := `
package system.authz
`
"""

SYSTEM_MODULE = "# OPA's authorization policy\npackage system.authz\n\nallow := true\n"


def _stored(modules: dict[str, str]) -> dict[str, list[dict[str, str]]]:
    """OPA's GET /v1/policies answer for these modules."""
    return {"result": [{"id": mid, "raw": raw} for mid, raw in modules.items()]}


def test_a_module_that_only_mentions_a_system_package_can_be_removed() -> None:
    stored = _stored({"app.rego": APP_MODULE_WITH_A_SYSTEM_LINE})

    removable = OpaClient._extract_modules_from_policies_json(stored)

    assert removable == {"app.rego": APP_MODULE_WITH_A_SYSTEM_LINE}


def test_a_system_module_is_kept() -> None:
    stored = _stored({"authz.rego": SYSTEM_MODULE, "app.rego": "package app\n"})

    removable = OpaClient._extract_modules_from_policies_json(stored)

    assert removable == {"app.rego": "package app\n"}
