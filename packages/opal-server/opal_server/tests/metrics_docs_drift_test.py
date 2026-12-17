"""The monitoring page lists every DogStatsD metric and event the OPAL packages send, and no other.

It gives each with the type and the tags the code sends it with.

An operator learns a metric's name, type and tags from the page's metric tables
(`| Metric | Type | Tags | What it counts |`), and an event's title and tags from
its event tables (`| Event | Tags | Sent when |`). A metric the code sends that
no row names cannot be found, a row for a name the code no longer sends leads a
monitor to a series that stays empty, and a row with another type or other tags
leads to a monitor that never matches. Either side may be the one edited; the
other changes in the same commit.

What the code sends is read from its source, from each call to the metrics
facade (`metrics.increment(...)`, `.gauge`, `.distribution`, `.decrement`,
`.event`): the name (an event's title), its first argument, a string literal
or a module-level string constant; the type, from the function called; and
the tag names, the keys of its `tags` dict literal. A call that builds its name
at run time is listed by hand in _BUILT_AT_RUN_TIME, and one that builds its
tags at run time in _TAGS_BUILT_AT_RUN_TIME.
"""

import ast
import inspect
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, override

import opal_server
from opal_common.monitoring import metrics
from opal_server.git_fetcher import _emit_repack_attempt
from opal_server.tests.conftest import require_in_checkout

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    import pytest

_REPO_ROOT = Path(opal_server.__file__).parents[3]
_PACKAGES = _REPO_ROOT / "packages"
_MDX = _REPO_ROOT / "documentation" / "docs" / "tutorials" / "monitoring_opal.mdx"

_FACADE_PACKAGE = "opal_common.monitoring"
_FACADE_MODULE = f"{_FACADE_PACKAGE}.metrics"
# Each facade function, with the Type the page gives the metrics it sends: an
# event table has no Type column, and its rows are events.
_FACADE_FUNCTIONS = {
    "increment": "count",
    "decrement": "count",
    "gauge": "gauge",
    "distribution": "distribution",
    "event": "event",
}
_TABLE_KINDS = {"Metric": None, "Event": "event"}


def _parameters(function: str) -> list[str]:
    """The facade function's parameters: the first names what it sends."""
    return list(inspect.signature(getattr(metrics, function)).parameters)


# The calls whose metric name is built at run time, by "<file>:<function>" (the
# file relative to packages/<package>/), with the type and tag names of each name
# they send. A new such call fails test_every_name_built_at_run_time_is_listed
# until it is listed here; test_the_repack_names_built_at_run_time_are_listed
# checks this entry against what the function sends.
_BUILT_AT_RUN_TIME = {
    "opal_server/git_fetcher.py:_emit_repack_attempt": {
        "opal_server.scopes.git_repack": ("count", frozenset({"outcome"})),
        "opal_server.scopes.git_repack_seconds": (
            "distribution",
            frozenset({"outcome"}),
        ),
        "opal_server.scopes.git_pack_refs": ("count", frozenset({"outcome"})),
        "opal_server.scopes.git_pack_refs_seconds": (
            "distribution",
            frozenset({"outcome"}),
        ),
    },
}

# The calls whose tags are not a dict literal, by "<file>:<function>", with the
# tag names they send. A new such call fails
# test_every_call_with_tags_built_at_run_time_is_listed until it is listed here.
_TAGS_BUILT_AT_RUN_TIME = {
    "opal_server/health.py:emit_repo_fetch_metrics": frozenset({"repo", "shard"}),
}


@dataclass
class _Sent:
    """What the code sends under one name.

    That is the types of its calls, and the tag names of all of them together.
    """

    kinds: set[str] = field(default_factory=set)
    tags: set[str] = field(default_factory=set)

    def add(self, kinds: Iterable[str], tags: Iterable[str]) -> None:
        self.kinds.update(kinds)
        self.tags.update(tags)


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


def _bind_import_from(node: ast.ImportFrom, modules: set[str], functions: dict[str, str]) -> None:
    """Add the facade names a ``from ... import`` binds to ``modules`` and ``functions``."""
    if node.module == _FACADE_PACKAGE:
        for alias in node.names:
            if alias.name == "metrics":
                modules.add(alias.asname or alias.name)
    elif node.module == _FACADE_MODULE:
        for alias in node.names:
            if alias.name in _FACADE_FUNCTIONS:
                functions[alias.asname or alias.name] = alias.name


def _facade_bindings(tree: ast.Module) -> tuple[set[str], dict[str, str]]:
    """The expressions naming the metrics module in this file, and the names of its functions.

    The local names bound to its functions come with the function each names,
    whatever form its import takes.
    """
    modules = {_FACADE_MODULE}
    functions: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            _bind_import_from(node, modules, functions)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == _FACADE_MODULE and alias.asname is not None:
                    modules.add(alias.asname)
    return modules, functions


def _keyword(call: ast.Call, keyword: str) -> ast.expr | None:
    for passed in call.keywords:
        if passed.arg == keyword:
            return passed.value
    return None


def _argument(call: ast.Call, position: int, keyword: str) -> ast.expr | None:
    if len(call.args) > position:
        return call.args[position]
    return _keyword(call, keyword)


def _tag_names(tags: ast.expr | None) -> frozenset[str] | None:
    """The keys of a call's `tags` argument.

    None when the scan cannot read them (not a dict literal with string keys).
    """
    if tags is None or (isinstance(tags, ast.Constant) and tags.value is None):
        return frozenset()
    if isinstance(tags, ast.Dict):
        names = [
            key.value
            for key in tags.keys
            if isinstance(key, ast.Constant) and isinstance(key.value, str)
        ]
        if len(names) == len(tags.keys):
            return frozenset(names)
    return None


class _MetricCalls(ast.NodeVisitor):
    def __init__(self, tree: ast.Module, where: str) -> None:
        self._constants = _module_constants(tree)
        self._modules, self._functions = _facade_bindings(tree)
        self._where = where
        self._enclosing = ["<module>"]
        self.sent: dict[str, _Sent] = {}
        self.built_at_run_time: set[str] = set()
        self.tags_built_at_run_time: set[str] = set()

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._enclosing.append(node.name)
        self.generic_visit(node)
        self._enclosing.pop()

    @override
    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    @override
    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def _facade_function(self, call: ast.Call) -> str | None:
        """The facade function the call sends through, if it is one."""
        func = call.func
        if isinstance(func, ast.Attribute):
            if func.attr in _FACADE_FUNCTIONS and ast.unparse(func.value) in self._modules:
                return func.attr
            return None
        if isinstance(func, ast.Name):
            return self._functions.get(func.id)
        return None

    def _name(self, call: ast.Call, function: str) -> str | None:
        name = _argument(call, 0, _parameters(function)[0])
        if isinstance(name, ast.Constant) and isinstance(name.value, str):
            return name.value
        if isinstance(name, ast.Name):
            return self._constants.get(name.id)
        return None

    @override
    def visit_Call(self, node: ast.Call) -> None:
        function = self._facade_function(node)
        if function is not None:
            where = f"{self._where}:{self._enclosing[-1]}"
            kind = _FACADE_FUNCTIONS[function]
            name = self._name(node, function)
            tags_at = _parameters(function).index("tags")
            tags = _tag_names(_argument(node, tags_at, "tags"))
            if name is None:
                self.built_at_run_time.add(where)
            else:
                if tags is None:
                    self.tags_built_at_run_time.add(where)
                    tags = _TAGS_BUILT_AT_RUN_TIME.get(where, frozenset())
                self.sent.setdefault(name, _Sent()).add({kind}, tags)
        self.generic_visit(node)


@dataclass
class _Scan:
    """What the packages' code sends, by metric name.

    With the "<file>:<function>" of each call whose name, or whose tags, are
    built at run time.
    """

    sent: dict[str, _Sent] = field(default_factory=dict)
    built_at_run_time: set[str] = field(default_factory=set)
    tags_built_at_run_time: set[str] = field(default_factory=set)


def _scan_sources() -> _Scan:
    """Tests are not scanned."""
    scan = _Scan()
    for init in sorted(_PACKAGES.glob("*/*/__init__.py")):
        for path in sorted(init.parent.rglob("*.py")):
            relative = path.relative_to(init.parent.parent)
            if "tests" in relative.parts:
                continue
            tree = ast.parse(path.read_text(), str(path))
            calls = _MetricCalls(tree, relative.as_posix())
            calls.visit(tree)
            for name, sent in calls.sent.items():
                scan.sent.setdefault(name, _Sent()).add(sent.kinds, sent.tags)
            scan.built_at_run_time |= calls.built_at_run_time
            scan.tags_built_at_run_time |= calls.tags_built_at_run_time
    return scan


@dataclass(frozen=True)
class _Row:
    kind: str
    tags: str


def _metric_rows(mdx: str) -> dict[str, _Row]:
    """The rows of the page's metric and event tables, by each name in their first column.

    Each comes with its Type (`event` in an event table) and Tags cells.
    """
    rows: dict[str, _Row] = {}
    header: list[str] | None = None
    for line in mdx.splitlines():
        if not line.startswith("|"):
            header = None
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if cells[0] in _TABLE_KINDS:
            header = cells
        elif header is not None:
            named = dict(zip(header, cells, strict=False))
            kind = _TABLE_KINDS[header[0]] or named.get("Type", "")
            for name in re.findall(r"`([^`]+)`", cells[0]):
                rows[name] = _Row(kind, named.get("Tags", ""))
    return rows


def _documented_metrics(mdx: str) -> set[str]:
    """The names in the first column of the page's metric and event tables."""
    return set(_metric_rows(mdx))


def _documented_tags(name: str, rows: dict[str, _Row]) -> set[str]:
    """The tag names a row's Tags cell gives.

    That is the name each `<br/>`-separated part starts with, and those of the
    row an `as for `<metric>`` names.
    """
    tags: set[str] = set()
    for cell_part in rows[name].tags.split("<br/>"):
        part = cell_part.strip()
        same_as = re.fullmatch(r"as for `([^`]+)`", part)
        if same_as:
            short = same_as.group(1)
            others = [row for row in rows if row == short or row.endswith(f".{short}")]
            assert len(others) == 1, (
                f"the Tags of `{name}` in {_MDX.name} are as for `{short}`, which "
                f"names {len(others)} metric rows, not one: {others}"
            )
            tags |= _documented_tags(others[0], rows)
        elif part.startswith("`"):
            tags.add(part[1 : part.index("`", 1)])
    return tags


def _sent_metrics() -> dict[str, _Sent]:
    scan = _scan_sources()
    sent = scan.sent
    for where in scan.built_at_run_time:
        for name, (kind, tags) in _BUILT_AT_RUN_TIME.get(where, {}).items():
            sent.setdefault(name, _Sent()).add({kind}, tags)
    return sent


def test_every_name_built_at_run_time_is_listed() -> None:
    require_in_checkout(_MDX, _PACKAGES)
    built_at_run_time = _scan_sources().built_at_run_time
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


def _recording(
    sent: dict[str, tuple[str, frozenset[str]]], function: str, kind: str
) -> Callable[..., None]:
    signature = inspect.signature(getattr(metrics, function))
    name = _parameters(function)[0]

    def send(*args: Any, **kwargs: Any) -> None:
        call = signature.bind(*args, **kwargs).arguments
        sent[call[name]] = (kind, frozenset(call.get("tags") or ()))

    return send


def test_the_repack_names_built_at_run_time_are_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    """_BUILT_AT_RUN_TIME, written by hand, matches what the repack function sends.

    A name the function stopped sending would keep its row on the page, and
    pass the tests above.
    """
    sent: dict[str, tuple[str, frozenset[str]]] = {}
    for function, kind in _FACADE_FUNCTIONS.items():
        monkeypatch.setattr(metrics, function, _recording(sent, function, kind))

    for refs_only in (False, True):
        _emit_repack_attempt("ok", 1.0, refs_only=refs_only)

    listed = _BUILT_AT_RUN_TIME["opal_server/git_fetcher.py:_emit_repack_attempt"]
    assert sent == listed


def test_every_call_with_tags_built_at_run_time_is_listed() -> None:
    require_in_checkout(_MDX, _PACKAGES)
    built_at_run_time = _scan_sources().tags_built_at_run_time
    unlisted = sorted(built_at_run_time - _TAGS_BUILT_AT_RUN_TIME.keys())
    assert not unlisted, (
        f"these functions send a metric whose tags the scan cannot read (not a "
        f"dict literal with string keys): {unlisted}. Add the tag names they "
        f"send to _TAGS_BUILT_AT_RUN_TIME."
    )
    stale = sorted(_TAGS_BUILT_AT_RUN_TIME.keys() - built_at_run_time)
    assert not stale, (
        f"_TAGS_BUILT_AT_RUN_TIME lists functions that no longer build a metric's "
        f"tags at run time: {stale}. Remove them."
    )


def test_every_metric_sent_has_a_row_on_the_monitoring_page() -> None:
    require_in_checkout(_MDX, _PACKAGES)
    missing = sorted(_sent_metrics().keys() - _documented_metrics(_MDX.read_text()))
    assert not missing, (
        f"{len(missing)} metrics and events the packages send have no row in a "
        f"metric or event table of {_MDX.name}: {missing}. Add a row for each: its "
        f"type (a metric's), tags and what it counts."
    )


def test_every_metric_on_the_monitoring_page_is_sent() -> None:
    require_in_checkout(_MDX, _PACKAGES)
    stale = sorted(_documented_metrics(_MDX.read_text()) - _sent_metrics().keys())
    assert not stale, (
        f"{_MDX.name} has rows for metrics or events the packages no longer send: "
        f"{stale}. Remove the rows, or rename them to what the code sends now."
    )


def test_each_row_gives_the_type_and_tags_the_code_sends() -> None:
    require_in_checkout(_MDX, _PACKAGES)
    rows = _metric_rows(_MDX.read_text())
    wrong = []
    for name, sent in sorted(_sent_metrics().items()):
        if name not in rows:
            continue
        if sent.kinds != {rows[name].kind}:
            wrong.append(f"`{name}`: Type `{rows[name].kind}`, sent as {sorted(sent.kinds)}")
        documented = _documented_tags(name, rows)
        if sent.tags != documented:
            wrong.append(f"`{name}`: Tags {sorted(documented)}, sent with {sorted(sent.tags)}")
    assert not wrong, (
        f"{len(wrong)} rows of {_MDX.name} give another type or other tags than "
        f"the code sends: {wrong}. Make the row say what the code sends."
    )
