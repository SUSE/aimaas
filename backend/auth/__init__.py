import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional,  Tuple, Callable

from fastapi import HTTPException, Depends, Request
from fastapi.security import OAuth2PasswordBearer
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import OctKey
from sqlalchemy import delete
from sqlalchemy.exc import NoResultFound
from sqlalchemy.orm.session import Session
from starlette.status import HTTP_401_UNAUTHORIZED, HTTP_403_FORBIDDEN

from ..config import settings as s
from .context import pwd_context
from ..database import get_db
from ..models import Schema, Entity
from ..schemas.auth import RequirePermission
from .backends import get
from .crud import has_permission
from .enum import PermissionType
from .models import AuthSession, User, Group


oauth2_scheme = OAuth2PasswordBearer(tokenUrl=s.token_url, auto_error=True)


def authenticate_user(db: Session, username: str, password: str) -> Optional[User]:
    _enabled_backends = get()
    for backend_class in _enabled_backends:
        backend = backend_class(db=db)
        user = backend.authenticate(username=username, password=password)
        if user and user.is_active:
            return user


def create_access_token(db: Session, user: User, expires_delta: timedelta,
                        id_token: Optional[str] = None) -> Tuple[str, datetime]:
    now = datetime.now(timezone.utc)
    expire = now + expires_delta
    db.execute(delete(AuthSession).where(AuthSession.expires_at < now))
    session = AuthSession(id=secrets.token_urlsafe(32), user_id=user.id, created_at=now,
                          expires_at=expire, id_token=id_token)
    db.add(session)
    db.commit()
    payload = {'sub': user.username, 'jti': session.id, 'exp': int(expire.timestamp())}
    return jwt.encode({'alg': s.pwd_hash_alg}, payload, OctKey.import_key(s.secret)), expire


async def current_session(token: str = Depends(oauth2_scheme),
                          db: Session = Depends(get_db)) -> AuthSession:
    credentials_exception = HTTPException(
        status_code=HTTP_401_UNAUTHORIZED,
        detail='Could not validate credentials',
        headers={'WWW-Authenticate': 'Bearer'},
    )
    try:
        payload = jwt.decode(token, OctKey.import_key(s.secret), algorithms=[s.pwd_hash_alg]).claims
        jwt.JWTClaimsRegistry().validate(payload)
    except JoseError:
        raise credentials_exception
    # tokens from before server-side sessions have no jti and are no longer accepted
    session = db.get(AuthSession, payload.get('jti') or '')
    if (session is None or session.revoked_at is not None
            or session.expires_at <= datetime.now(timezone.utc)
            or not session.user.is_active):
        raise credentials_exception
    return session


async def authenticated_user(session: AuthSession = Depends(current_session)) -> User:
    return session.user


def revoke_session(db: Session, session: AuthSession) -> None:
    session.revoked_at = datetime.now(timezone.utc)
    session.id_token = None  # only needed for logging out at the IDP, so less sensitive data is at rest
    db.commit()


def authorized_user(required_permission: RequirePermission) -> Callable:
    def schema_slug_from_entity_url(request: Request) -> str:
        match = re.search("/entity/(?P<schema_slug>[^/]+)/", request.url.path)
        if not match:
            raise ValueError("URL does not contain a schema slug")

        return match.group("schema_slug")

    async def is_authorized(request: Request, db: Session = Depends(get_db),
                            user: User = Depends(authenticated_user)) -> User:
        if isinstance(required_permission.target, (Schema, Entity)):
            if not getattr(required_permission.target, "id", None):
                id_or_slug = request.path_params.get("id_or_slug", None)
                if id_or_slug is not None:
                    try:
                        required_permission.target.id = int(id_or_slug)
                    except (ValueError, TypeError):
                        Model = required_permission.target.__class__
                        query = db.query(Model.id).filter(Model.slug == id_or_slug)
                        if isinstance(required_permission.target, Entity):
                            # Caveat, entities in different schemas are allowed to have the same
                            # slug!
                            schema_slug = schema_slug_from_entity_url(request)
                            query = query.join(Schema).filter(Schema.slug == schema_slug)
                        try:
                            required_permission.target.id = query.one()[0]
                        except NoResultFound:
                            required_permission.target = None
                else:
                    required_permission.target = None
            if isinstance(required_permission.target, Entity):
                schema_slug = schema_slug_from_entity_url(request)
                required_permission.target.schema_id = db.query(Schema.id) \
                                                         .filter(Schema.slug == schema_slug) \
                                                         .one()[0]
        elif isinstance(required_permission.target, Group):
            group_id = request.path_params.get("group_id", None)
            required_permission.target.id = int(group_id)
        elif required_permission.target is not None:
            raise TypeError(f"Permission management for type {type(required_permission.target)} "
                            f"not supported")
        hp = has_permission(user=user, permission=required_permission, db=db)
        if not hp:
            raise HTTPException(
                status_code=HTTP_403_FORBIDDEN,
                detail="You are not authorized for this action"
            )
        return user

    return is_authorized
