from datetime import timedelta, timezone
from typing import Optional, Union, List

from fastapi_pagination import Params
from pydantic import BaseSettings, root_validator, validator


class LdapAttributeMap(BaseSettings):
    username: str = "uid"
    email: str = "mail"
    firstname: str = "givenName"
    lastname: str = "sn"

    class Config:
        env_file = '.env'
        env_prefix = 'LDAP_ATTR_'


class LdapSettings(BaseSettings):
    user: str = "uid=username,cn=users,dc=suse,dc=de"
    password: str = "secret"
    host: str = "example.com"
    use_ssl: bool = False
    bind_template: str = "uid={username},cn=users,dc=suse,dc=de"
    search_template: str = "(uid={username})"
    attr: LdapAttributeMap = LdapAttributeMap()
    timeout: int = 5

    class Config:
        env_file = '.env'
        env_prefix = 'LDAP_'


class HelpSettings(BaseSettings):
    source_url: str = "https://github.com/SUSE/aimaas"
    chat_url: Optional[str] = None
    tracker_url: str = "https://github.com/SUSE/aimaas/issues"
    email: Optional[str] = None

    class Config:
        env_file = '.env'
        env_prefix = 'HELP_'


class OidcSettings(BaseSettings):
    client_id: str = ""
    client_secret: str = ""
    # Empty values get the defaults of the chosen backend, see OIDC_DEFAULTS
    server_metadata_url: str = ""
    scopes: str = ""
    # Username of aimaas accounts, kept in sync on every login. Accounts are bound to `sub`.
    username_claim: str = "preferred_username"
    # Override when behind a proxy that hides scheme/prefix, e.g. https://host/api/oidc/callback
    redirect_uri: Optional[str] = None
    # Where to send the browser after login. Empty: same origin as the API.
    frontend_url: str = ""
    # Where the IdP sends the browser after logout. Default: root of the frontend.
    post_logout_redirect_uri: Optional[str] = None
    # Also log out at the IdP: the browser goes there and comes back. Only enable it if the IdP
    # really sends it back, otherwise users are stranded on its logout page. Default: see
    # OIDC_DEFAULTS
    idp_logout: Optional[bool] = None
    cookie_secure: bool = True
    display_name: str = ""
    timeout: int = 10

    class Config:
        env_file = '.env'
        env_prefix = 'OIDC_'


# `oidc` is any OpenID Connect provider. `suseid` is the same with SUSE's defaults and its
# communityUid handling (usernames are subjects there and change on renames).
AUTH_BACKENDS = ("local", "ldap", "oidc", "suseid")
OIDC_BACKENDS = ("oidc", "suseid")
OIDC_DEFAULTS = {
    "oidc": {"scopes": "openid email profile", "display_name": "SSO", "idp_logout": True},
    "suseid": {
        "server_metadata_url":
            "https://id.suse.com/application/o/aimaas/.well-known/openid-configuration",
        "scopes": "openid email profile communityUid",
        "display_name": "SUSEID",
        # SUSEID (Authentik 2025.12) ignores post_logout_redirect_uri; it needs an invalidation
        # flow that ends the session and redirects back to aimaas, see README
        "idp_logout": False,
    },
}


class Settings(BaseSettings):
    pg_user: str
    pg_password: str
    pg_host: str
    pg_port: int = 5432
    pg_db: str
    pg_client_encoding: str = "utf8"

    default_page_size: int = 10
    timezone_offset: Union[str, int] = "utc"

    # Comma-separated, tried in this order for password logins: local, ldap and one of oidc, suseid
    auth_backends: str = "local"
    secret: str = "this is an insecure dummy. replace it in production!"
    token_url = "/login"
    pwd_hash_alg: str = 'HS256'  # list of options can be found in jose.jwt.ALGORITHMS
    token_exp_minutes: int = 120

    ldap: LdapSettings = LdapSettings()
    help: HelpSettings = HelpSettings()
    oidc: OidcSettings = OidcSettings()

    class Config:
        env_file = '.env'

    @validator("auth_backends")
    def _known_backends(cls, value: str) -> str:  # pylint: disable=no-self-argument
        names = [b.strip().lower() for b in value.split(",") if b.strip()]
        names = list(dict.fromkeys(names))
        unknown = [b for b in names if b not in AUTH_BACKENDS]
        if unknown or not names:
            raise ValueError(f"AUTH_BACKENDS must list one or more of {', '.join(AUTH_BACKENDS)} "
                             f"(got {value!r})")
        if all(b in names for b in OIDC_BACKENDS):
            raise ValueError("AUTH_BACKENDS: use either oidc or suseid, not both")
        return ",".join(names)

    @root_validator(skip_on_failure=True)
    def _oidc_defaults(cls, values: dict) -> dict:  # pylint: disable=no-self-argument
        backend = next((b for b in values["auth_backends"].split(",") if b in OIDC_BACKENDS), None)
        if backend is None:
            return values
        oidc = values["oidc"].copy()
        for key, default in OIDC_DEFAULTS[backend].items():
            if getattr(oidc, key) in (None, ""):
                setattr(oidc, key, default)
        values["oidc"] = oidc
        return values

    @property
    def timezone(self) -> timezone:
        if self.timezone_offset == "utc":
            return timezone.utc
        if not isinstance(self.timezone_offset, int):
            raise ValueError("Only 'utc' is an acceptable string representation for timezones")

        return timezone(timedelta(hours=self.timezone_offset))

    @property
    def backends(self) -> List[str]:
        return [b.strip() for b in self.auth_backends.split(",") if b.strip()]

    @property
    def oidc_enabled(self) -> bool:
        return any(b in OIDC_BACKENDS for b in self.backends)

    @property
    def suseid(self) -> bool:
        return "suseid" in self.backends

    @property
    def password_login_enabled(self) -> bool:
        return any(b not in OIDC_BACKENDS for b in self.backends)


settings = Settings()
DEFAULT_PARAMS = Params(page=1, size=settings.default_page_size)
SQLALCHEMY_DATABASE_URL = f"postgresql+psycopg2://{settings.pg_user}:{settings.pg_password}@" \
                          f"{settings.pg_host}:{settings.pg_port}/{settings.pg_db}?"\
                          f"client_encoding={settings.pg_client_encoding}"
VERSION = "0.4.2"
