"""
Authentication service — JWT tokens, password hashing, role management.
"""
from datetime import datetime, timedelta, timezone
from app.core.jwt_codec import JWTError
from app.core.token_purpose import LEGACY_ACCESS, decode_for_purpose, mint
from passlib.context import CryptContext
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_db
from app.config import get_settings

settings = get_settings()
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
security = HTTPBearer()


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)


def create_token(data: dict, expires_minutes: int = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + timedelta(
        minutes=expires_minutes or settings.ACCESS_TOKEN_EXPIRE_MINUTES
    )
    to_encode.update({"exp": expire})
    # HS256 is fixed in app.core.jwt_codec; settings.ALGORITHM is no longer consulted,
    # and a key under 32 bytes (including the app/config.py placeholder default) is
    # refused there rather than used.
    # This module's tokens have their own purpose: they are accepted only by
    # decode_token below, never by app.core.security, and the reverse.
    return mint(to_encode, settings.SECRET_KEY, LEGACY_ACCESS)


def decode_token(token: str) -> dict:
    try:
        payload = decode_for_purpose(token, settings.SECRET_KEY, LEGACY_ACCESS)
        return payload
    except JWTError:
        raise HTTPException(status_code=401, detail="Invalid or expired token")


async def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: AsyncSession = Depends(get_db),
):
    from app.models import User
    payload = decode_token(credentials.credentials)
    user_id = payload.get("sub")
    if not user_id:
        raise HTTPException(status_code=401, detail="Invalid token")
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="User not found or inactive")
    return user


def require_role(*roles):
    """Dependency that checks if current user has one of the required roles."""
    async def checker(
        credentials: HTTPAuthorizationCredentials = Depends(security),
        db: AsyncSession = Depends(get_db),
    ):
        user = await get_current_user(credentials, db)
        if user.role not in roles:
            raise HTTPException(status_code=403, detail=f"Role '{user.role}' not authorized. Requires: {', '.join(roles)}")
        return user
    return checker
