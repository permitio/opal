import hashlib
import json
from dataclasses import astuple, dataclass
from typing import ClassVar

from opal_client.config import opal_client_config
from opal_client.policy_store.base_policy_store_client import (
    BasePolicyStoreClient,  # noqa: TC002  # inspect.signature() evaluates annotations
)
from opal_client.policy_store.schemas import PolicyStoreAuth, PolicyStoreTypes


class InvalidPolicyStoreTypeException(Exception):  # noqa: N818  # public exception name
    """The factory has no policy store client of the given type."""


@dataclass(frozen=True, repr=False)
class _Credentials:
    """What a policy store client authenticates with.

    Each value is the one given, or the configured one when none is
    given. ``repr=False`` keeps the values out of any repr.
    """

    auth_type: PolicyStoreAuth
    token: str | None
    oauth_client_id: str | None
    oauth_client_secret: str | None
    oauth_server: str | None
    tls_client_cert: str | None
    tls_client_key: str | None
    tls_ca: str | None

    @classmethod
    def resolve(
        cls,
        *,
        auth_type: PolicyStoreAuth | None = None,
        token: str | None = None,
        oauth_client_id: str | None = None,
        oauth_client_secret: str | None = None,
        oauth_server: str | None = None,
        tls_client_cert: str | None = None,
        tls_client_key: str | None = None,
        tls_ca: str | None = None,
    ) -> _Credentials:
        config = opal_client_config
        return cls(
            auth_type=auth_type or config.POLICY_STORE_AUTH_TYPE,
            token=token or config.POLICY_STORE_AUTH_TOKEN,
            oauth_client_id=oauth_client_id or config.POLICY_STORE_AUTH_OAUTH_CLIENT_ID,
            oauth_client_secret=(
                oauth_client_secret or config.POLICY_STORE_AUTH_OAUTH_CLIENT_SECRET
            ),
            oauth_server=oauth_server or config.POLICY_STORE_AUTH_OAUTH_SERVER,
            tls_client_cert=tls_client_cert or config.POLICY_STORE_TLS_CLIENT_CERT,
            tls_client_key=tls_client_key or config.POLICY_STORE_TLS_CLIENT_KEY,
            tls_ca=tls_ca or config.POLICY_STORE_TLS_CA,
        )


class PolicyStoreClientFactory:
    """Creates policy store clients by type, and caches them by type, URL and credentials."""

    CACHE: ClassVar[dict[str, BasePolicyStoreClient]] = {}

    @classmethod
    def get(
        cls,
        store_type: PolicyStoreTypes | None = None,
        url: str | None = None,
        *,
        save_to_cache: bool = True,
        token: str | None = None,
        auth_type: PolicyStoreAuth | None = None,
        oauth_client_id: str | None = None,
        oauth_client_secret: str | None = None,
        oauth_server: str | None = None,
    ) -> BasePolicyStoreClient:
        """Same as self.create() but with caching.

        A cached client is returned only to a caller that names the same
        store type, URL and credentials it was created with. An argument
        left unset means the configured value, as in create().

        Args:
            store_type (PolicyStoreTypes, optional): The type of policy-store to use.
                Defaults to opal_client_config.POLICY_STORE_TYPE.
            url (str, optional): the URL of the policy store.
                Defaults to opal_client_config.POLICY_STORE_URL.
            save_to_cache (bool, optional): Should the created value be saved to cache
                (To be obtained via the get method).
            token (str, optional): The policy store auth token.
                Defaults to opal_client_config.POLICY_STORE_AUTH_TOKEN.
            auth_type (PolicyStoreAuth, optional): How to authenticate to the policy store.
                Defaults to opal_client_config.POLICY_STORE_AUTH_TYPE.
            oauth_client_id (str, optional): The OAuth client id.
                Defaults to opal_client_config.POLICY_STORE_AUTH_OAUTH_CLIENT_ID.
            oauth_client_secret (str, optional): The OAuth client secret.
                Defaults to opal_client_config.POLICY_STORE_AUTH_OAUTH_CLIENT_SECRET.
            oauth_server (str, optional): The OAuth server URL.
                Defaults to opal_client_config.POLICY_STORE_AUTH_OAUTH_SERVER.

        Raises:
            InvalidPolicyStoreTypeException: Raised when the factory doesn't have a store-client
                matching the given type

        Returns:
            BasePolicyStoreClient: the policy store client interface
        """
        credentials = _Credentials.resolve(
            auth_type=auth_type,
            token=token,
            oauth_client_id=oauth_client_id,
            oauth_client_secret=oauth_client_secret,
            oauth_server=oauth_server,
        )
        key = cls.get_cache_key(
            store_type or opal_client_config.POLICY_STORE_TYPE,
            url or opal_client_config.POLICY_STORE_URL,
            credentials,
        )
        value = cls.CACHE.get(key, None)
        if value is None:
            return cls.create(
                store_type=store_type,
                url=url,
                save_to_cache=save_to_cache,
                token=token,
                auth_type=auth_type,
                oauth_client_id=oauth_client_id,
                oauth_client_secret=oauth_client_secret,
                oauth_server=oauth_server,
            )
        return value

    @classmethod
    def create(
        cls,
        store_type: PolicyStoreTypes | None = None,
        url: str | None = None,
        *,
        save_to_cache: bool = True,
        token: str | None = None,
        auth_type: PolicyStoreAuth | None = None,
        oauth_client_id: str | None = None,
        oauth_client_secret: str | None = None,
        oauth_server: str | None = None,
        data_updater_enabled: bool | None = None,
        policy_updater_enabled: bool | None = None,
        offline_mode_enabled: bool = False,
        tls_client_cert: str | None = None,
        tls_client_key: str | None = None,
        tls_ca: str | None = None,
    ) -> BasePolicyStoreClient:
        """Factory method - create a new policy store by type.

        Args:
            store_type (PolicyStoreTypes, optional): The type of policy-store to use.
                Defaults to opal_client_config.POLICY_STORE_TYPE.
            url (str, optional): the URL of the policy store.
                Defaults to opal_client_config.POLICY_STORE_URL.
            save_to_cache (bool, optional): Should the created value be saved to cache
                (To be obtained via the get method).
            token (str, optional): The policy store auth token.
                Defaults to opal_client_config.POLICY_STORE_AUTH_TOKEN.
            auth_type (PolicyStoreAuth, optional): How to authenticate to the policy store.
                Defaults to opal_client_config.POLICY_STORE_AUTH_TYPE.
            oauth_client_id (str, optional): The OAuth client id.
                Defaults to opal_client_config.POLICY_STORE_AUTH_OAUTH_CLIENT_ID.
            oauth_client_secret (str, optional): The OAuth client secret.
                Defaults to opal_client_config.POLICY_STORE_AUTH_OAUTH_CLIENT_SECRET.
            oauth_server (str, optional): The OAuth server URL.
                Defaults to opal_client_config.POLICY_STORE_AUTH_OAUTH_SERVER.
            data_updater_enabled (bool, optional): Whether the data updater runs.
                Defaults to opal_client_config.DATA_UPDATER_ENABLED.
            policy_updater_enabled (bool, optional): Whether the policy updater runs.
                Defaults to opal_client_config.POLICY_UPDATER_ENABLED.
            offline_mode_enabled (bool, optional): Whether offline mode is on; an OPA
                client then keeps a copy of its static data for the backup.
            tls_client_cert (str, optional): The client certificate for TLS auth.
                Defaults to opal_client_config.POLICY_STORE_TLS_CLIENT_CERT.
            tls_client_key (str, optional): The client key for TLS auth.
                Defaults to opal_client_config.POLICY_STORE_TLS_CLIENT_KEY.
            tls_ca (str, optional): The CA that signs the policy store's certificate.
                Defaults to opal_client_config.POLICY_STORE_TLS_CA.

        Raises:
            InvalidPolicyStoreTypeException: Raised when the factory doesn't have a store-client
                matching the given type

        Returns:
            BasePolicyStoreClient: the policy store client interface
        """
        # load defaults
        store_type = store_type or opal_client_config.POLICY_STORE_TYPE
        url = url or opal_client_config.POLICY_STORE_URL
        credentials = _Credentials.resolve(
            auth_type=auth_type,
            token=token,
            oauth_client_id=oauth_client_id,
            oauth_client_secret=oauth_client_secret,
            oauth_server=oauth_server,
            tls_client_cert=tls_client_cert,
            tls_client_key=tls_client_key,
            tls_ca=tls_ca,
        )
        data_updater_enabled = (
            data_updater_enabled
            if data_updater_enabled is not None
            else opal_client_config.DATA_UPDATER_ENABLED
        )
        policy_updater_enabled = (
            policy_updater_enabled
            if policy_updater_enabled is not None
            else opal_client_config.POLICY_UPDATER_ENABLED
        )

        res: BasePolicyStoreClient | None = None

        match store_type:
            case PolicyStoreTypes.OPA:
                from opal_client.policy_store.opa_client import (  # noqa: PLC0415  # loaded on first use
                    OpaClient,
                )

                res = OpaClient(
                    url,
                    opa_auth_token=credentials.token,
                    auth_type=credentials.auth_type,
                    oauth_client_id=credentials.oauth_client_id,
                    oauth_client_secret=credentials.oauth_client_secret,
                    oauth_server=credentials.oauth_server,
                    data_updater_enabled=data_updater_enabled,
                    policy_updater_enabled=policy_updater_enabled,
                    cache_policy_data=offline_mode_enabled,
                    tls_client_cert=credentials.tls_client_cert,
                    tls_client_key=credentials.tls_client_key,
                    tls_ca=credentials.tls_ca,
                )
            case PolicyStoreTypes.CEDAR:
                from opal_client.policy_store.cedar_client import (  # noqa: PLC0415  # loaded on first use
                    CedarClient,
                )

                res = CedarClient(
                    url,
                    cedar_auth_token=credentials.token,
                    auth_type=credentials.auth_type,
                    data_updater_enabled=data_updater_enabled,
                    policy_updater_enabled=policy_updater_enabled,
                )
            case PolicyStoreTypes.MOCK:
                from opal_client.policy_store.mock_policy_store_client import (  # noqa: PLC0415  # loaded on first use
                    MockPolicyStoreClient,
                )

                res = MockPolicyStoreClient()

        if res is None:
            msg = f"{store_type} is not a valid policy store type"
            raise InvalidPolicyStoreTypeException(msg)

        # save to cache
        if save_to_cache:
            cls.CACHE[cls.get_cache_key(store_type, url, credentials)] = res
        # return the result
        return res

    @staticmethod
    def get_cache_key(store_type: PolicyStoreTypes, url: str, credentials: _Credentials) -> str:
        """The key a client is cached under.

        The store type, then a SHA-256 digest of the URL and every
        credential, so that no URL or credential appears in the key as
        written.
        """
        identity = [url, *astuple(credentials)]
        encoded = json.dumps([None if part is None else str(part) for part in identity])
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        return f"{store_type.value}|{digest}"


DEFAULT_POLICY_STORE_GETTER = PolicyStoreClientFactory.get
