import ssl
from pathlib import Path

from opal_common.config import opal_common_config


def get_custom_ssl_context() -> ssl.SSLContext | None:
    """Potentially (if enabled), returns a custom ssl context that respect self-signed certificates.

    More accurately, may return an ssl context that respects a local CA
    as a valid issuer.
    """
    if not opal_common_config.CLIENT_SELF_SIGNED_CERTIFICATES_ALLOWED:
        return None

    ca_file: str | None = opal_common_config.CLIENT_SSL_CONTEXT_TRUSTED_CA_FILE

    # None when unset; an empty value is unset too.
    if not ca_file:
        return None

    ca_file_path = Path(ca_file).expanduser()
    if not ca_file_path.is_file():
        return None

    return ssl.create_default_context(cafile=str(ca_file_path))
