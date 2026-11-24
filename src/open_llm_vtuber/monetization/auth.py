"""Email/password accounts with signed bearer tokens.

Tokens are HS256 JWTs produced with the standard library. The algorithm is fixed
server-side (the token header is never trusted to pick it), signatures are
compared in constant time, and expiry is always enforced.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, Field

from .settings import MonetizationSettings
from .store import EmailTaken, MonetizationStore, User
from .tiers import entitlements_for

_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}
_JWT_HEADER = {"alg": "HS256", "typ": "JWT"}


# ---- passwords


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, salt_hex, digest_hex = stored.split("$")
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), **_SCRYPT)
    return hmac.compare_digest(digest.hex(), digest_hex)


# A fixed hash so failed logins for unknown emails cost the same time as real ones.
_DUMMY_HASH = hash_password("timing-equaliser")


# ---- tokens


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def create_token(
    user_id: str, secret: str, ttl_seconds: int, now: float | None = None
) -> str:
    issued = int(now if now is not None else time.time())
    payload = {"sub": user_id, "iat": issued, "exp": issued + ttl_seconds}
    signing_input = (
        f"{_b64(json.dumps(_JWT_HEADER, separators=(',', ':')).encode())}."
        f"{_b64(json.dumps(payload, separators=(',', ':')).encode())}"
    )
    sig = hmac.new(secret.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64(sig)}"


def decode_token(token: str, secret: str, now: float | None = None) -> Optional[str]:
    """Return the user id for a valid, unexpired token, else None."""
    try:
        header_b64, payload_b64, sig_b64 = token.split(".")
        expected = hmac.new(
            secret.encode(), f"{header_b64}.{payload_b64}".encode(), hashlib.sha256
        ).digest()
        if not hmac.compare_digest(expected, _unb64(sig_b64)):
            return None
        if json.loads(_unb64(header_b64)) != _JWT_HEADER:
            return None
        payload = json.loads(_unb64(payload_b64))
        exp = payload["exp"]
        sub = payload["sub"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(sub, str) or not isinstance(exp, int):
        return None
    if (now if now is not None else time.time()) >= exp:
        return None
    return sub


# ---- service + routes


class Credentials(BaseModel):
    email: str = Field(..., min_length=3, max_length=254)
    password: str = Field(..., min_length=8, max_length=200)


class AuthService:
    def __init__(
        self, store: MonetizationStore, settings: MonetizationSettings
    ) -> None:
        self.store = store
        self.settings = settings

    def issue(self, user: User) -> str:
        return create_token(
            user.id, self.settings.jwt_secret, self.settings.jwt_ttl_hours * 3600
        )

    def user_from_token(self, token: Optional[str]) -> Optional[User]:
        if not token:
            return None
        user_id = decode_token(token, self.settings.jwt_secret)
        return self.store.get_user(user_id) if user_id else None

    def current_user(self, authorization: Optional[str] = Header(None)) -> User:
        token = None
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
        user = self.user_from_token(token)
        if user is None:
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                "Invalid or expired token",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return user


def _validate_email(email: str) -> str:
    email = email.strip().lower()
    local, _, domain = email.partition("@")
    if not local or "." not in domain or " " in email:
        raise HTTPException(422, "Invalid email")
    return email


def build_auth_router(auth: AuthService) -> APIRouter:
    router = APIRouter(prefix="/auth", tags=["auth"])

    def _account(user: User) -> dict:
        ent = entitlements_for(user.tier)
        return {
            "id": user.id,
            "email": user.email,
            "tier": user.tier.value,
            "subscription_status": user.subscription_status,
            "modes": sorted(ent.modes),
            "voice_seconds_per_day": ent.voice_seconds_per_day,
            "vision_calls_per_day": ent.vision_calls_per_day,
        }

    @router.post("/signup", status_code=201)
    def signup(body: Credentials) -> dict:
        email = _validate_email(body.email)
        try:
            user = auth.store.create_user(email, hash_password(body.password))
        except EmailTaken:
            raise HTTPException(status.HTTP_409_CONFLICT, "Email already registered")
        return {"token": auth.issue(user), "account": _account(user)}

    @router.post("/login")
    def login(body: Credentials) -> dict:
        user = auth.store.get_user_by_email(body.email.strip())
        if user is None:
            verify_password(body.password, _DUMMY_HASH)
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Wrong email or password")
        if not verify_password(body.password, user.password_hash):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Wrong email or password")
        return {"token": auth.issue(user), "account": _account(user)}

    @router.get("/me")
    def me(user: User = Depends(auth.current_user)) -> dict:
        return _account(user)

    return router
