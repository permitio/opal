"""The API docs pages that opal-server and opal-client serve: /docs and /redoc.

A floating version (``redoc@2``, ``swagger-ui-dist@5``) serves whatever the
CDN resolves it to on the day, so a page's script could change without a
change to OPAL. Each page loads its script and stylesheet from an exact
version, with an ``integrity`` value, so the browser runs only the file that
was checked when the version was pinned. The pages load nothing else from
another host (no web font, no favicon, images only from their own host).

Both apps serve the pages through ``add_api_docs_pages``; their own tests
check that they do, and that OPAL_API_DOCS_ENABLED switches them.
"""

import re
from html.parser import HTMLParser
from typing import TYPE_CHECKING, cast, override
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from opal_common.api_docs import add_api_docs_pages

if TYPE_CHECKING:
    import httpx

REDOC_JS = "https://cdn.jsdelivr.net/npm/redoc@2.5.4/bundles/redoc.standalone.js"
SWAGGER_UI = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.36.0"
SRI_SHA384 = re.compile(r"sha384-[A-Za-z0-9+/]{64}")
PAGES = ["/docs", "/redoc"]


class _Tags(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))


def _tags(page: str) -> list[tuple[str, dict[str, str | None]]]:
    parser = _Tags()
    parser.feed(page)
    return parser.tags


def _scripts(page: str) -> list[str | None]:
    return [a["src"] for tag, a in _tags(page) if tag == "script" and "src" in a]


def _stylesheets(page: str) -> list[str | None]:
    return [
        a.get("href") for tag, a in _tags(page) if tag == "link" and a.get("rel") == "stylesheet"
    ]


def _loaded_tags(page: str) -> list[dict[str, str | None]]:
    return [
        attrs
        for tag, attrs in _tags(page)
        if (tag == "script" and "src" in attrs)
        or (tag == "link" and attrs.get("rel") == "stylesheet")
    ]


def _app(openapi_url: str | None = "/openapi.json") -> FastAPI:
    """An app made as the server and the client make theirs.

    FastAPI's own pages off, and OPAL's added.
    """
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=openapi_url)
    add_api_docs_pages(app)
    return app


def _page(path: str, root_path: str = "") -> str:
    # starlette types TestClient against httpx2, which is not installed, so ty cannot see its
    # methods; at run time it is an httpx.Client.
    response = cast("httpx.Response", TestClient(_app(), root_path=root_path).get(path))
    assert response.status_code == 200
    return response.text


def test_the_redoc_page_loads_an_exact_redoc_version() -> None:
    assert _scripts(_page("/redoc")) == [REDOC_JS]


def test_the_swagger_page_loads_an_exact_swagger_ui_version() -> None:
    page = _page("/docs")
    assert _scripts(page) == [f"{SWAGGER_UI}/swagger-ui-bundle.js"]
    assert _stylesheets(page) == [f"{SWAGGER_UI}/swagger-ui.css"]


@pytest.mark.parametrize("path", PAGES)
def test_each_script_and_stylesheet_carries_an_integrity_value(path: str) -> None:
    loaded = _loaded_tags(_page(path))
    assert loaded
    for attrs in loaded:
        assert SRI_SHA384.fullmatch(attrs.get("integrity") or ""), attrs
        assert attrs.get("crossorigin") == "anonymous", attrs


@pytest.mark.parametrize("path", PAGES)
def test_the_pages_load_nothing_from_another_host(path: str) -> None:
    urls = [
        value
        for _, attrs in _tags(_page(path))
        for name, value in attrs.items()
        if name in ("src", "href") and value is not None and urlsplit(value).netloc
    ]
    assert {urlsplit(url).netloc for url in urls} == {"cdn.jsdelivr.net"}


@pytest.mark.parametrize("path", PAGES)
def test_the_pages_take_images_only_from_their_own_host(path: str) -> None:
    """ReDoc's script fetches a badge image from its maker's CDN at run time.

    No tag of the page names that image; the page's policy refuses it.
    """
    policies = [
        attrs.get("content") or ""
        for tag, attrs in _tags(_page(path))
        if tag == "meta" and (attrs.get("http-equiv") or "").lower() == "content-security-policy"
    ]
    directives = [d.split() for policy in policies for d in policy.split(";")]
    assert ["img-src", "'self'", "data:"] in directives


@pytest.mark.parametrize("path", PAGES)
def test_the_openapi_url_follows_root_path(path: str) -> None:
    assert "/opal/openapi.json" in _page(path, root_path="/opal")


@pytest.mark.parametrize("path", PAGES)
def test_the_root_path_is_escaped_in_the_page(path: str) -> None:
    page = _page(path, root_path='/x"></redoc><script>alert(1)</script>')
    assert "<script>alert(1)" not in page


@pytest.mark.parametrize("path", [*PAGES, "/openapi.json"])
def test_an_app_without_an_openapi_document_serves_no_page(path: str) -> None:
    assert TestClient(_app(openapi_url=None)).get(path).status_code == 404
