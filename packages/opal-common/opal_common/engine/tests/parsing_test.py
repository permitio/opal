import os
import sys

import pytest

# Add root opal dir to use local src as package for tests (i.e, no need for python -m pytest)
root_dir = os.path.abspath(
    os.path.join(
        os.path.dirname(__file__),
        os.path.pardir,
        os.path.pardir,
        os.path.pardir,
    )
)
sys.path.append(root_dir)

from opal_common.engine.parsing import get_rego_package


def test_can_extract_the_correct_package_name():
    """The different variations of package names (with real examples from opa
    playground)"""
    # package in first line, no dots
    source_rego = os.path.join(os.path.dirname(__file__), "fixtures/play.rego")
    with open(source_rego, "r") as f:
        contents = f.read()
        assert get_rego_package(contents) == "play"

    # package after comments, two part name
    source_rego = os.path.join(os.path.dirname(__file__), "fixtures/rbac.rego")
    with open(source_rego, "r") as f:
        contents = f.read()
        assert get_rego_package(contents) == "app.rbac"

    # package after comments, three part name
    source_rego = os.path.join(os.path.dirname(__file__), "fixtures/jwt.rego")
    with open(source_rego, "r") as f:
        contents = f.read()
        assert get_rego_package(contents) == "envoy.http.jwt"


def test_no_package_name_in_file():
    """Test no package name in module or invalid package."""
    # package line was removed
    source_rego = os.path.join(os.path.dirname(__file__), "fixtures/no-package.rego")
    with open(source_rego, "r") as f:
        contents = f.read()
        assert get_rego_package(contents) is None

    # package line with invalid contents
    source_rego = os.path.join(
        os.path.dirname(__file__), "fixtures/invalid-package.rego"
    )
    with open(source_rego, "r") as f:
        contents = f.read()
        assert get_rego_package(contents) is None

    # empty file
    assert get_rego_package("") is None


SYSTEM_LINE_IN_A_STRING = """# an app policy
{declaration}

doc := `
package system.authz
`
"""


@pytest.mark.parametrize(
    "declaration, package",
    [
        ("package app.rbac", "app.rbac"),
        ("package app.rbac  # owner: team-a", "app.rbac"),
        ("package app.my_policy", "app.my_policy"),
        ('package app["my-policy"]', 'app["my-policy"]'),
    ],
)
def test_only_the_package_declaration_names_the_package(declaration, package):
    """A later line that reads as a package declaration, as in a raw string, is
    not the module's package, whatever the declaration's form."""
    contents = SYSTEM_LINE_IN_A_STRING.format(declaration=declaration)

    assert get_rego_package(contents) == package


def test_a_module_whose_first_statement_is_not_a_package_has_none():
    contents = "import rego.v1\n\nmsg := `\npackage system.authz\n`\n"

    assert get_rego_package(contents) is None


def test_comments_blank_lines_and_spacing_before_the_package_are_skipped():
    contents = "\n# comment\n   \n  # another\npackage   system.log  # mask decisions\n"

    assert get_rego_package(contents) == "system.log"
