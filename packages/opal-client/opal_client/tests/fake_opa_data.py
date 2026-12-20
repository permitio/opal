"""OPA's data API over a document in memory, for tests of what the client's writes leave in OPA."""

import asyncio
import json
from copy import deepcopy
from typing import Any, Literal
from urllib.parse import unquote

from aiohttp import web


class _RefusedError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"answered with status {status}")
        self.status = status


class FakeOpaData:
    """Answers a PUT, a PATCH and a DELETE of ``/v1/data`` as OPA does.

    A PUT replaces everything at its path, and makes the objects above it that are missing. A
    PATCH is applied whole or not at all. A path that is not there, or that is under a value that
    is no document, is answered 404.
    """

    def __init__(self) -> None:
        self.data: dict[str, Any] = {}
        #: The method and the path of each write, as they came.
        self.writes: list[tuple[str, str]] = []
        #: What the next writes meet. "down" answers 503 and writes nothing, "lost" writes and
        #: then answers 503, and "held" waits for ``release`` before it writes.
        self.faults: list[Literal["down", "lost", "held"] | None] = []
        self.holding = asyncio.Event()
        self.release = asyncio.Event()

    def add_routes(self, app: web.Application) -> None:
        for method in ("PUT", "PATCH", "DELETE"):
            app.router.add_route(method, "/v1/data{path:.*}", self._answer)

    async def _answer(self, request: web.Request) -> web.Response:
        path = request.raw_path.removeprefix("/v1/data")
        body = await request.text()
        self.writes.append((request.method, path))
        fault = self.faults.pop(0) if self.faults else None
        if fault == "down":
            return web.json_response({}, status=503)
        if fault == "held":
            self.holding.set()
            await self.release.wait()
        # the document is under a key of its own, so that its root is written like any other path
        root = {"data": deepcopy(self.data)}
        try:
            if request.method == "PUT":
                is_new_only = request.headers.get("If-None-Match") == "*"
                if not _put(root, _keys(path), json.loads(body), only_if_absent=is_new_only):
                    return web.Response(status=304)
            elif request.method == "DELETE":
                _apply(root, "remove", _keys(path))
            else:
                for action in json.loads(body):
                    _apply(
                        root,
                        action["op"],
                        _action_keys(path, action["path"]),
                        action.get("value"),
                    )
        except _RefusedError as refused:
            return web.json_response({"code": "refused"}, status=refused.status)
        if not isinstance(root.get("data"), dict):
            return web.json_response({"code": "refused"}, status=400)
        self.data = root["data"]
        return web.json_response({}, status=503) if fault == "lost" else web.Response(status=204)


def _keys(path: str) -> list[str]:
    trimmed = path.strip("/")
    return ["data", *(unquote(key) for key in trimmed.split("/"))] if trimmed else ["data"]


def _action_keys(path: str, action_path: str) -> list[str]:
    keys = _keys(f"{path.strip('/')}/{action_path.strip('/')}")
    return [key.replace("~1", "/").replace("~0", "~") for key in keys]


def _index(items: list[Any], key: str) -> int:
    if not key.isdigit() or int(key) >= len(items):
        raise _RefusedError(404)
    return int(key)


def _put(root: dict[str, Any], keys: list[str], value: object, *, only_if_absent: bool) -> bool:
    """Puts the value at the path, and returns whether it did."""
    parent: Any = root
    for key in keys[:-1]:
        if isinstance(parent, dict):
            parent = parent.setdefault(key, {})
        elif isinstance(parent, list):
            parent = parent[_index(parent, key)]
        else:
            raise _RefusedError(404)
    if only_if_absent and isinstance(parent, dict) and keys[-1] in parent:
        return False
    _write(parent, "add", keys[-1], value)
    return True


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
