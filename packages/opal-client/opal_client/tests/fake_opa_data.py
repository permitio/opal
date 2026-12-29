"""OPA's data and policy APIs in memory, for tests of what the client's writes leave in OPA."""

import asyncio
import json
import posixpath
import re
from copy import deepcopy
from typing import Any, Literal, cast
from urllib.parse import unquote

from aiohttp import web

type _Path = tuple[str, ...]


class _RefusedError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"answered with status {status}")
        self.status = status


class FakeOpaData:
    """Answers a PUT, a PATCH and a DELETE of ``/v1/data`` as OPA does.

    A PUT replaces everything at its path, and makes the objects above it that are missing. A
    PATCH is applied whole or not at all. A path that is not there, or that is under a value that
    is no document, is answered 404, and data at the path of a rule 400.

    Of ``/v1/query`` it knows the one query that the client makes, for the keys at a path, or at
    the paths in its input under it.
    """

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        #: The paths of the rules, which are among the keys that a query finds.
        self.rules: set[_Path] = set()
        #: The method and the path of each write, as they came.
        self.writes: list[tuple[str, str]] = []
        #: What the next writes meet. "down" answers 503 and writes nothing, "lost" writes and
        #: then answers 503, and "held" waits for ``release`` before it writes.
        self.faults: list[Literal["down", "lost", "held"] | None] = []
        self.holding = asyncio.Event()
        self.release = asyncio.Event()
        #: The statuses that the next queries are answered with, None for an answer. OPA's is 500
        #: for a rule that fails.
        self.query_failures: list[int | None] = []
        #: The bodies of the queries, as they came.
        self.queries: list[dict[str, Any]] = []

    def add_routes(self, app: web.Application) -> None:
        for method in ("PUT", "PATCH", "DELETE"):
            app.router.add_route(method, "/v1/data{path:.*}", self._answer)
        app.router.add_post("/v1/query", self._query)

    async def _query(self, request: web.Request) -> web.Response:
        body = await request.json()
        self.queries.append(body)
        failure = self.query_failures.pop(0) if self.query_failures else None
        if failure is not None:
            return web.json_response({"code": "internal_error"}, status=failure)
        query = body["query"]
        folders = cast("list[list[str]]", body.get("input", [[]]))
        under = "".join(f"[input[i][{index}]]" for index in range(len(folders[0])))
        keys_above = query.removeprefix("_ = data").removesuffix(f"{under}[key]")
        assert query == f"_ = data{keys_above}{under}[key]"
        above = cast("list[str]", json.loads(keys_above.replace('"]["', '","') or "[]"))
        rows = [
            {"i": index, "key": key} if "input" in body else {"key": key}
            for index, folder in enumerate(folders)
            for key in self._keys([*above, *folder])
        ]
        return web.json_response({"result": rows} if rows else {})

    def _keys(self, path: list[str]) -> list[object]:
        value: Any = self.data
        for key in path:
            value = value.get(key) if isinstance(value, dict) else None
        keys: list[object] = [*range(len(value))] if isinstance(value, list) else []
        if isinstance(value, dict):
            keys = [*value]
        return keys + [rule[len(path)] for rule in self.rules if [*rule[: len(path)]] == path]

    async def _answer(self, request: web.Request) -> web.Response:
        path = request.raw_path.removeprefix("/v1/data")
        body = await request.text()
        clean = posixpath.normpath(path) if path.strip("/") else ""
        if path != clean:
            moved = 301 if path.endswith("/") else 307
            return web.Response(status=moved, headers={"Location": f"/v1/data{clean}".rstrip("/")})
        self.writes.append((request.method, path))
        fault = self.faults.pop(0) if self.faults else None
        if fault == "down":
            return web.json_response({}, status=503)
        if fault == "held":
            self.holding.set()
            await self.release.wait()
        is_new_only = request.headers.get("If-None-Match") == "*"
        try:
            data = self._written(request.method, path, json.loads(body or "null"), is_new_only)
        except _RefusedError as refused:
            return web.json_response({"code": "refused"}, status=refused.status)
        self.data = data
        return web.json_response({}, status=503) if fault == "lost" else web.Response(status=204)

    def _written(self, method: str, path: str, body: object, is_new_only: bool) -> dict[str, Any]:  # noqa: FBT001
        """The data as the request leaves it."""
        # the document is under a key of its own, so that its root is written like any other path
        root = {"data": deepcopy(self.data)}
        if method == "PUT":
            _put(root, _keys(path), body, only_if_absent=is_new_only)
        elif method == "PATCH":
            _patch(root, path, body)
        elif path:
            _apply(root, "remove", _keys(path))
        else:
            raise _RefusedError(405)
        data = root.get("data")
        if not isinstance(data, dict) or any(_is_there(data, rule) for rule in self.rules):
            raise _RefusedError(400)
        return data


class FakeOpaPolicies:
    """Answers the policy API as OPA does, for modules of a few forms.

    OPA compiles all its modules at each write, and answers 400 when they do not compile: when one
    uses a package that none of them has (it must use a function of it), when two have the same
    ``default`` rule, and when a rule is at the path of data.
    """

    def __init__(self, data: FakeOpaData) -> None:
        self.modules: dict[str, str] = {}
        self._data = data

    def add_routes(self, app: web.Application) -> None:
        app.router.add_get("/v1/policies", self._list)
        app.router.add_get("/v1/policies/{id:.+}", self._get)
        app.router.add_put("/v1/policies/{id:.+}", self._put)
        app.router.add_delete("/v1/policies/{id:.+}", self._delete)

    async def _list(self, _request: web.Request) -> web.Response:
        return web.json_response(
            {"result": [{"id": name, "raw": raw} for name, raw in self.modules.items()]}
        )

    async def _get(self, request: web.Request) -> web.Response:
        name = _module_id(request)
        if name not in self.modules:
            return web.json_response({"code": "resource_not_found"}, status=404)
        return web.json_response({"result": {"id": name, "raw": self.modules[name]}})

    async def _put(self, request: web.Request) -> web.Response:
        return self._compile({**self.modules, _module_id(request): await request.text()})

    async def _delete(self, request: web.Request) -> web.Response:
        gone = _module_id(request)
        if gone not in self.modules:
            return web.json_response({"code": "resource_not_found"}, status=404)
        return self._compile({name: raw for name, raw in self.modules.items() if name != gone})

    def _compile(self, modules: dict[str, str]) -> web.Response:
        packages = {_package(raw) for raw in modules.values()}
        used = {
            tuple(name.split("."))
            for raw in modules.values()
            for name in re.findall(r"^import data\.(\S+)$", raw, re.MULTILINE)
        }
        rules = [
            (*_package(raw), name)
            for raw in modules.values()
            for name in re.findall(r"^default (\w+) :=", raw, re.MULTILINE)
        ]
        if (
            used - packages
            or len(set(rules)) < len(rules)
            or any(raw.rstrip().endswith(":=") for raw in modules.values())
            or any(_is_there(self._data.data, rule) for rule in rules)
        ):
            return web.json_response({"code": "invalid_parameter"}, status=400)
        self.modules = modules
        self._data.rules = set(rules)
        return web.json_response({})


def _module_id(request: web.Request) -> str:
    """The module's id as OPA reads it: the rest of the path as it was sent, percent-decoded."""
    return unquote(request.rel_url.raw_path.removeprefix("/v1/policies/"))


def _package(raw: str) -> _Path:
    return tuple(raw.split()[1].split("."))


def _is_there(document: object, path: _Path) -> bool:
    for key in path:
        if not isinstance(document, dict) or key not in document:
            return False
        document = document[key]
    return True


def _keys(path: str) -> list[str]:
    if re.search("%(?![0-9A-Fa-f]{2})", path):
        raise _RefusedError(400)
    trimmed = path.strip("/")
    return ["data", *(unquote(key) for key in trimmed.split("/"))] if trimmed else ["data"]


def _index(items: list[Any], key: str) -> int:
    if not key.isdigit() or int(key) >= len(items):
        raise _RefusedError(404)
    return int(key)


def _put(root: dict[str, Any], keys: list[str], value: object, *, only_if_absent: bool) -> None:
    """Puts the value at the path. In a list, it goes before the item that is there."""
    parent: Any = root
    for key in keys[:-1]:
        if isinstance(parent, dict):
            parent = parent.setdefault(key, {})
        elif isinstance(parent, list):
            parent = parent[_index(parent, key)]
        else:
            raise _RefusedError(404)
    if isinstance(parent, list):
        _index(parent, keys[-1])
    if only_if_absent and (isinstance(parent, list) or _is_there(parent, (keys[-1],))):
        raise _RefusedError(304)
    _write(parent, "add", keys[-1], value)


def _patch(root: dict[str, Any], path: str, actions: object) -> None:
    if not isinstance(actions, list):
        raise _RefusedError(400)
    for action in actions:
        if action["op"] not in {"add", "remove", "replace"}:
            raise _RefusedError(400)
        keys = _keys(f"{path}/{action.get('path', '').strip('/')}")
        keys = [key.replace("~1", "/").replace("~0", "~") for key in keys]
        _apply(root, action["op"], keys, action.get("value"))


def _apply(root: dict[str, Any], op: str, keys: list[str], value: object = None) -> None:
    parent: Any = root
    for key in keys[:-1]:
        if isinstance(parent, dict) and key in parent:
            parent = parent[key]
        elif isinstance(parent, list):
            parent = parent[_index(parent, key)]
        else:
            raise _RefusedError(404)
    _write(parent, op, keys[-1], value)


def _write(parent: object, op: str, key: str, value: object) -> None:
    if isinstance(parent, dict):
        if op != "add" and key not in parent:
            raise _RefusedError(404)
        if op == "remove":
            del parent[key]
        else:
            parent[key] = value
    elif isinstance(parent, list):
        if op == "add" and key in {"-", str(len(parent))}:
            parent.append(value)
        elif op == "add":
            parent.insert(_index(parent, key), value)
        elif op == "remove":
            del parent[_index(parent, key)]
        else:
            parent[_index(parent, key)] = value
    else:
        raise _RefusedError(404)
