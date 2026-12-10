"""
End-to-end OIDC login against a real Authentik (the software behind SUSEID).

    docker compose -f dev/oidc/docker-compose.yml up -d
    AIMAAS_OIDC_LIVE=http://localhost:9000 PG_PORT=5433 pytest backend/tests/test_oidc_live.py

Users and their scenarios are defined in dev/oidc/blueprints/aimaas.yaml.
"""
import os
import re
from typing import Optional
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from .. import create_app
from ..auth import oidc
from ..auth.models import User
from ..config import settings
from ..database import get_db
from .test_oidc import add_user, count_users


AUTHENTIK = os.environ.get("AIMAAS_OIDC_LIVE", "").rstrip("/")
APP = "http://localhost:8000"
pytestmark = pytest.mark.skipif(not AUTHENTIK, reason="set AIMAAS_OIDC_LIVE to an Authentik URL")


class LoginStuck(Exception):
    """The IdP did not send the browser back to aimaas."""


class Browser:
    """Just enough of a browser to get through Authentik's flow executor."""

    def __init__(self):
        self.idp = httpx.Client(follow_redirects=False, timeout=30)

    def run_flow(self, url: str, username: str, password: str) -> str:
        parts = urlsplit(url)
        slug = parts.path.strip("/").split("/")[-1]
        api = f"{AUTHENTIK}/api/v3/flows/executor/{slug}/?" + urlencode({"query": parts.query})
        response = self.idp.get(api)
        for _ in range(6):
            while response.status_code == 302:
                location = urljoin(api, response.headers["location"])
                if "/api/v3/flows/executor/" not in location:
                    return location
                response = self.idp.get(location)
            challenge = response.json()
            if challenge.get("response_errors"):
                raise LoginStuck(str(challenge["response_errors"]))
            component = challenge.get("component")
            if component == "xak-flow-redirect":
                return urljoin(url, challenge["to"])
            if component == "ak-stage-identification":
                if username is None:
                    # parked on the login page
                    return url
                answer = {"uid_field": username}
                if challenge.get("password_fields"):
                    answer["password"] = password
            elif component == "ak-stage-password":
                answer = {"password": password}
            else:
                raise LoginStuck(f"{component}: {challenge.get('error_message') or challenge}")
            response = self.idp.post(api, json={"component": component, **answer})
        raise LoginStuck("too many flow stages")

    def follow(self, url: str, username: Optional[str] = None,
               password: Optional[str] = None) -> str:
        """Follow redirects and flows at the IdP until the browser is sent back to aimaas."""
        for _ in range(10):
            if url.startswith(APP):
                return url
            if urlsplit(url).path.startswith("/if/flow/"):
                next_url = self.run_flow(url, username, password)
                if next_url == url:
                    return url
                url = next_url
                continue
            response = self.idp.get(url)
            if "location" not in response.headers:
                denied = re.search(r"permission denied|access denied", response.text, re.I)
                raise LoginStuck(denied.group(0) if denied else f"{response.status_code} at {url}")
            url = urljoin(url, response.headers["location"])
        raise LoginStuck("too many redirects")

    def login(self, app: TestClient, username: str, password: str = "password",
              next: Optional[str] = None):
        params = {"next": next} if next else {}
        url = app.get("/oidc/login", params=params, follow_redirects=False).headers["location"]
        callback = self.follow(url, username, password)
        response = app.get(callback[len(APP):], follow_redirects=False)
        target, _, fragment = response.headers["location"].partition("#")
        return target, {k: v[0] for k, v in parse_qs(fragment).items()}


@pytest.fixture
def app(dbsession, monkeypatch):
    monkeypatch.setattr(settings, "auth_backends", "oidc,local")
    monkeypatch.setattr(settings.oidc, "client_id", "aimaas-dev")
    monkeypatch.setattr(settings.oidc, "client_secret", "aimaas-dev-secret")
    monkeypatch.setattr(settings.oidc, "server_metadata_url",
                        f"{AUTHENTIK}/application/o/aimaas/.well-known/openid-configuration")
    monkeypatch.setattr(settings.oidc, "redirect_uri", None)
    monkeypatch.setattr(settings.oidc, "frontend_url", "")
    monkeypatch.setattr(settings.oidc, "cookie_secure", False)
    monkeypatch.setattr(settings.oidc, "username_claim", "preferred_username")
    monkeypatch.setattr(settings.oidc, "post_logout_redirect_uri", None)
    client = oidc.build_client()
    monkeypatch.setattr(oidc, "get_client", lambda: client)

    # aimaas accounts as they'd exist from earlier LDAP logins
    add_user(dbsession, "bob", "Bob@Example.COM")
    add_user(dbsession, "carol", "carol.old@example.com")
    add_user(dbsession, "erin", "erin@example.com", active=False)
    add_user(dbsession, "frank", "frank@example.com")
    add_user(dbsession, "grace", "grace@example.com")

    application = create_app(session=dbsession)
    application.dependency_overrides[get_db] = lambda: dbsession
    return TestClient(application, base_url=APP)


def get_user(db, username):
    return db.execute(select(User).where(User.username == username)).scalar_one()


def test_new_user(app, dbsession):
    users = count_users(dbsession)
    target, result = Browser().login(app, "alice", next="/schema/person")

    assert target == "/schema/person"
    assert result["username"] == "alice"
    alice = get_user(dbsession, "alice")
    assert (alice.oidc_sub, alice.oidc_community_uid) == ("alice", "alice")  # sub is the username
    assert alice.email == "alice@example.com"
    # Authentik < 2026 maps the full name to given_name and has no family_name
    assert (alice.firstname, alice.lastname) in (("Alice", "Anders"), ("Alice Anders", None))
    assert count_users(dbsession) == users + 1
    response = app.get("/users", headers={"Authorization": f"Bearer {result['oidc_token']}"})
    assert response.status_code == 200


def test_returning_user_and_idp_session(app, dbsession):
    browser = Browser()
    first = browser.login(app, "alice")[1]["username"]
    users = count_users(dbsession)
    # still logged in at the IdP: no credentials needed
    second = browser.login(app, "alice", password="not-asked-for")[1]["username"]
    assert first == second
    assert count_users(dbsession) == users


def test_not_linked_by_unverified_email(app, dbsession):
    # Authentik sends email_verified=false, so the address proves nothing
    users = count_users(dbsession)
    _, result = Browser().login(app, "bob")
    assert "email address is already used" in result["oidc_error"]
    assert get_user(dbsession, "bob").oidc_sub is None
    assert count_users(dbsession) == users


def test_linked_by_community_uid_and_email_updated(app, dbsession):
    _, result = Browser().login(app, "carol")
    assert result["username"] == "carol"
    assert get_user(dbsession, "carol").email == "carol.new@example.com"


def test_missing_email(app, dbsession):
    users = count_users(dbsession)
    _, result = Browser().login(app, "dave")
    assert "required claims" in result["oidc_error"]
    assert count_users(dbsession) == users


def test_deactivated_account(app, dbsession):
    _, result = Browser().login(app, "erin")
    assert result["oidc_error"] == "Your aimaas account is deactivated."
    assert get_user(dbsession, "erin").is_active is False


def test_email_taken_by_other_account(app, dbsession):
    _, result = Browser().login(app, "frank")
    assert result["username"] == "frank"
    assert get_user(dbsession, "frank").email == "frank@example.com"
    assert get_user(dbsession, "grace").email == "grace@example.com"


def test_not_allowed_at_idp(app, dbsession):
    users = count_users(dbsession)
    with pytest.raises(LoginStuck, match="(?i)denied"):
        Browser().login(app, "mallory")
    assert count_users(dbsession) == users


def test_wrong_password(app, dbsession):
    users = count_users(dbsession)
    with pytest.raises(LoginStuck):
        Browser().login(app, "alice", password="wrong")
    assert count_users(dbsession) == users


def test_wrong_client_secret(app, monkeypatch):
    monkeypatch.setattr(oidc.get_client(), "client_secret", "wrong")
    _, result = Browser().login(app, "alice")
    assert result["oidc_error"] == "Login via SUSEID failed."


def test_callback_replay(app):
    url = app.get("/oidc/login", follow_redirects=False).headers["location"]
    callback = Browser().follow(url, "alice", "password")[len(APP):]
    assert "oidc_token=" in app.get(callback, follow_redirects=False).headers["location"]
    assert "oidc_error=" in app.get(callback, follow_redirects=False).headers["location"]


def test_idp_down(app, monkeypatch):
    monkeypatch.setattr(settings.oidc, "server_metadata_url",
                        "http://127.0.0.1:9/.well-known/openid-configuration")
    client = oidc.build_client()
    monkeypatch.setattr(oidc, "get_client", lambda: client)
    location = app.get("/oidc/login", follow_redirects=False).headers["location"]
    assert location.startswith("/#oidc_error=") and "unavailable" in location


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def authentik_api():
    api = httpx.Client(base_url=f"{AUTHENTIK}/api/v3",
                       headers={"Authorization": "Bearer aimaas-dev-api-token"}, timeout=30)

    def update(current_username, **changes):
        pk = api.get("/core/users/", params={"username": current_username}).json()["results"][0]["pk"]
        api.patch(f"/core/users/{pk}/", json=changes).raise_for_status()
    return update


def test_rename_at_idp(app, dbsession, authentik_api):
    """A name change at SUSEID: new username, hence new sub, and new email"""
    _, first = Browser().login(app, "henry")
    henry = get_user(dbsession, "henry")
    authentik_api("henry", username="henry.hill", email="henry.hill@example.com")
    try:
        _, second = Browser().login(app, "henry.hill")
    finally:
        authentik_api("henry.hill", username="henry", email="henry@example.com")

    assert second["username"] == "henry.hill"
    dbsession.refresh(henry)
    assert (henry.username, henry.oidc_sub, henry.email) == \
           ("henry.hill", "henry.hill", "henry.hill@example.com")
    # tokens issued before the rename stay valid
    assert app.get("/users", headers=bearer(first["oidc_token"])).status_code == 200


def test_logout_ends_idp_session(app):
    browser = Browser()
    token = browser.login(app, "alice")[1]["oidc_token"]

    logout_url = app.post("/logout", headers=bearer(token)).json()["logout_url"]
    assert logout_url.startswith(f"{AUTHENTIK}/application/o/aimaas/end-session/")
    assert app.get("/users", headers=bearer(token)).status_code == 401

    landed = browser.follow(logout_url)
    # Authentik >= 2026 honours post_logout_redirect_uri; older versions (SUSEID runs 2025.12)
    # leave the browser on their login page
    assert landed.startswith(f"{APP}/") or "/if/flow/" in landed
    # credentials are asked for again (cf. test_returning_user_and_idp_session)
    with pytest.raises(LoginStuck):
        browser.login(app, "alice", password="wrong")
    assert "oidc_token" in browser.login(app, "alice")[1]


def test_password_session_logout(app):
    token = app.post("/login", data={"username": "tester", "password": "password"}).json()
    response = app.post("/logout", headers=bearer(token["access_token"]))
    assert response.json() == {"logout_url": None}
    assert app.get("/users", headers=bearer(token["access_token"])).status_code == 401
