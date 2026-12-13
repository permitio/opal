import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from opal_common.authentication.signer import JWTSigner
from opal_common.start_refusal import refuse_to_start


class JwksStaticEndpoint:
    """Configure an endpoint on a fastapi app that serves the JSON Web Key Set
    file, ``jwks.json`` in the static directory, at the JWKS URL.

    The file lists every public key a token may be checked with: the signer's
    own (with its kid and alg when OPAL_AUTH_SIGNING_KID is set), then each key
    of OPAL_AUTH_VERIFICATION_KEYS with its kid and alg. Only that file is
    served, not the rest of the directory.
    """

    def __init__(
        self,
        signer: JWTSigner,
        jwks_url: str,
        jwks_static_dir: str,
    ):
        self._signer = signer
        self._jwks_url = Path(jwks_url)
        self._jwks_static_dir = Path(jwks_static_dir)

    def configure_app(self, app: FastAPI):
        """Write the JWKS file and add its route to ``app``.

        Raises:
            StartRefused: the file cannot be written; the refusal names
                OPAL_AUTH_JWKS_STATIC_DIR and is logged at ERROR.
        """
        jwks_contents = {}
        if self._signer.enabled:
            jwks_contents = self._signer.get_jwks()

        filename = self._jwks_static_dir / self._jwks_url.name
        try:
            self._jwks_static_dir.mkdir(parents=True, exist_ok=True)
            with open(filename, "w") as f:
                f.write(json.dumps(jwks_contents))
        except OSError as err:
            refuse_to_start(
                f"Cannot start: cannot write the JWKS file {filename}: {err}. Set "
                "OPAL_AUTH_JWKS_STATIC_DIR to a directory the server can write."
            )

        @app.api_route(
            str(self._jwks_url), methods=["GET", "HEAD"], include_in_schema=False
        )
        async def jwks() -> FileResponse:
            return FileResponse(filename, media_type="application/json")
