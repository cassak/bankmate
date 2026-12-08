"""Пароли (scrypt) и токены доступа (JWT HS256)."""

import hashlib
import hmac
import secrets
import time
import uuid
from dataclasses import dataclass
from typing import Literal

import jwt

from bankmate.config import get_settings

Role = Literal["analyst", "operator", "supervisor"]
ROLES: tuple[Role, ...] = ("analyst", "operator", "supervisor")
ALGORITHM = "HS256"
ISSUER = "bankmate"

# scrypt из стандартной библиотеки: устойчив к перебору на GPU, без внешних зависимостей
_SCRYPT = {"n": 2**14, "r": 8, "p": 1, "dklen": 32}


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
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


@dataclass(frozen=True)
class User:
    username: str
    role: Role
    full_name: str = ""

    def can(self, minimum: Role) -> bool:
        return ROLES.index(self.role) >= ROLES.index(minimum)


class InvalidTokenError(Exception):
    pass


def _secret() -> str:
    secret = get_settings().jwt_secret
    if len(secret) < 32:
        raise RuntimeError("JWT_SECRET is not set (min 32 chars): run `make env`")
    return secret


def issue_token(user: User, ttl_seconds: int | None = None) -> str:
    now = int(time.time())
    ttl = ttl_seconds or get_settings().jwt_ttl_hours * 3600
    # jti — идентификатор токена: по нему токен отзывается при выходе (deps.revoke)
    claims = {"sub": user.username, "role": user.role, "name": user.full_name,
              "iss": ISSUER, "iat": now, "exp": now + ttl, "jti": uuid.uuid4().hex}  # fmt: skip
    return jwt.encode(claims, _secret(), algorithm=ALGORITHM)


def read_token(token: str) -> User:
    return decode_token(token)[0]


def decode_token(token: str) -> tuple[User, dict]:
    """Проверенный токен → (сотрудник, claims)."""
    try:
        claims = jwt.decode(
            token, _secret(), algorithms=[ALGORITHM], issuer=ISSUER,
            options={"require": ["sub", "role", "exp", "iss"]},
        )  # fmt: skip
    except jwt.PyJWTError as e:
        raise InvalidTokenError(str(e)) from e
    if claims["role"] not in ROLES:
        raise InvalidTokenError("unknown role")
    return User(claims["sub"], claims["role"], claims.get("name", "")), claims
