"""
OIDC login against an in-process fake IdP.

Authlib runs unmodified (state, PKCE, nonce, JWKS, ID token validation); only its HTTP transport
is replaced, so these tests need no network access.
"""
import base64
import hashlib
import time
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from joserfc import jwt
from joserfc.jwk import OctKey, RSAKey
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import create_app
from ..auth import authenticate_user, create_access_token
from ..auth import oidc
from ..auth.backends import ldap as ldap_backend
from ..auth.backends.oidc import Backend, OIDCLoginError
from ..auth.models import AuthSession, User
from ..config import OIDC_DEFAULTS, OidcSettings, Settings, settings
from ..database import get_db
from ..schemas.auth import UserCreateSchema
from ..auth.crud import create_user
from .conftest import TEST_USER


ISSUER = "https://idp.test/application/o/aimaas/"
CLIENT_ID = "aimaas-test"
CLIENT_SECRET = "s3cret"


class FakeIdP:
    def __init__(self):
        self.key = RSAKey.generate_key(2048, parameters={"kid": "k1"})
        self.signing_key = self.key
        self.kid = "k1"
        self.claims = {
            "sub": "a1b2c3", "email": "alice@example.com", "given_name": "Alice",
            "family_name": "Anders", "preferred_username": "alice", "nickname": "alice",
            "communityUid": "alice-c",
        }
        self.id_token_overrides = {}
        self.userinfo_overrides = {}
        self.down = False
        self.userinfo_status = 200
        self.end_session = True
        self.codes = {}

    def authorize(self, location: str):
        """Act as the user approving the login; returns (code, state)."""
        query = {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}
        code = f"code-{len(self.codes)}"
        self.codes[code] = query
        return code, query["state"]

    def _token(self, request: httpx.Request) -> httpx.Response:
        basic = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
        if request.headers.get("authorization") != f"Basic {basic}":
            return httpx.Response(401, json={"error": "invalid_client"})
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        auth = self.codes.pop(form.get("code"), None)
        if auth is None or form.get("redirect_uri") != auth["redirect_uri"]:
            return httpx.Response(400, json={"error": "invalid_grant"})
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(form.get("code_verifier", "").encode()).digest()
        ).rstrip(b"=").decode()
        if challenge != auth.get("code_challenge"):
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "PKCE"})
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": CLIENT_ID, "iat": now, "exp": now + 300,
                  "nonce": auth["nonce"], **self.claims, **self.id_token_overrides}
        claims = {k: v for k, v in claims.items() if v is not None}
        id_token = jwt.encode({"alg": "RS256", "kid": self.kid}, claims, self.signing_key)
        self.last_id_token = id_token
        return httpx.Response(200, json={"access_token": "at", "token_type": "Bearer",
                                         "expires_in": 300, "id_token": id_token})

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        path = request.url.path
        if path.endswith("/.well-known/openid-configuration"):
            metadata = {
                "issuer": ISSUER,
                "authorization_endpoint": "https://idp.test/application/o/authorize/",
                "token_endpoint": "https://idp.test/application/o/token/",
                "userinfo_endpoint": "https://idp.test/application/o/userinfo/",
                "jwks_uri": "https://idp.test/application/o/aimaas/jwks/",
                "id_token_signing_alg_values_supported": ["RS256"],
            }
            if self.end_session:
                metadata["end_session_endpoint"] = ISSUER + "end-session/"
            return httpx.Response(200, json=metadata)
        if path.endswith("/jwks/"):
            return httpx.Response(200, json={"keys": [self.key.as_dict(private=False)]})
        if path.endswith("/token/"):
            return self._token(request)
        if path.endswith("/userinfo/"):
            if request.headers.get("authorization") != "Bearer at":
                return httpx.Response(401)
            if self.userinfo_status != 200:
                return httpx.Response(self.userinfo_status)
            data = {**self.claims, **self.userinfo_overrides}
            return httpx.Response(200, json={k: v for k, v in data.items() if v is not None})
        return httpx.Response(404)


@pytest.fixture
def idp():
    return FakeIdP()


@pytest.fixture
def oidc_settings(monkeypatch):
    monkeypatch.setattr(settings, "auth_backends", "suseid,local")
    for key, value in OIDC_DEFAULTS["suseid"].items():
        monkeypatch.setattr(settings.oidc, key, value)
    monkeypatch.setattr(settings.oidc, "client_id", CLIENT_ID)
    monkeypatch.setattr(settings.oidc, "client_secret", CLIENT_SECRET)
    monkeypatch.setattr(settings.oidc, "server_metadata_url",
                        ISSUER + ".well-known/openid-configuration")
    monkeypatch.setattr(settings.oidc, "redirect_uri", None)
    monkeypatch.setattr(settings.oidc, "frontend_url", "")
    monkeypatch.setattr(settings.oidc, "username_claim", "preferred_username")
    monkeypatch.setattr(settings.oidc, "post_logout_redirect_uri", None)
    monkeypatch.setattr(settings.oidc, "idp_logout", True)
    monkeypatch.setattr(settings.oidc, "cookie_secure", True)
    return settings.oidc


@pytest.fixture
def make_client(dbsession, oidc_settings, idp, monkeypatch):
    def _make():
        # built here, so settings changed by later fixtures are picked up
        client = oidc.build_client(transport=httpx.MockTransport(idp.handler))
        monkeypatch.setattr(oidc, "get_client", lambda: client)
        app = create_app(session=dbsession)
        app.dependency_overrides[get_db] = lambda: dbsession
        return TestClient(app, base_url="https://testserver")
    return _make


@pytest.fixture
def oidc_client(make_client):
    return make_client()


def start_login(client: TestClient, next: Optional[str] = None,
                attempt: Optional[str] = None) -> httpx.Response:
    params = {"next": next} if next is not None else {}
    if attempt is not None:
        params["attempt"] = attempt
    response = client.get("/oidc/login", params=params, follow_redirects=False)
    assert response.status_code == 302
    return response


def callback(client: TestClient, **params) -> httpx.Response:
    response = client.get("/oidc/callback", params=params, follow_redirects=False)
    assert response.status_code == 302
    return response


def parse_result(response: httpx.Response):
    """Split the redirect to the frontend into (path incl. query, fragment params)."""
    location = response.headers["location"]
    target, _, fragment = location.partition("#")
    return target, {k: v[0] for k, v in parse_qs(fragment).items()}


ATTEMPT = "0f8fad5b-d9cb-469f-a165-70867728950e"


def login(client: TestClient, idp: FakeIdP, next: Optional[str] = None,
          attempt: Optional[str] = None):
    code, state = idp.authorize(start_login(client, next, attempt).headers["location"])
    return parse_result(callback(client, code=code, state=state))


def count_users(db: Session) -> int:
    return db.execute(select(func.count(User.id))).scalar()


def add_user(db: Session, username: str, email: str, active: bool = True,
             password: Optional[str] = None) -> User:
    user = create_user(db, UserCreateSchema(username=username, email=email, password=password))
    if not active:
        user.is_active = False
        db.commit()
    return user


class TestFlow:
    def test_new_user_gets_account_and_working_token(self, oidc_client, idp, dbsession):
        target, result = login(oidc_client, idp)

        assert target == "/"
        assert "oidc_error" not in result
        user = dbsession.execute(select(User).where(User.username == "alice")).scalar_one()
        assert (user.email, user.firstname, user.lastname, user.oidc_sub) == \
               ("alice@example.com", "Alice", "Anders", "a1b2c3")
        assert user.password is None
        assert result["username"] == "alice"
        assert jwt.decode(result["oidc_token"], OctKey.import_key(settings.secret)).claims["sub"] == "alice"
        response = oidc_client.get("/users",
                                   headers={"Authorization": f"Bearer {result['oidc_token']}"})
        assert response.status_code == 200

    def test_authorization_request(self, oidc_client):
        location = start_login(oidc_client).headers["location"]
        query = {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}

        assert location.startswith("https://idp.test/application/o/authorize/")
        assert query["client_id"] == CLIENT_ID
        assert query["response_type"] == "code"
        assert query["redirect_uri"] == "https://testserver/oidc/callback"
        assert query["code_challenge_method"] == "S256" and query["code_challenge"]
        assert query["nonce"] and len(query["state"]) >= 32
        assert query["scope"].split() == ["openid", "email", "profile", "communityUid"]

    def test_session_cookie_flags(self, oidc_client):
        cookie = start_login(oidc_client).headers["set-cookie"].lower()
        assert cookie.startswith(oidc.SESSION_COOKIE)
        assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie

    def test_configured_redirect_uri_and_frontend_url(self, oidc_client, idp, oidc_settings):
        oidc_settings.redirect_uri = "https://aimaas.example/api/oidc/callback"
        oidc_settings.frontend_url = "https://aimaas.example/"
        location = start_login(oidc_client, "/schema/person").headers["location"]
        assert "redirect_uri=https%3A%2F%2Faimaas.example%2Fapi%2Foidc%2Fcallback" in location

        code, state = idp.authorize(location)
        target, result = parse_result(callback(oidc_client, code=code, state=state))
        assert target == "https://aimaas.example/schema/person"
        assert "oidc_token" in result

    def test_next_is_preserved(self, oidc_client, idp):
        target, result = login(oidc_client, idp, next="/schema/person?page=2#ignored")
        assert target == "/schema/person?page=2"
        assert "oidc_token" in result

    @pytest.mark.parametrize("next", [
        "//evil.example", "https://evil.example/", "/\\evil.example", "javascript:alert(1)",
        "/a\r\nSet-Cookie: x=y", "",
    ])
    def test_no_open_redirect(self, oidc_client, idp, next):
        target, result = login(oidc_client, idp, next=next)
        assert target == "/"
        assert "oidc_token" in result

    def test_parallel_logins_in_two_tabs(self, oidc_client, idp):
        # Authlib keeps one pending login per browser: the latest wins, the other one fails
        # gracefully and can simply be retried
        first = idp.authorize(start_login(oidc_client, "/first").headers["location"])
        second = idp.authorize(start_login(oidc_client, "/second").headers["location"])

        target, result = parse_result(callback(oidc_client, code=first[0], state=first[1]))
        assert (target, "expired" in result["oidc_error"]) == ("/", True)
        target, result = parse_result(callback(oidc_client, code=second[0], state=second[1]))
        assert target == "/second" and "oidc_token" in result

        target, result = login(oidc_client, idp, next="/first")
        assert target == "/first" and "oidc_token" in result

    def test_session_is_cleaned_up(self, oidc_client, idp):
        start_login(oidc_client, "/abandoned")
        login(oidc_client, idp)
        # Starlette deletes the cookie once the session is empty
        assert oidc_client.cookies.get(oidc.SESSION_COOKIE) is None

    def test_callback_in_other_browser(self, oidc_client, make_client, idp, dbsession):
        code, state = idp.authorize(start_login(oidc_client, "/x").headers["location"])
        users = count_users(dbsession)

        target, result = parse_result(callback(make_client(), code=code, state=state))
        assert target == "/"
        assert "expired" in result["oidc_error"]
        assert count_users(dbsession) == users

    def test_callback_replay(self, oidc_client, idp):
        code, state = idp.authorize(start_login(oidc_client).headers["location"])
        _, first = parse_result(callback(oidc_client, code=code, state=state))
        assert "oidc_token" in first

        _, replay = parse_result(callback(oidc_client, code=code, state=state))
        assert "oidc_token" not in replay and "expired" in replay["oidc_error"]

    def test_forged_state(self, oidc_client, idp):
        code, state = idp.authorize(start_login(oidc_client, "/x").headers["location"])
        _, result = parse_result(callback(oidc_client, code=code, state="forged"))
        assert "oidc_token" not in result and "oidc_error" in result
        # the genuine login is unaffected (fresh code: the forged attempt used up the first one)
        idp.codes["again"] = idp.codes.get(code) or {}
        target, _ = parse_result(callback(oidc_client, code="again", state=state))
        assert target == "/x"

    def test_callback_without_parameters(self, oidc_client):
        _, result = parse_result(callback(oidc_client))
        assert "oidc_error" in result

    def test_user_denied_at_idp(self, oidc_client, idp):
        _, state = idp.authorize(start_login(oidc_client, "/x").headers["location"])
        target, result = parse_result(callback(oidc_client, error="access_denied", state=state))
        assert target == "/x"
        assert result["oidc_error"] == "SUSEID denied the login."

    def test_attempt_is_returned(self, oidc_client, idp):
        # the frontend only accepts a token from the login attempt it started
        _, result = login(oidc_client, idp, attempt=ATTEMPT)
        assert result["oidc_attempt"] == ATTEMPT and "oidc_token" in result

    def test_attempt_is_returned_with_errors(self, oidc_client, idp):
        idp.claims["email"] = ""
        _, result = login(oidc_client, idp, attempt=ATTEMPT)
        assert result["oidc_attempt"] == ATTEMPT and "oidc_error" in result

    def test_attempt_is_returned_when_idp_unreachable(self, oidc_client, idp):
        idp.down = True
        _, result = parse_result(start_login(oidc_client, attempt=ATTEMPT))
        assert result["oidc_attempt"] == ATTEMPT and "unavailable" in result["oidc_error"]

    @pytest.mark.parametrize("attempt", [None, "", "short", "x" * 65, "a" * 20 + "#oidc_token=x",
                                         "a" * 20 + "&x=1"])
    def test_invalid_attempt_is_dropped(self, oidc_client, idp, attempt):
        _, result = login(oidc_client, idp, attempt=attempt)
        assert "oidc_token" in result and "oidc_attempt" not in result

    def test_forged_callback_gets_no_attempt(self, oidc_client, idp):
        code, _ = idp.authorize(start_login(oidc_client, attempt=ATTEMPT).headers["location"])
        _, result = parse_result(callback(oidc_client, code=code, state="forged"))
        assert "oidc_attempt" not in result and "oidc_token" not in result

    def test_idp_unreachable_on_login(self, oidc_client, idp):
        idp.down = True
        target, result = parse_result(start_login(oidc_client, "/x"))
        assert target == "/x"
        assert "unavailable" in result["oidc_error"]

    def test_idp_unreachable_on_callback(self, oidc_client, idp):
        code, state = idp.authorize(start_login(oidc_client).headers["location"])
        idp.down = True
        _, result = parse_result(callback(oidc_client, code=code, state=state))
        assert "unavailable" in result["oidc_error"]

    def test_wrong_client_secret(self, oidc_client, idp, monkeypatch):
        monkeypatch.setattr(oidc.get_client(), "client_secret", "wrong")
        _, result = login(oidc_client, idp)
        assert result["oidc_error"] == "Login via SUSEID failed."

    def test_pkce_verifier_is_checked(self, oidc_client, idp):
        code, state = idp.authorize(start_login(oidc_client).headers["location"])
        idp.codes[code]["code_challenge"] = "tampered"
        _, result = parse_result(callback(oidc_client, code=code, state=state))
        assert "oidc_token" not in result

    @pytest.mark.parametrize("override", [
        {"aud": "other-client"},
        {"iss": "https://evil.example/"},
        {"exp": int(time.time()) - 3600, "iat": int(time.time()) - 7200},
        {"nonce": "replayed"},
    ], ids=["audience", "issuer", "expired", "nonce"])
    def test_invalid_id_token_claims(self, oidc_client, idp, dbsession, override):
        idp.id_token_overrides = override
        users = count_users(dbsession)
        _, result = login(oidc_client, idp)
        assert "oidc_token" not in result and "invalid ID token" in result["oidc_error"]
        assert count_users(dbsession) == users

    def test_id_token_signed_by_unknown_key(self, oidc_client, idp):
        idp.signing_key = RSAKey.generate_key(2048, parameters={"kid": "k1"})
        _, result = login(oidc_client, idp)
        assert "oidc_token" not in result and "invalid ID token" in result["oidc_error"]

    def test_key_rotation(self, oidc_client, idp):
        assert "oidc_token" in login(oidc_client, idp)[1]
        # JWKS is cached after the first login; an unknown kid must trigger a re-fetch
        idp.key = idp.signing_key = RSAKey.generate_key(2048, parameters={"kid": "k2"})
        idp.kid = "k2"
        assert "oidc_token" in login(oidc_client, idp)[1]

    def test_userinfo_unavailable_falls_back_to_id_token(self, oidc_client, idp):
        idp.userinfo_status = 500
        _, result = login(oidc_client, idp)
        assert result["username"] == "alice"

    def test_userinfo_completes_sparse_id_token(self, oidc_client, idp, dbsession):
        idp.id_token_overrides = {"email": None, "given_name": None}
        _, result = login(oidc_client, idp)
        assert "oidc_token" in result
        user = dbsession.execute(select(User).where(User.username == "alice")).scalar_one()
        assert user.email == "alice@example.com"

    def test_userinfo_for_other_subject(self, oidc_client, idp, dbsession):
        idp.userinfo_overrides = {"sub": "someone-else"}
        users = count_users(dbsession)
        _, result = login(oidc_client, idp)
        assert "inconsistent" in result["oidc_error"]
        assert count_users(dbsession) == users

    def test_userinfo_cannot_change_issuer(self, oidc_client, idp, dbsession):
        idp.userinfo_overrides = {"iss": "https://evil.example/"}
        _, result = login(oidc_client, idp)
        assert "oidc_token" in result
        user = dbsession.execute(select(User).where(User.username == "alice")).scalar_one()
        assert user.oidc_issuer == ISSUER

    def test_missing_email(self, oidc_client, idp, dbsession):
        idp.claims["email"] = ""
        users = count_users(dbsession)
        _, result = login(oidc_client, idp)
        assert "required claims" in result["oidc_error"]
        assert count_users(dbsession) == users

    def test_deactivated_user(self, oidc_client, idp, dbsession):
        user = add_user(dbsession, "alice-c", "alice@example.com", active=False)
        _, result = login(oidc_client, idp)
        assert result["oidc_error"] == "Your aimaas account is deactivated."
        dbsession.refresh(user)
        assert user.is_active is False

    def test_password_login_still_works(self, oidc_client):
        response = oidc_client.post("/login", data={"username": TEST_USER.username,
                                                    "password": TEST_USER.password})
        assert response.status_code == 200
        assert response.json()["username"] == TEST_USER.username

    def test_ldap_login_after_rename(self, oidc_client, dbsession):
        # the account was "jdoe" until a SUSEID login renamed it
        renamed = add_user(dbsession, "john.doe", "john.doe@suse.com")
        renamed.oidc_community_uid = "jdoe"
        dbsession.commit()
        ldap = ldap_backend.Backend(db=dbsession)
        found = ldap.get_user(UserCreateSchema(username="jdoe", email="jdoe@suse.de", password=""))
        assert found.id == renamed.id
        other = ldap.get_user(UserCreateSchema(username="mmax", email="m@suse.de", password=""))
        assert other.username == "mmax"

    def test_no_password_login_for_oidc_accounts(self, oidc_client, idp, dbsession):
        login(oidc_client, idp)
        user = dbsession.execute(select(User).where(User.username == "alice")).scalar_one()
        for password in (None, ""):
            user.password = password
            dbsession.commit()
            response = oidc_client.post("/login", data={"username": "alice", "password": "x"})
            assert response.status_code == 401

    def test_info(self, oidc_client):
        auth = oidc_client.get("/info").json()["auth"]
        assert auth == {"password": True, "oidc": True, "oidc_name": "SUSEID",
                        "oidc_login_url": "/oidc/login"}


class TestSetup:
    def test_disabled_by_default(self, client):
        assert client.get("/oidc/login", follow_redirects=False).status_code == 404
        auth = client.get("/info").json()["auth"]
        assert auth["oidc"] is False and auth["password"] is True
        assert auth["oidc_login_url"] is None

    @pytest.mark.parametrize("backend", ["oidc", "suseid"])
    def test_oidc_only(self, oidc_client, monkeypatch, backend):
        monkeypatch.setattr(settings, "auth_backends", backend)
        assert oidc_client.get("/info").json()["auth"]["password"] is False

    def test_missing_credentials(self, dbsession, oidc_settings):
        oidc_settings.client_secret = ""
        with pytest.raises(ValueError, match="OIDC_CLIENT_SECRET"):
            create_app(session=dbsession)

    def test_oidc_backend_rejects_passwords(self, dbsession, monkeypatch):
        monkeypatch.setattr(settings, "auth_backends", "oidc")
        assert authenticate_user(dbsession, TEST_USER.username, TEST_USER.password) is None

    @pytest.mark.parametrize("value, expected", [
        ("oidc,local", ["oidc", "local"]), (" oidc , ldap ", ["oidc", "ldap"]), ("local,", ["local"])
    ])
    def test_backend_list_parsing(self, monkeypatch, value, expected):
        monkeypatch.setattr(settings, "auth_backends", value)
        assert settings.backends == expected

    @pytest.mark.parametrize("value, expected", [
        ("local", "local"), ("LDAP, Local", "ldap,local"), ("suseid,local", "suseid,local"),
        ("oidc,oidc", "oidc"),
    ])
    def test_auth_backends_setting(self, value, expected):
        assert Settings(auth_backends=value).auth_backends == expected

    @pytest.mark.parametrize("value", ["", " , ", "ldap,saml", "abstract", "oidc.backends",
                                       "oidc,suseid"])
    def test_unknown_auth_backend(self, value):
        with pytest.raises(ValidationError, match="AUTH_BACKENDS"):
            Settings(auth_backends=value)


class TestGenericOIDC:
    """`oidc`: any provider, `sub` is trusted, nothing SUSE specific"""

    def test_defaults(self):
        generic = Settings(auth_backends="oidc,local").oidc
        suseid = Settings(auth_backends="suseid").oidc
        assert (generic.scopes, generic.display_name, generic.server_metadata_url) == \
               ("openid email profile", "SSO", "")
        assert (suseid.scopes, suseid.display_name) == \
               ("openid email profile communityUid", "SUSEID")
        assert suseid.server_metadata_url.startswith("https://id.suse.com/")
        assert Settings(auth_backends="suseid").suseid and not Settings(auth_backends="oidc").suseid

    def test_explicit_values_win(self, monkeypatch):
        monkeypatch.setenv("OIDC_DISPLAY_NAME", "Corp")
        assert Settings(auth_backends="oidc", oidc=OidcSettings()).oidc.display_name == "Corp"

    def test_metadata_url_is_required(self, dbsession, monkeypatch, oidc_settings):
        monkeypatch.setattr(settings, "auth_backends", "oidc")
        oidc_settings.server_metadata_url = ""
        with pytest.raises(ValueError, match="OIDC_SERVER_METADATA_URL"):
            create_app(session=dbsession)

    @pytest.fixture
    def generic(self, monkeypatch, oidc_settings):
        monkeypatch.setattr(settings, "auth_backends", "oidc,local")
        for key, value in OIDC_DEFAULTS["oidc"].items():
            monkeypatch.setattr(oidc_settings, key, value)
        return oidc_settings

    def authenticate(self, db, **overrides):
        claims = {k: v for k, v in {**CLAIMS, **overrides}.items() if v is not None}
        return Backend(db=db).authenticate_claims(claims)

    def test_login_flow(self, generic, make_client, idp, dbsession):
        client = make_client()
        location = start_login(client).headers["location"]
        assert parse_qs(urlsplit(location).query)["scope"] == ["openid email profile"]
        assert client.get("/info").json()["auth"]["oidc_name"] == "SSO"
        code, state = idp.authorize(location)
        _, result = parse_result(callback(client, code=code, state=state))
        assert result["username"] == "alice"

    def test_same_sub_from_other_issuer_is_someone_else(self, generic, dbsession):
        user = self.authenticate(dbsession)
        with pytest.raises(OIDCLoginError, match="email address is already used"):
            self.authenticate(dbsession, iss="https://other.example/")
        other = self.authenticate(dbsession, iss="https://other.example/",
                                  email="bob@example.com", preferred_username="bob")
        assert other.id != user.id
        assert (other.oidc_issuer, other.oidc_sub) == ("https://other.example/", user.oidc_sub)

    def test_sub_is_enough_even_if_email_changes(self, generic, dbsession):
        user = self.authenticate(dbsession)
        again = self.authenticate(dbsession, email="alice@new.example.com", communityUid=None)
        assert again.id == user.id and again.email == "alice@new.example.com"

    def test_community_uid_is_ignored(self, generic, dbsession):
        legacy = add_user(dbsession, "alice-c", "old@example.com")
        user = self.authenticate(dbsession)
        assert user.id != legacy.id
        assert user.oidc_community_uid is None and legacy.oidc_sub is None

    def test_unverified_email_still_does_not_link(self, generic, dbsession):
        add_user(dbsession, "aanders", "alice@example.com")
        with pytest.raises(OIDCLoginError, match="email address is already used"):
            self.authenticate(dbsession)


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def password_login(client: TestClient) -> str:
    response = client.post("/login", data={"username": TEST_USER.username,
                                           "password": TEST_USER.password})
    return response.json()["access_token"]


class TestSessions:
    def session_of(self, db, token):
        return db.get(AuthSession, jwt.decode(token, OctKey.import_key(settings.secret)).claims["jti"])

    def test_logout_revokes_token(self, oidc_client):
        token = password_login(oidc_client)
        assert oidc_client.get("/users", headers=bearer(token)).status_code == 200

        response = oidc_client.post("/logout", headers=bearer(token))
        assert response.json() == {"logout_url": None}
        assert oidc_client.get("/users", headers=bearer(token)).status_code == 401
        assert oidc_client.post("/logout", headers=bearer(token)).status_code == 401

    def test_logout_only_revokes_current_session(self, oidc_client):
        first, second = password_login(oidc_client), password_login(oidc_client)
        oidc_client.post("/logout", headers=bearer(first))
        assert oidc_client.get("/users", headers=bearer(second)).status_code == 200

    def test_oidc_logout_ends_idp_session(self, oidc_client, idp, dbsession):
        _, result = login(oidc_client, idp)
        token = result["oidc_token"]
        assert self.session_of(dbsession, token).id_token == idp.last_id_token

        url = oidc_client.post("/logout", headers=bearer(token)).json()["logout_url"]
        assert url.startswith(ISSUER + "end-session/?")
        query = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
        assert query["id_token_hint"] == idp.last_id_token
        assert query["post_logout_redirect_uri"] == "https://testserver/"
        assert "state" not in query
        assert oidc_client.get("/users", headers=bearer(token)).status_code == 401
        session = self.session_of(dbsession, token)
        dbsession.refresh(session)
        assert session.revoked_at is not None and session.id_token is None

    @pytest.mark.parametrize("setting, value, expected", [
        ("post_logout_redirect_uri", "https://aimaas.example/bye", "https://aimaas.example/bye"),
        ("frontend_url", "https://aimaas.example/app", "https://aimaas.example/app/"),
        ("redirect_uri", "https://aimaas.example/api/oidc/callback", "https://aimaas.example/"),
    ])
    def test_post_logout_redirect_uri(self, oidc_client, idp, oidc_settings, setting, value,
                                      expected):
        token = login(oidc_client, idp)[1]["oidc_token"]
        setattr(oidc_settings, setting, value)
        url = oidc_client.post("/logout", headers=bearer(token)).json()["logout_url"]
        assert parse_qs(urlsplit(url).query)["post_logout_redirect_uri"] == [expected]

    def test_idp_logout_disabled(self, oidc_client, idp, oidc_settings):
        # e.g. SUSEID before its logout flow sends the browser back: just log out of aimaas
        oidc_settings.idp_logout = False
        token = login(oidc_client, idp)[1]["oidc_token"]
        assert oidc_client.post("/logout", headers=bearer(token)).json() == {"logout_url": None}
        assert oidc_client.get("/users", headers=bearer(token)).status_code == 401

    @pytest.mark.parametrize("backends, env, expected", [
        ("suseid", None, False), ("oidc", None, True), ("suseid", "true", True),
        ("oidc", "false", False),
    ])
    def test_idp_logout_defaults(self, monkeypatch, backends, env, expected):
        if env is not None:
            monkeypatch.setenv("OIDC_IDP_LOGOUT", env)
        assert Settings(auth_backends=backends, oidc=OidcSettings()).oidc.idp_logout is expected

    def test_idp_without_logout_support(self, oidc_client, idp):
        idp.end_session = False
        token = login(oidc_client, idp)[1]["oidc_token"]
        assert oidc_client.post("/logout", headers=bearer(token)).json() == {"logout_url": None}
        assert oidc_client.get("/users", headers=bearer(token)).status_code == 401

    def test_idp_down_on_logout(self, oidc_client, idp, monkeypatch):
        token = login(oidc_client, idp)[1]["oidc_token"]
        down = FakeIdP()
        down.down = True
        client = oidc.build_client(transport=httpx.MockTransport(down.handler))
        monkeypatch.setattr(oidc, "get_client", lambda: client)
        assert oidc_client.post("/logout", headers=bearer(token)).json() == {"logout_url": None}
        assert oidc_client.get("/users", headers=bearer(token)).status_code == 401

    def test_expired_session(self, oidc_client, dbsession):
        token = password_login(oidc_client)
        self.session_of(dbsession, token).expires_at = datetime.now(timezone.utc)
        dbsession.commit()
        assert oidc_client.get("/users", headers=bearer(token)).status_code == 401

    def test_expired_sessions_are_purged(self, oidc_client, dbsession):
        token = password_login(oidc_client)
        jti = self.session_of(dbsession, token).id
        self.session_of(dbsession, token).expires_at = datetime.now(timezone.utc)
        dbsession.commit()
        password_login(oidc_client)
        dbsession.expire_all()
        assert dbsession.get(AuthSession, jti) is None

    def test_deactivation_revokes_sessions(self, oidc_client, dbsession):
        admin_token = password_login(oidc_client)
        user = add_user(dbsession, "victor", "victor@example.com")
        token, _ = create_access_token(db=dbsession, user=user, expires_delta=timedelta(hours=1),
                                       id_token="header.payload.signature")
        other, _ = create_access_token(db=dbsession, user=user, expires_delta=timedelta(hours=1))
        oidc_client.post("/logout", headers=bearer(other))
        assert oidc_client.delete("/users/victor", headers=bearer(admin_token)).status_code == 200
        assert oidc_client.patch("/users/victor", headers=bearer(admin_token)).status_code == 200
        # reactivated, but tokens from before stay dead, including the logged-out one
        assert oidc_client.get("/users", headers=bearer(token)).status_code == 401
        assert oidc_client.get("/users", headers=bearer(other)).status_code == 401
        session = self.session_of(dbsession, token)
        dbsession.refresh(session)
        assert session.revoked_at is not None and session.id_token is None
        # other users' sessions are untouched
        assert oidc_client.get("/users", headers=bearer(admin_token)).status_code == 200

    def test_deactivated_user_loses_access(self, oidc_client, dbsession):
        token = password_login(oidc_client)
        user = dbsession.execute(select(User).where(User.username == TEST_USER.username)).scalar_one()
        user.is_active = False
        dbsession.commit()
        assert oidc_client.get("/users", headers=bearer(token)).status_code == 401

    @pytest.mark.parametrize("claims", [
        {"sub": TEST_USER.username},  # token from before server-side sessions
        {"sub": TEST_USER.username, "jti": "made-up"},
    ])
    def test_token_without_session(self, oidc_client, claims):
        exp = int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp())
        token = jwt.encode({"alg": "HS256"}, {**claims, "exp": exp}, OctKey.import_key(settings.secret))
        assert oidc_client.get("/users", headers=bearer(token)).status_code == 401

    def test_renamed_user_keeps_token_and_old_name_is_not_inherited(self, oidc_client, idp,
                                                                   dbsession):
        token = login(oidc_client, idp)[1]["oidc_token"]
        idp.claims["preferred_username"] = "alice.anders"
        login(oidc_client, idp)
        # someone else gets the old username at the IdP
        idp.claims.update(sub="z9", preferred_username="alice", email="new-alice@example.com",
                          communityUid=None, nickname=None)
        assert login(oidc_client, idp)[1]["username"] == "alice"

        assert oidc_client.get("/users", headers=bearer(token)).status_code == 200
        assert self.session_of(dbsession, token).user.username == "alice.anders"


CLAIMS = {"iss": ISSUER, "sub": "a1b2c3", "email": "alice@example.com", "communityUid": "alice-c",
          "preferred_username": "alice", "nickname": "alice-nick"}


class TestClaimsMapping:
    @pytest.fixture(autouse=True)
    def _settings(self, oidc_settings):
        pass

    def authenticate(self, db, **overrides):
        claims = {k: v for k, v in {**CLAIMS, **overrides}.items() if v is not None}
        return Backend(db=db).authenticate_claims(claims)

    def test_new_account_is_bound(self, dbsession):
        user = self.authenticate(dbsession)
        assert (user.username, user.oidc_sub) == ("alice", "a1b2c3")

    def test_bound_account_follows_idp(self, dbsession):
        user = self.authenticate(dbsession)
        users = count_users(dbsession)
        renamed = self.authenticate(dbsession, preferred_username="alice.anders",
                                    email="a.anders@example.com", nickname="other")
        assert renamed.id == user.id
        assert (renamed.username, renamed.email) == ("alice.anders", "a.anders@example.com")
        assert count_users(dbsession) == users

    @pytest.mark.parametrize("taken", ["alice.anders", "Alice.Anders"])
    def test_rename_to_taken_username(self, dbsession, taken):
        user = self.authenticate(dbsession)
        add_user(dbsession, taken, "someone@example.com")
        assert self.authenticate(dbsession, preferred_username="alice.anders").id == user.id
        assert user.username == "alice"

    @pytest.mark.parametrize("username", ["alice-c", "Alice-C"])
    def test_link_legacy_account_by_community_uid(self, dbsession, username):
        existing = add_user(dbsession, username, "old@example.com")
        users = count_users(dbsession)
        user = self.authenticate(dbsession)
        assert user.id == existing.id
        assert (user.oidc_sub, user.username, user.email) == \
               ("a1b2c3", "alice", "alice@example.com")
        assert count_users(dbsession) == users

    @pytest.mark.parametrize("email", ["alice@example.com", "Alice@Example.COM"])
    def test_no_link_by_verified_email_either(self, dbsession, email):
        # only communityUid links legacy accounts; who owns this one, an admin has to decide
        existing = add_user(dbsession, "aanders", email)
        users = count_users(dbsession)
        with pytest.raises(OIDCLoginError, match="email address is already used"):
            self.authenticate(dbsession, email_verified=True)
        dbsession.refresh(existing)
        assert (existing.username, existing.oidc_sub) == ("aanders", None)
        assert count_users(dbsession) == users

    def test_no_link_by_email_with_case_variants(self, dbsession):
        add_user(dbsession, "one", "alice@example.com")
        add_user(dbsession, "two", "Alice@example.com")
        with pytest.raises(OIDCLoginError, match="email address is already used"):
            self.authenticate(dbsession, email_verified=True)

    @pytest.mark.parametrize("verified", [None, False, "true"])
    def test_no_link_by_unverified_email(self, dbsession, verified):
        # SUSEID always sends email_verified=false; anyone could claim the address
        existing = add_user(dbsession, "aanders", "alice@example.com")
        users = count_users(dbsession)
        with pytest.raises(OIDCLoginError, match="email address is already used"):
            self.authenticate(dbsession, email_verified=verified)
        dbsession.refresh(existing)
        assert (existing.username, existing.oidc_sub) == ("aanders", None)
        assert count_users(dbsession) == users

    @pytest.mark.parametrize("community_uid", [None, "mallory-c"])
    def test_bound_account_not_taken_over_by_email(self, dbsession, community_uid):
        victim = self.authenticate(dbsession, email_verified=True)
        with pytest.raises(OIDCLoginError, match="email address is already used"):
            self.authenticate(dbsession, sub="mallory", preferred_username="mallory",
                              communityUid=community_uid, email_verified=True)
        dbsession.refresh(victim)
        assert (victim.username, victim.oidc_sub, victim.oidc_community_uid) == \
               ("alice", "a1b2c3", "alice-c")

    def test_link_order(self, dbsession):
        by_nick = add_user(dbsession, "alice-nick", "x@example.com")
        by_email = add_user(dbsession, "aanders", "alice@example.com")
        by_community = add_user(dbsession, "alice-c", "y@example.com")
        assert self.authenticate(dbsession).id == by_community.id
        assert by_nick.oidc_sub is None and by_email.oidc_sub is None

    @pytest.mark.parametrize("username, new_username", [
        ("alice", "alice-2"), ("alice-nick", "alice"),
    ])
    def test_no_link_by_self_chosen_names(self, dbsession, username, new_username):
        existing = add_user(dbsession, username, "old@example.com")
        user = self.authenticate(dbsession)
        assert user.id != existing.id and user.username == new_username
        assert existing.oidc_sub is None

    def test_local_account_not_linked_by_community_uid(self, dbsession):
        local = add_user(dbsession, "alice-c", "admin@example.com", password="secret")
        user = self.authenticate(dbsession)
        assert user.id != local.id and local.oidc_sub is None

    def test_local_account_not_linked_by_email(self, dbsession):
        add_user(dbsession, "admin", "alice@example.com", password="secret")
        with pytest.raises(OIDCLoginError, match="email address is already used"):
            self.authenticate(dbsession, email_verified=True)

    def test_recycled_username_without_stored_community_uid(self, dbsession):
        old = self.authenticate(dbsession, communityUid=None)
        new = self.authenticate(dbsession, communityUid="bob-c", email="bob@example.com")
        assert new.id != old.id
        dbsession.refresh(old)
        assert old.oidc_sub is None

    def test_community_uid_appears_later(self, dbsession):
        user = self.authenticate(dbsession, communityUid=None)
        again = self.authenticate(dbsession)
        assert again.id == user.id and again.oidc_community_uid == "alice-c"

    def test_recycled_username_without_any_community_uid(self, dbsession):
        old = self.authenticate(dbsession, communityUid=None)
        new = self.authenticate(dbsession, communityUid=None, email="bob@example.com")
        assert new.id != old.id
        dbsession.refresh(old)
        assert (old.oidc_sub, old.email) == (None, "alice@example.com")

    def test_community_uid_missing_for_bound_account(self, dbsession):
        # a recycled username whose new owner has no communityUid must not get the account
        user = self.authenticate(dbsession)
        with pytest.raises(OIDCLoginError, match="did not provide your communityUid"):
            self.authenticate(dbsession, communityUid=None, email="mallory@example.com")
        dbsession.refresh(user)
        assert (user.oidc_sub, user.email) == ("a1b2c3", "alice@example.com")
        # the owner can still log in
        assert self.authenticate(dbsession).id == user.id

    def test_concurrent_update(self, dbsession, monkeypatch):
        user = self.authenticate(dbsession)
        original, calls = Backend.update_user, []

        def racing_update(backend, account, claims):
            calls.append(1)
            if len(calls) == 1:
                raise IntegrityError("update", {}, Exception("duplicate key"))
            return original(backend, account, claims)
        monkeypatch.setattr(Backend, "update_user", racing_update)
        assert self.authenticate(dbsession).id == user.id
        assert len(calls) == 2

    def test_persistent_integrity_error(self, dbsession, monkeypatch):
        def broken(backend, claims):
            raise IntegrityError("insert", {}, Exception("duplicate key"))
        monkeypatch.setattr(Backend, "create_user", broken)
        with pytest.raises(OIDCLoginError, match="try again"):
            self.authenticate(dbsession)

    def test_overlong_claim(self, dbsession):
        with pytest.raises(OIDCLoginError, match="could not be stored"):
            self.authenticate(dbsession, given_name="x" * 300)
        assert self.authenticate(dbsession).username == "alice"

    @pytest.mark.parametrize("claim", ["sub", "communityUid"])
    def test_no_half_created_account(self, dbsession, claim):
        # an account without its OIDC identity would block the next login (email already used)
        users = count_users(dbsession)
        with pytest.raises(OIDCLoginError, match="could not be stored"):
            self.authenticate(dbsession, **{claim: "x" * 300})
        assert count_users(dbsession) == users
        assert self.authenticate(dbsession).username == "alice"

    def test_recycled_username_does_not_take_over(self, dbsession):
        old = self.authenticate(dbsession, sub="old-sub", email="old-alice@example.com")
        new = self.authenticate(dbsession, sub="new-sub", communityUid="someone-else")
        assert new.id != old.id
        assert (old.username, new.username) == ("alice", "alice-2")

    def test_email_of_other_person(self, dbsession):
        self.authenticate(dbsession, sub="old-sub", preferred_username="someone")
        with pytest.raises(OIDCLoginError, match="email address is already used"):
            self.authenticate(dbsession, sub="new-sub", communityUid="someone-else")

    @pytest.mark.parametrize("verified", [False, True])
    def test_not_relinked_by_email_without_community_uid(self, dbsession, verified):
        # e.g. account recreated at the IdP: indistinguishable from someone using the address
        old = self.authenticate(dbsession, sub="old-sub", communityUid=None)
        with pytest.raises(OIDCLoginError, match="email address is already used"):
            self.authenticate(dbsession, sub="new-sub", communityUid=None,
                              email_verified=verified)
        dbsession.refresh(old)
        assert old.oidc_sub == "old-sub"

    def test_case_variants_prefer_exact_name(self, dbsession):
        add_user(dbsession, "Alice-C", "alice@example.com")
        exact = add_user(dbsession, "alice-c", "1@example.com")
        assert self.authenticate(dbsession).id == exact.id

    def test_case_variants_then_email(self, dbsession):
        add_user(dbsession, "Alice-C", "1@example.com")
        same_email = add_user(dbsession, "ALICE-C", "alice@example.com")
        assert self.authenticate(dbsession).id == same_email.id

    def test_ambiguous_username(self, dbsession):
        add_user(dbsession, "Alice-C", "1@example.com")
        add_user(dbsession, "ALICE-C", "2@example.com")
        with pytest.raises(OIDCLoginError, match="several"):
            self.authenticate(dbsession)

    def test_email_owned_by_other_user_is_not_taken(self, dbsession):
        user = self.authenticate(dbsession, email="old@example.com")
        other = add_user(dbsession, "grace", "alice@example.com")
        assert self.authenticate(dbsession).id == user.id
        dbsession.refresh(user)
        dbsession.refresh(other)
        assert (user.email, other.email) == ("old@example.com", "alice@example.com")

    def test_configurable_username_claim(self, dbsession, oidc_settings):
        oidc_settings.username_claim = "nickname"
        assert self.authenticate(dbsession).username == "alice-nick"

    def test_missing_username_claim(self, dbsession):
        with pytest.raises(OIDCLoginError, match="preferred_username"):
            self.authenticate(dbsession, preferred_username=None)

    @pytest.mark.parametrize("claim", ["iss", "sub"])
    def test_missing_identity(self, dbsession, claim):
        with pytest.raises(OIDCLoginError, match="required claims"):
            self.authenticate(dbsession, **{claim: None})

    def test_moved_suseid_application_keeps_accounts(self, dbsession):
        user = self.authenticate(dbsession)
        moved = self.authenticate(dbsession, iss="https://id.suse.com/application/o/new/")
        assert moved.id == user.id and moved.oidc_issuer == "https://id.suse.com/application/o/new/"

    def test_concurrent_first_login(self, dbsession, monkeypatch):
        def racing_create(backend, claims):
            # the other request wins the race
            user = add_user(dbsession, claims["preferred_username"], claims["email"])
            user.oidc_issuer, user.oidc_sub = claims["iss"], claims["sub"]
            dbsession.commit()
            raise IntegrityError("insert", {}, Exception("duplicate key"))
        monkeypatch.setattr(Backend, "create_user", racing_create)
        assert self.authenticate(dbsession).username == "alice"

    def test_community_uid_is_stored(self, dbsession):
        assert self.authenticate(dbsession).oidc_community_uid == "alice-c"


class TestUsernameAsSubject:
    """SUSEID's subject mode: `sub` is the username and changes with it"""

    @pytest.fixture(autouse=True)
    def _settings(self, oidc_settings):
        pass

    def authenticate(self, db, username, email, community_uid="alice-c"):
        claims = {"iss": ISSUER, "sub": username, "preferred_username": username,
                  "nickname": username, "email": email, "communityUid": community_uid}
        return Backend(db=db).authenticate_claims({k: v for k, v in claims.items() if v})

    def test_rename(self, dbsession):
        user = self.authenticate(dbsession, "alice", "alice@example.com")
        users = count_users(dbsession)
        renamed = self.authenticate(dbsession, "alice.anders", "alice.anders@example.com")
        assert renamed.id == user.id
        assert (renamed.username, renamed.oidc_sub, renamed.email) == \
               ("alice.anders", "alice.anders", "alice.anders@example.com")
        assert count_users(dbsession) == users

    def test_rename_without_community_uid(self, dbsession):
        # nothing stable links the two identities; an administrator has to
        user = self.authenticate(dbsession, "alice", "alice@example.com", community_uid=None)
        with pytest.raises(OIDCLoginError, match="email address is already used"):
            self.authenticate(dbsession, "alice.anders", "alice@example.com", community_uid=None)
        dbsession.refresh(user)
        assert (user.username, user.oidc_sub) == ("alice", "alice")

    def test_recycled_username_without_community_uid(self, dbsession):
        old = self.authenticate(dbsession, "alice", "alice@example.com")
        with pytest.raises(OIDCLoginError, match="communityUid"):
            self.authenticate(dbsession, "alice", "mallory@example.com", community_uid=None)
        dbsession.refresh(old)
        assert (old.oidc_sub, old.email) == ("alice", "alice@example.com")

    def test_recycled_username(self, dbsession):
        old = self.authenticate(dbsession, "alice", "alice@example.com")
        new = self.authenticate(dbsession, "alice", "alice.b@example.com", community_uid="other")
        assert new.id != old.id
        assert (new.username, new.oidc_sub) == ("alice-2", "alice")
        dbsession.refresh(old)
        assert (old.username, old.oidc_sub, old.oidc_community_uid) == ("alice", None, "alice-c")

        # the previous owner logs in with their new username and gets their account back
        back = self.authenticate(dbsession, "alice.anders", "alice@example.com")
        assert (back.id, back.username, back.oidc_sub) == (old.id, "alice.anders", "alice.anders")

    def test_legacy_ucs_account(self, dbsession):
        # LDAP-era account named after the UCS username, which SUSEID reports as communityUid
        legacy = add_user(dbsession, "jdoe", "jdoe@suse.de")
        user = self.authenticate(dbsession, "john.doe", "john.doe@suse.com", community_uid="jdoe")
        assert user.id == legacy.id
        assert (user.username, user.email, user.oidc_community_uid) == \
               ("john.doe", "john.doe@suse.com", "jdoe")
