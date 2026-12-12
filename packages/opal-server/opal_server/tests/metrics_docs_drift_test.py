"""The monitoring page lists every DogStatsD metric the OPAL packages send, and no other.

An operator learns a metric's name, type and tags from the page's metric tables
(`| Metric | Type | Tags | What it counts |`). A metric the code sends that no row
names cannot be found, and a row for a name the code no longer sends leads a
monitor to a series that stays empty. Either side may be the one edited; the
other changes in the same commit.

The names the code sends are read from its source: the first argument of each
call to the metrics facade (`metrics.increment(...)`, `.gauge`, `.distribution`,
`.decrement`), a string literal or a module-level string constant. A call that
builds its name at run time is listed by hand in _BUILT_AT_RUN_TIME.
"""

import ast
import re
from pathlib import Path

import opal_server
import pytest

_REPO_ROOT = Path(opal_server.__file__).parents[3]
_PACKAGES = _REPO_ROOT / "packages"
_MDX = _REPO_ROOT / "documentation" / "docs" / "tutorials" / "monitoring_opal.mdx"

_FACADE_PACKAGE = "opal_common.monitoring"
_FACADE_MODULE = f"{_FACADE_PACKAGE}.metrics"
_KINDS = frozenset({"increment", "decrement", "gauge", "distribution"})

# The calls whose metric name is built at run time, by "<file>:<function>" (the
# file relative to packages/<package>/), with the names each sends. A new such call
# fails test_every_name_built_at_run_time_is_listed until it is listed here.
# git_repack_test.py checks git_repack, git_repack_seconds and git_pack_refs by name.
_BUILT_AT_RUN_TIME = {
    "opal_server/git_fetcher.py:_emit_repack_attempt": frozenset(
        {
            "opal_server.scopes.git_repack",
            "opal_server.scopes.git_repack_seconds",
            "opal_server.scopes.git_pack_refs",
            "opal_server.scopes.git_pack_refs_seconds",
        }
    ),
}


def _module_constants(tree: ast.Module) -> dict[str, str]:
    constants: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if (
            isinstance(target, ast.Name)
            and isinstance(value, ast.Constant)
            and isinstance(value.value, str)
        ):
            constants[target.id] = value.value
    return constants


def _facade_bindings(tree: ast.Module) -> tuple[set[str], set[str]]:
    """The expressions that name the metrics module in this file, and the local
    names bound to its functions, whatever form its import takes."""
    modules = {_FACADE_MODULE}
    functions: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == _FACADE_PACKAGE:
            for alias in node.names:
                if alias.name == "metrics":
                    modules.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == _FACADE_MODULE:
            for alias in node.names:
                if alias.name in _KINDS:
                    functions.add(alias.asname or alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == _FACADE_MODULE and alias.asname:
                    modules.add(alias.asname)
    return modules, functions


def _keyword(call: ast.Call, keyword: str) -> ast.expr | None:
    for passed in call.keywords:
        if passed.arg == keyword:
            return passed.value
    return None


class _MetricCalls(ast.NodeVisitor):
    def __init__(self, tree: ast.Module, where: str):
        self._constants = _module_constants(tree)
        self._modules, self._functions = _facade_bindings(tree)
        self._where = where
        self._enclosing = ["<module>"]
        self.names: set[str] = set()
        self.built_at_run_time: set[str] = set()

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._enclosing.append(node.name)
        self.generic_visit(node)
        self._enclosing.pop()

    visit_FunctionDef = _visit_function
    visit_AsyncFunctionDef = _visit_function

    def _sends_a_metric(self, call: ast.Call) -> bool:
        func = call.func
        if isinstance(func, ast.Attribute):
            return func.attr in _KINDS and ast.unparse(func.value) in self._modules
        return isinstance(func, ast.Name) and func.id in self._functions

    def visit_Call(self, node: ast.Call) -> None:
        if self._sends_a_metric(node):
            name = node.args[0] if node.args else _keyword(node, "metric")
            if isinstance(name, ast.Constant) and isinstance(name.value, str):
                self.names.add(name.value)
            elif isinstance(name, ast.Name) and name.id in self._constants:
                self.names.add(self._constants[name.id])
            else:
                self.built_at_run_time.add(f"{self._where}:{self._enclosing[-1]}")
        self.generic_visit(node)


def _scan_sources() -> tuple[set[str], set[str]]:
    """The metric names the packages' code sends, and the "<file>:<function>" of
    each call whose name is built at run time. Tests are not scanned."""
    names: set[str] = set()
    built_at_run_time: set[str] = set()
    for init in sorted(_PACKAGES.glob("*/*/__init__.py")):
        for path in sorted(init.parent.rglob("*.py")):
            relative = path.relative_to(init.parent.parent)
            if "tests" in relative.parts:
                continue
            tree = ast.parse(path.read_text(), str(path))
            calls = _MetricCalls(tree, relative.as_posix())
            calls.visit(tree)
            names |= calls.names
            built_at_run_time |= calls.built_at_run_time
    return names, built_at_run_time


def _documented_metrics(mdx: str) -> set[str]:
    """The names in the first column of the page's metric tables."""
    names: set[str] = set()
    in_metric_table = False
    for line in mdx.splitlines():
        if not line.startswith("|"):
            in_metric_table = False
            continue
        first_cell = line.strip("|").split("|")[0].strip()
        if first_cell == "Metric":
            in_metric_table = True
        elif in_metric_table:
            names |= set(re.findall(r"`([^`]+)`", first_cell))
    return names


def _require_checkout() -> None:
    """Fail, not skip, when a source checkout lacks the page or the packages."""
    if _MDX.exists() and _PACKAGES.is_dir():
        return
    in_checkout = (_REPO_ROOT / ".git").exists() or (
        _PACKAGES / "opal-server" / "setup.py"
    ).exists()
    if in_checkout:
        pytest.fail(
            f"{_MDX} or {_PACKAGES} is missing from this checkout: the monitoring "
            f"page or the packages moved. Update _MDX or _PACKAGES to the new place."
        )
    pytest.skip("not a source checkout (installed package)")


def _sent_metrics() -> set[str]:
    names, built_at_run_time = _scan_sources()
    for where in built_at_run_time:
        names |= _BUILT_AT_RUN_TIME.get(where, frozenset())
    return names


def test_the_scan_finds_metrics_the_code_sends():
    """A scan that finds nothing would report every row of the page as stale,
    pointing at the page when the scan is what broke."""
    _require_checkout()
    sent = _sent_metrics()
    for known in ("startup", "opal_server.scopes.git_op_failures"):
        assert known in sent, (
            f"the scan of {_PACKAGES} no longer finds `{known}`: did the metrics "
            f"facade ({_FACADE_MODULE}) move or get renamed? Update the scan."
        )


def test_the_page_parse_finds_metric_rows():
    """A parse that finds no table would report every metric as missing from
    the page, when the parse is what broke."""
    _require_checkout()
    known = "opal_server.scopes.git_op_failures"
    assert known in _documented_metrics(_MDX.read_text()), (
        f"no metric table row of {_MDX.name} names `{known}`: did the tables' "
        f"`| Metric |` header change? Update _documented_metrics."
    )


def test_every_name_built_at_run_time_is_listed():
    _require_checkout()
    _, built_at_run_time = _scan_sources()
    unlisted = sorted(built_at_run_time - _BUILT_AT_RUN_TIME.keys())
    assert not unlisted, (
        f"these functions send a metric whose name the scan cannot read (not a "
        f"string literal or a module-level constant): {unlisted}. Add the names "
        f"each sends to _BUILT_AT_RUN_TIME, and a row for each to {_MDX.name}."
    )
    stale = sorted(_BUILT_AT_RUN_TIME.keys() - built_at_run_time)
    assert not stale, (
        f"_BUILT_AT_RUN_TIME lists functions that no longer build a metric name at "
        f"run time: {stale}. Remove them."
    )


def test_every_metric_sent_has_a_row_on_the_monitoring_page():
    _require_checkout()
    missing = sorted(_sent_metrics() - _documented_metrics(_MDX.read_text()))
    assert not missing, (
        f"{len(missing)} metrics the packages send have no row in a metric table of "
        f"{_MDX.name}: {missing}. Add a row for each: its type, tags and what it "
        f"counts."
    )


def test_every_metric_on_the_monitoring_page_is_sent():
    _require_checkout()
    stale = sorted(_documented_metrics(_MDX.read_text()) - _sent_metrics())
    assert not stale, (
        f"{_MDX.name} has rows for metrics the packages no longer send: {stale}. "
        f"Remove the rows, or rename them to what the code sends now."
    )
