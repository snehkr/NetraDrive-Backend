import hashlib
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import Depends
from fastapi.concurrency import run_in_threadpool
from fastapi.security import OAuth2PasswordBearer
from jose import JWTError, jwt
from passlib.context import CryptContext

from app.config import settings
from app.database import user_collection
from app.models.user import UserInDB
from app.utils.exceptions import credentials_exception

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/token")

# --- REFRESH TOKEN SETTINGS ---
REFRESH_SECRET_KEY = settings.secret_key + "_refresh"
REFRESH_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7  # 7 days


def _normalize_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


# bcrypt takes ~250 ms of pure CPU. Run it in a worker thread, otherwise every
# login freezes uploads and streams for everyone.
async def verify_password(plain_password: str, hashed_password: str) -> bool:
    return await run_in_threadpool(
        pwd_context.verify, _normalize_password(plain_password), hashed_password
    )


async def get_password_hash(password: str) -> str:
    return await run_in_threadpool(pwd_context.hash, _normalize_password(password))


def password_fingerprint(hashed_password: str) -> str:
    """Changes whenever the password does, which makes reset links single-use."""
    return hashlib.sha256(hashed_password.encode("utf-8")).hexdigest()[:16]


# --- TOKENS ---
def create_token(data: dict, minutes: float, secret: str = settings.secret_key) -> str:
    expire = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    return jwt.encode({**data, "exp": expire}, secret, algorithm=settings.algorithm)


def decode_token(token: str, token_type: str) -> dict:
    """Decode a purpose-specific token (verification, reset, stream)."""
    payload = jwt.decode(token, settings.secret_key, algorithms=[settings.algorithm])
    if payload.get("type") != token_type or not payload.get("sub"):
        raise JWTError("Wrong token type")
    return payload


def create_access_token(data: dict) -> str:
    return create_token(
        {**data, "type": "access"}, settings.access_token_expire_minutes
    )


def create_refresh_token(data: dict) -> str:
    return create_token(data, REFRESH_TOKEN_EXPIRE_MINUTES, REFRESH_SECRET_KEY)


def create_token_pair(user: dict) -> dict:
    claims = {"sub": user["username"], "tv": user.get("token_version", 0)}
    return {
        "access_token": create_access_token(claims),
        "refresh_token": create_refresh_token(claims),
        "token_type": "bearer",
    }


async def _user_from_claims(payload: dict) -> dict:
    username = payload.get("sub")
    if not username:
        raise credentials_exception
    user = await user_collection.find_one({"username": username})
    # token_version is bumped on every password change, which signs out all
    # older sessions. Tokens issued before it existed count as version 0.
    if user is None or payload.get("tv", 0) != user.get("token_version", 0):
        raise credentials_exception
    return user


async def user_from_access_token(token: str) -> UserInDB:
    try:
        payload = jwt.decode(
            token, settings.secret_key, algorithms=[settings.algorithm]
        )
    except JWTError:
        raise credentials_exception
    # Verification, reset and stream tokens share this secret but must never
    # work as a login. Tokens without a type predate the claim.
    if payload.get("type", "access") != "access":
        raise credentials_exception
    return UserInDB(**await _user_from_claims(payload))


async def user_from_refresh_token(token: str) -> dict:
    try:
        payload = jwt.decode(
            token, REFRESH_SECRET_KEY, algorithms=[settings.algorithm]
        )
    except JWTError:
        raise credentials_exception
    return await _user_from_claims(payload)


async def get_current_user(token: Annotated[str, Depends(oauth2_scheme)]) -> UserInDB:
    return await user_from_access_token(token)
