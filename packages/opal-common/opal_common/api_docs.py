"""The API docs pages of opal-server and opal-client: /docs and /redoc.

Each page loads its script and stylesheet from the CDN at an exact version,
with the file's SHA-384 ``integrity`` value, so the browser runs only the
file that was checked when the version was pinned and refuses any other.
The pages load nothing else from another host: they name no web font and no
favicon, and take images only from their own host.

To move to a new version, take the file's hash from the CDN and from the
npm package's own file, which must agree:
``openssl dgst -sha384 -binary <file> | openssl base64 -A``.
"""

import html
import json
from dataclasses import dataclass
from typing import cast

# FastAPI reads the docs routes' annotations, and module_annotations_test evaluates those of
# every function defined at module level.
from fastapi import FastAPI, Request  # noqa: TC002  # see above
from fastapi.responses import HTMLResponse


@dataclass(frozen=True)
class PinnedAsset:
    """A file on the CDN, at an exact version, with its SHA-384 ``integrity`` value."""

    url: str
    integrity: str


_CDN = "https://cdn.jsdelivr.net/npm"

REDOC_JS = PinnedAsset(
    url=f"{_CDN}/redoc@2.5.4/bundles/redoc.standalone.js",
    integrity="sha384-w447zOpYfw/1Tv/5AK9NfHTlQIqE3RVR6KY62jCyy9zNDgO64cMwGGP1Fj0zJVf5",
)
SWAGGER_UI_JS = PinnedAsset(
    url=f"{_CDN}/swagger-ui-dist@5.36.0/swagger-ui-bundle.js",
    integrity="sha384-fUpRgC19yPykTqzdrUbdAg8NTiu16NEKf9U12J+IJWCg8/1mEI8f2+PEIz60Wyd+",
)
SWAGGER_UI_CSS = PinnedAsset(
    url=f"{_CDN}/swagger-ui-dist@5.36.0/swagger-ui.css",
    integrity="sha384-z/AtSaOHGn5MJ5auAHXUypohywlIWLBZo1jeGmhdpVIbCnFhxAH92cwdV41oyINc",
)

# An empty icon, so that the browser asks no host for a favicon.
_NO_FAVICON = '<link rel="icon" href="data:,">'

# ReDoc's script shows a badge image it fetches from its maker's CDN, and has
# no option to turn it off. The pages take images only from this host and
# data: URIs, so the browser refuses that fetch.
_IMAGES_FROM_THIS_HOST_ONLY = (
    '<meta http-equiv="Content-Security-Policy" content="img-src \'self\' data:">'
)


def _script_tag(asset: PinnedAsset) -> str:
    return (
        f'<script src="{asset.url}" integrity="{asset.integrity}" crossorigin="anonymous"></script>'
    )


def _stylesheet_tag(asset: PinnedAsset) -> str:
    return (
        f'<link rel="stylesheet" href="{asset.url}" integrity="{asset.integrity}"'
        ' crossorigin="anonymous">'
    )


def _json_in_script(value: object) -> str:
    """JSON that cannot end the inline ``<script>`` it is written into."""
    return json.dumps(value).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def swagger_ui_page(title: str, openapi_url: str) -> str:
    """The Swagger UI page for the OpenAPI document at ``openapi_url``."""
    config = {
        "url": openapi_url,
        "dom_id": "#swagger-ui",
        "layout": "BaseLayout",
        "deepLinking": True,
        "showExtensions": True,
        "showCommonExtensions": True,
    }
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
{_IMAGES_FROM_THIS_HOST_ONLY}
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
{_NO_FAVICON}
{_stylesheet_tag(SWAGGER_UI_CSS)}
</head>
<body>
<div id="swagger-ui"></div>
{_script_tag(SWAGGER_UI_JS)}
<script>
const config = {_json_in_script(config)};
config.presets = [SwaggerUIBundle.presets.apis];
SwaggerUIBundle(config);
</script>
</body>
</html>
"""


def redoc_page(title: str, openapi_url: str) -> str:
    """The ReDoc page for the OpenAPI document at ``openapi_url``."""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
{_IMAGES_FROM_THIS_HOST_ONLY}
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
{_NO_FAVICON}
<style>body {{ margin: 0; padding: 0; }}</style>
</head>
<body>
<noscript>ReDoc needs JavaScript to show the API docs.</noscript>
<redoc spec-url="{html.escape(openapi_url)}"></redoc>
{_script_tag(REDOC_JS)}
</body>
</html>
"""


def add_api_docs_pages(app: FastAPI) -> None:
    """Serve /docs (Swagger UI) and /redoc (ReDoc) for the app's OpenAPI document.

    The app must be created with FastAPI's own ``docs_url`` and
    ``redoc_url`` off. Adds nothing when the app serves no OpenAPI document,
    that is when the API docs are switched off. The OpenAPI URL in each
    page follows the request's ``root_path``, as FastAPI's own pages do.
    """
    spec_path = app.openapi_url
    if spec_path is None:
        return

    def openapi_url(request: Request) -> str:
        # The ASGI specification makes root_path a str.
        root_path = cast("str", request.scope.get("root_path", ""))
        return root_path.rstrip("/") + spec_path

    @app.get("/docs", include_in_schema=False)
    async def swagger_ui_html(request: Request) -> HTMLResponse:
        page = swagger_ui_page(f"{app.title} - Swagger UI", openapi_url(request))
        return HTMLResponse(page)

    @app.get("/redoc", include_in_schema=False)
    async def redoc_html(request: Request) -> HTMLResponse:
        return HTMLResponse(redoc_page(f"{app.title} - ReDoc", openapi_url(request)))
