"""
Map OIDC claims to aimaas users.

Accounts are bound to ``iss`` and ``sub`` (``sub`` is only unique per issuer). With the generic
``oidc`` backend, that pair identifies the account; username and email follow the claims. The rest
of this text is about ``suseid``.

SUSEID uses the username as ``sub``, so ``sub`` changes when someone is renamed there. Accounts
therefore remember both ``sub`` and ``communityUid`` (which survives renames) and are found again via
either; username and email then follow whatever the IdP reports.

LDAP-era accounts (named after the old UCS username, i.e. ``communityUid``) are linked on first
login. Email addresses only link accounts if the IdP says they are verified (SUSEID never does), and
then only unbound accounts without a local password.
"""
import logging
from typing import List, Optional

from sqlalchemy import func, select
from sqlalchemy.exc import DataError, IntegrityError

from ...config import settings
from ...schemas.auth import UserCreateSchema
from ..crud import create_user
from ..models import User
from .abstract import AbstractBackend


LOGGER = logging.getLogger(__name__)


class OIDCLoginError(Exception):
    """Login refused; the message is safe to show to the user."""


class Backend(AbstractBackend):
    def authenticate(self, username: str, password: str) -> Optional[User]:
        # OIDC users log in via redirect, never with a password
        return None

    def _username_taken(self, username: str, user: Optional[User] = None) -> bool:
        query = select(User.id).where(func.lower(User.username) == username.lower())
        if user is not None:
            query = query.where(User.id != user.id)
        return self.db.execute(query).first() is not None

    def _first(self, *conditions) -> Optional[User]:
        return self.db.execute(select(User).where(*conditions)).scalars().first()

    @staticmethod
    def _other_person(user: User, claims: dict) -> bool:
        """Whether the account bound to this `sub` belongs to someone else (recycled username)."""
        if not settings.suseid:
            return False  # generic providers don't reuse or change `sub`
        stored, claimed = user.oidc_community_uid, claims.get('communityUid')
        if stored and claimed:
            return stored != claimed
        if stored:
            # can't tell, and unbinding on a single incomplete answer would lock the owner out
            raise OIDCLoginError(
                f'{settings.oidc.display_name} did not provide your communityUid. '
                f'Please contact an administrator.'
            )
        # nothing stable to compare; the email is the best hint left
        return user.email.lower() != claims['email'].lower()

    @staticmethod
    def _has_local_password(user: User) -> bool:
        # LDAP and OIDC accounts have none; local ones (e.g. admins) must never be linked
        return bool(user.password)

    def find_user(self, claims: dict) -> Optional[User]:
        user = self._first(User.oidc_issuer == claims['iss'], User.oidc_sub == claims['sub'])
        if user is not None and self._other_person(user, claims):
            # the username was given to someone else at the IdP
            LOGGER.warning("OIDC subject %s now belongs to communityUid %s; unbinding %r (%s)",
                           claims['sub'], claims.get('communityUid'), user.username,
                           user.oidc_community_uid)
            user.oidc_issuer = user.oidc_sub = None
            self.db.commit()
            user = None
        if user is not None:
            return user

        if claims.get('communityUid'):
            # renamed at the IdP, so `sub` changed
            user = self._first(User.oidc_community_uid == claims['communityUid'])
            if user is not None:
                return user
        return self.find_legacy_user(claims)

    def find_legacy_user(self, claims: dict) -> Optional[User]:
        """
        Link an LDAP-era account: named after the UCS username, which SUSEID reports as
        communityUid, or else with the same verified email address. Self-chosen claims like
        preferred_username are deliberately not used.
        """
        community_uid = claims.get('communityUid')
        if community_uid:
            users = self.db.execute(select(User).where(
                func.lower(User.username) == community_uid.lower(),
                User.oidc_sub.is_(None), User.oidc_community_uid.is_(None),
            )).scalars().all()
            users = [u for u in users if not self._has_local_password(u)]
            if len(users) > 1:
                chosen = self._pick_case_variant(users, claims)
                if chosen is not None:
                    LOGGER.warning("communityUid %s matches %s, linking %r", community_uid,
                                   [u.username for u in users], chosen.username)
                    users = [chosen]
            if len(users) > 1:
                raise OIDCLoginError(
                    f'Your {settings.oidc.display_name} account matches several aimaas accounts '
                    f'({community_uid}). Please contact an administrator.'
                )
            if users:
                return users[0]

        user = self._first(func.lower(User.email) == claims['email'].lower())
        if user is None:
            return None
        # Anyone can put any address into an unverified email claim. Accounts already bound to an
        # OIDC identity are only found via sub/communityUid, never taken over by email.
        if (claims.get('email_verified') is not True
                or user.oidc_sub is not None or user.oidc_community_uid is not None
                or self._has_local_password(user)):
            raise OIDCLoginError(
                'Your email address is already used by another aimaas account. '
                'Please contact an administrator.'
            )
        return user

    @staticmethod
    def _pick_case_variant(users: List[User], claims: dict) -> Optional[User]:
        """
        Several accounts are named like communityUid, differing only in case (e.g. one created by
        hand, one by an LDAP login). Prefer the exact name, which LDAP logins use, then the same
        email address. Both only choose among accounts named after this person.
        """
        for matches in (lambda u: u.username == claims['communityUid'],
                        lambda u: u.email.lower() == claims['email'].lower()):
            found = [u for u in users if matches(u)]
            if len(found) == 1:
                return found[0]
        return None

    def update_user(self, user: User, claims: dict) -> User:
        if (user.oidc_issuer, user.oidc_sub) != (claims['iss'], claims['sub']):
            LOGGER.info("Binding %r to OIDC subject %s of %s (was %s of %s)", user.username,
                        claims['sub'], claims['iss'], user.oidc_sub, user.oidc_issuer)
            user.oidc_issuer, user.oidc_sub = claims['iss'], claims['sub']

        community_uid = claims.get('communityUid')
        if community_uid and user.oidc_community_uid != community_uid:
            holder = self._first(User.oidc_community_uid == community_uid)
            if holder is not None and holder.id != user.id:
                LOGGER.warning("communityUid %s already belongs to %r, not storing it for %r",
                               community_uid, holder.username, user.username)
            else:
                user.oidc_community_uid = community_uid

        username = claims[settings.oidc.username_claim]
        if user.username != username:
            if self._username_taken(username, user):
                LOGGER.warning("Cannot rename %r to %r: username already taken",
                               user.username, username)
            else:
                LOGGER.info("Renaming %r to %r", user.username, username)
                user.username = username

        email = claims['email']
        if user.email != email:
            owner = self._first(func.lower(User.email) == email.lower())
            if owner is not None and owner.id != user.id:
                LOGGER.warning('Not updating email of %r: %s already belongs to %r',
                               user.username, email, owner.username)
            else:
                user.email = email

        self.db.commit()
        return user

    def create_user(self, claims: dict) -> User:
        wanted = username = claims[settings.oidc.username_claim]
        suffix = 1
        while self._username_taken(username):
            # e.g. a recycled username whose previous owner hasn't logged in since their rename
            suffix += 1
            if suffix > 20:
                raise OIDCLoginError('Could not find a free username for your aimaas account.')
            username = f"{wanted}-{suffix}"
        data = UserCreateSchema(
            username=username,
            email=claims['email'],
            firstname=claims.get('given_name'),
            lastname=claims.get('family_name'),
            password=None,
        )
        user = create_user(db=self.db, data=data)
        user.oidc_issuer, user.oidc_sub = claims['iss'], claims['sub']
        user.oidc_community_uid = claims.get('communityUid') or None
        self.db.commit()
        return user

    @staticmethod
    def verify_claims(claims: dict) -> None:
        name = settings.oidc.display_name
        if not claims.get('iss') or not claims.get('sub') or not claims.get('email'):
            raise OIDCLoginError(f'{name} did not provide the required claims (iss, sub, email).')
        if not claims.get(settings.oidc.username_claim):
            # e.g. Google has no preferred_username; OIDC_USERNAME_CLAIM=email works everywhere
            LOGGER.warning("OIDC claim %r missing, check OIDC_USERNAME_CLAIM",
                           settings.oidc.username_claim)
            raise OIDCLoginError(
                f'{name} did not provide the username claim "{settings.oidc.username_claim}".'
            )

    def authenticate_claims(self, claims: dict) -> User:
        self.verify_claims(claims)
        if not settings.suseid:
            # communityUid is SUSE specific; anyone else's providers must not steer account matching
            claims = {k: v for k, v in claims.items() if k != 'communityUid'}
        for attempt in range(2):
            try:
                user = self.find_user(claims)
                user = self.create_user(claims) if user is None else self.update_user(user, claims)
                break
            except IntegrityError:
                # a concurrent login of the same person changed the same rows; look again
                self.db.rollback()
                if attempt:
                    raise OIDCLoginError('Could not update your aimaas account. Please try again.')
            except DataError as error:
                self.db.rollback()
                LOGGER.warning("Cannot store OIDC claims: %s", error)
                raise OIDCLoginError(f'Your {settings.oidc.display_name} account data could not '
                                     f'be stored in aimaas.')

        # Unlike SMASH, don't reactivate: deactivation in aimaas is a deliberate admin action
        if not user.is_active:
            raise OIDCLoginError('Your aimaas account is deactivated.')
        return user
