"""OPAL_API_DOCS_ENABLED on the client, and the API docs pages it serves.

The same variable as the server's: true (the default) serves /docs,
/redoc and /openapi.json, which need no token and map every route; false
serves none of them (404). The other routes are unchanged.

The two pages load their scripts and stylesheet from an exact version, with
an integrity value, so the browser runs only the file that was checked when
the version was pinned. They load nothing else from another host (no web
font, no favicon, images only from their own host).
"""

import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from opal_client.client import OpalClient
from opal_client.config import opal_client_config
from opal_common.config import opal_common_config

DOCS_ROUTES = ["/docs", "/redoc", "/openapi.json"]
PAGES = ["/docs", "/redoc"]
REDOC_JS = "https://cdn.jsdelivr.net/npm/redoc@2.5.4/bundles/redoc.standalone.js"
SWAGGER_UI = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.36.0"
SRI_SHA384 = re.compile(r"sha384-[A-Za-z0-9+/]{64}")


class _Tags(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))


def _tags(page: str) -> list[tuple[str, dict[str, str | None]]]:
    parser = _Tags()
    parser.feed(page)
    return parser.tags


def _scripts(page: str) -> list[str | None]:
    return [a["src"] for tag, a in _tags(page) if tag == "script" and "src" in a]


def _stylesheets(page: str) -> list[str | None]:
    return [
        a.get("href")
        for tag, a in _tags(page)
        if tag == "link" and a.get("rel") == "stylesheet"
    ]


def _loaded_tags(page: str) -> list[dict[str, str | None]]:
    return [
        attrs
        for tag, attrs in _tags(page)
        if (tag == "script" and "src" in attrs)
        or (tag == "link" and attrs.get("rel") == "stylesheet")
    ]


def _api(monkeypatch, docs_enabled: bool, root_path: str = "") -> TestClient:
    monkeypatch.setattr(opal_common_config, "AUTH_PUBLIC_KEY", None)
    monkeypatch.setattr(
        opal_client_config, "API_DOCS_ENABLED", docs_enabled, raising=False
    )
    client = OpalClient(
        inline_opa_enabled=False, data_updater=False, policy_updater=False
    )
    return TestClient(client.app, root_path=root_path)


def _page(monkeypatch, path: str, root_path: str = "") -> str:
    response = _api(monkeypatch, True, root_path).get(path)
    assert response.status_code == 200
    return response.text


def test_the_docs_are_on_by_default():
    assert opal_client_config.API_DOCS_ENABLED is True


@pytest.mark.parametrize("route", DOCS_ROUTES)
def test_the_docs_are_served_when_enabled(monkeypatch, route):
    assert _api(monkeypatch, True).get(route).status_code == 200


@pytest.mark.parametrize("route", DOCS_ROUTES)
def test_no_docs_are_served_when_disabled(monkeypatch, route):
    assert _api(monkeypatch, False).get(route).status_code == 404


def test_other_routes_are_served_when_the_docs_are_disabled(monkeypatch):
    api = _api(monkeypatch, False)

    assert api.get("/callbacks").status_code == 200
    assert api.get("/policy-store/config").status_code == 200


def test_the_redoc_page_loads_an_exact_redoc_version(monkeypatch):
    assert _scripts(_page(monkeypatch, "/redoc")) == [REDOC_JS]


def test_the_swagger_page_loads_an_exact_swagger_ui_version(monkeypatch):
    page = _page(monkeypatch, "/docs")
    assert _scripts(page) == [f"{SWAGGER_UI}/swagger-ui-bundle.js"]
    assert _stylesheets(page) == [f"{SWAGGER_UI}/swagger-ui.css"]


@pytest.mark.parametrize("path", PAGES)
def test_each_script_and_stylesheet_carries_an_integrity_value(monkeypatch, path):
    loaded = _loaded_tags(_page(monkeypatch, path))
    assert loaded
    for attrs in loaded:
        assert SRI_SHA384.fullmatch(attrs.get("integrity") or ""), attrs
        assert attrs.get("crossorigin") == "anonymous", attrs


@pytest.mark.parametrize("path", PAGES)
def test_the_pages_load_nothing_from_another_host(monkeypatch, path):
    urls = [
        value
        for _, attrs in _tags(_page(monkeypatch, path))
        for name, value in attrs.items()
        if name in ("src", "href") and value and urlsplit(value).netloc
    ]
    assert {urlsplit(url).netloc for url in urls} == {"cdn.jsdelivr.net"}


@pytest.mark.parametrize("path", PAGES)
def test_the_pages_take_images_only_from_their_own_host(monkeypatch, path):
    """ReDoc's script fetches a badge image from its maker's CDN at run time,
    which no tag of the page names; the page's policy refuses it."""
    policies = [
        attrs.get("content") or ""
        for tag, attrs in _tags(_page(monkeypatch, path))
        if tag == "meta"
        and (attrs.get("http-equiv") or "").lower() == "content-security-policy"
    ]
    directives = [d.split() for policy in policies for d in policy.split(";")]
    assert ["img-src", "'self'", "data:"] in directives


@pytest.mark.parametrize("path", PAGES)
def test_the_openapi_url_follows_root_path(monkeypatch, path):
    assert "/opal/openapi.json" in _page(monkeypatch, path, root_path="/opal")
