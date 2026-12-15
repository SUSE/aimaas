"""
Login via OpenID Connect (SUSEID / Authentik), authorization code flow with PKCE.

The browser is redirected to the IdP and back to ``/oidc/callback``; afterwards it is sent to the
frontend with the regular aimaas access token in the URL fragment (never sent to any server).
"""
import logging
import re
import secrets
from datetime import timedelta
from functools import lru_cache
from typing import Dict, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from authlib.common.errors import AuthlibBaseError
from authlib.integrations.base_client import MismatchingStateError, OAuthError
from authlib.integrations.starlette_client import OAuth
from fastapi import APIRouter, Depends, Request
from joserfc.errors import JoseError
from sqlalchemy.orm import Session
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import RedirectResponse

from ..config import settings
from ..database import get_db
from . import create_access_token
from .backends.oidc import Backend, OIDCLoginError


LOGGER = logging.getLogger(__name__)
SESSION_COOKIE = "aimaas_oidc"
# Like Authlib's state, only the most recently started login per browser is kept
PENDING_KEY = "oidc_pending"

router = APIRouter(prefix="/oidc", tags=["Auth"])


def build_client(**client_kwargs):
    oauth = OAuth()
    return oauth.register(
        name="suseid",
        client_id=settings.oidc.client_id,
        client_secret=settings.oidc.client_secret,
        server_metadata_url=settings.oidc.server_metadata_url,
        client_kwargs={
            "scope": settings.oidc.scopes,
            "code_challenge_method": "S256",
            "timeout": settings.oidc.timeout,
            **client_kwargs,
        },
    )


@lru_cache(maxsize=1)
def get_client():
    return build_client()


def setup(app) -> None:
    if not settings.oidc.client_id or not settings.oidc.client_secret:
        raise ValueError("OIDC auth backend enabled, but OIDC_CLIENT_ID/OIDC_CLIENT_SECRET unset")
    if not settings.oidc.server_metadata_url:
        raise ValueError("OIDC auth backend enabled, but OIDC_SERVER_METADATA_URL unset")
    app.add_middleware(SessionMiddleware, secret_key=settings.secret,
                       session_cookie=SESSION_COOKIE, max_age=15 * 60, same_site="lax",
                       https_only=settings.oidc.cookie_secure)
    app.include_router(router)


def safe_next(value: Optional[str]) -> str:
    """Only allow local paths, so the login can't be abused as an open redirect."""
    if (not value or not value.startswith("/") or value.startswith("//") or "\\" in value
            or any(ord(c) < 0x20 for c in value)):
        return "/"
    return value.split("#", 1)[0]


def safe_attempt(value: Optional[str]) -> Optional[str]:
    """The frontend's random ID of a login attempt, see consumeOidcRedirect in api.js"""
    return value if value and re.fullmatch(r"[A-Za-z0-9_-]{16,64}", value) else None


def frontend_redirect(next_path: str, fragment: Dict[str, str],
                      attempt: Optional[str] = None) -> RedirectResponse:
    target = settings.oidc.frontend_url.rstrip("/") + next_path
    if attempt:
        fragment = {**fragment, "oidc_attempt": attempt}
    return RedirectResponse(f"{target}#{urlencode(fragment)}", status_code=302)


def error_redirect(next_path: str, message: str,
                   attempt: Optional[str] = None) -> RedirectResponse:
    return frontend_redirect(next_path, {"oidc_error": message}, attempt)


@router.get("/login", summary="Start login via OIDC (browser redirect)")
async def oidc_login(request: Request, next: Optional[str] = None,
                     attempt: Optional[str] = None):
    next_path = safe_next(next)
    attempt = safe_attempt(attempt)
    state = secrets.token_urlsafe(32)
    request.session[PENDING_KEY] = {"state": state, "next": next_path, "attempt": attempt}
    redirect_uri = settings.oidc.redirect_uri or str(request.url_for("oidc_callback"))
    try:
        return await get_client().authorize_redirect(request, redirect_uri, state=state)
    except (httpx.HTTPError, AuthlibBaseError, ValueError) as error:
        LOGGER.error("Cannot reach OIDC provider: %r", error)
        request.session.pop(PENDING_KEY, None)
        return error_redirect(next_path, f"{settings.oidc.display_name} is unavailable right now. "
                                         f"Please try again later.", attempt)


async def _fetch_claims(request: Request) -> Tuple[dict, str]:
    client = get_client()
    token = await client.authorize_access_token(request)
    claims = dict(token.get("userinfo") or {})
    if not claims:
        raise OIDCLoginError(f"{settings.oidc.display_name} did not return an ID token.")
    issuer = claims.get("iss")  # validated against the metadata, unlike anything in userinfo
    try:
        userinfo = dict(await client.userinfo(token=token))
    except (httpx.HTTPError, AuthlibBaseError) as error:
        # not fatal, the ID token may already carry everything we need
        LOGGER.warning("Fetching OIDC userinfo failed: %r", error)
        return claims, token["id_token"]
    if userinfo.get("sub") != claims.get("sub"):
        raise OIDCLoginError(f"{settings.oidc.display_name} returned inconsistent user data.")
    claims.update(userinfo, iss=issuer)
    return claims, token["id_token"]


@router.get("/callback", name="oidc_callback", include_in_schema=False)
async def oidc_callback(request: Request, db: Session = Depends(get_db)):
    state = request.query_params.get("state")
    pending = request.session.get(PENDING_KEY) or {}
    next_path, attempt = "/", None
    if state and pending.get("state") == state:
        # a stray or forged callback must not discard the real pending login
        pending = request.session.pop(PENDING_KEY)
        next_path, attempt = pending["next"], pending.get("attempt")
    name = settings.oidc.display_name

    def failed(message: str) -> RedirectResponse:
        return error_redirect(next_path, message, attempt)

    try:
        claims, id_token = await _fetch_claims(request)
        user = Backend(db=db).authenticate_claims(claims)
    except OIDCLoginError as error:
        return failed(str(error))
    except MismatchingStateError:
        return failed("Your login attempt expired or was started in another browser. "
                      "Please try again.")
    except OAuthError as error:
        LOGGER.info("OIDC login failed: %s %s", error.error, error.description)
        if error.error == "access_denied":
            return failed(f"{name} denied the login.")
        return failed(f"Login via {name} failed.")
    except (JoseError, AuthlibBaseError) as error:
        LOGGER.warning("Invalid ID token from OIDC provider: %r", error)
        return failed(f"Login via {name} failed: invalid ID token.")
    except httpx.HTTPError as error:
        LOGGER.error("Cannot reach OIDC provider: %r", error)
        return failed(f"{name} is unavailable right now. Please try again later.")

    access_token, expiration_date = create_access_token(
        db=db, user=user, expires_delta=timedelta(minutes=settings.token_exp_minutes),
        id_token=id_token,
    )
    return frontend_redirect(next_path, {
        "oidc_token": access_token,
        "expires": expiration_date.isoformat(),
        "username": user.username,
    }, attempt)


def post_logout_redirect_uri(request: Request) -> str:
    if settings.oidc.post_logout_redirect_uri:
        return settings.oidc.post_logout_redirect_uri
    if urlsplit(settings.oidc.frontend_url).scheme:
        return settings.oidc.frontend_url.rstrip("/") + "/"
    callback = settings.oidc.redirect_uri or str(request.url_for("oidc_callback"))
    return urljoin(callback, "/")


async def end_session_url(request: Request, id_token: str) -> Optional[str]:
    """URL that ends the session at the IdP (RP-initiated logout), if it supports that."""
    try:
        result = await get_client().create_logout_url(
            post_logout_redirect_uri=post_logout_redirect_uri(request), id_token_hint=id_token
        )
    except (httpx.HTTPError, AuthlibBaseError, RuntimeError) as error:
        LOGGER.error("Cannot log out at OIDC provider: %r", error)
        return None
    # Authlib always adds a state, but nothing checks it on return; it'd only clutter the URL
    parts = urlsplit(result["url"])
    query = [(k, v) for k, v in parse_qsl(parts.query) if k != "state"]
    return urlunsplit(parts._replace(query=urlencode(query)))
