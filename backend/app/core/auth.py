import asyncio
import logging
import time
from typing import Any, Dict, Optional

import jwt
from fastapi import Header, HTTPException
from jwt import PyJWKClient
from pydantic import BaseModel

from app.core.config import settings
from app.core.http_client import get_http_client

logger = logging.getLogger("docmind.auth")


class AuthenticatedUser(BaseModel):
    id: str
    email: Optional[str] = None
    user_metadata: Dict[str, Any] = {}


class _JWKSCache:
    def __init__(self) -> None:
        self._client: Optional[PyJWKClient] = None
        self._url: str = ""
        self._expires_at: float = 0.0

    def get_signing_key(self, token: str) -> Any:
        if not settings.SUPABASE_URL:
            raise RuntimeError("SUPABASE_URL not configured")
        jwks_url = f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/.well-known/jwks.json"
        now = time.monotonic()
        if self._client is None or self._url != jwks_url or now >= self._expires_at:
            self._client = PyJWKClient(
                jwks_url,
                cache_keys=True,
                lifespan=settings.JWKS_CACHE_TTL_SECONDS,
            )
            self._url = jwks_url
            self._expires_at = now + settings.JWKS_CACHE_TTL_SECONDS
        return self._client.get_signing_key_from_jwt(token)


_jwks_cache = _JWKSCache()


def _decode_jwt_local(token: str) -> Dict[str, Any]:
    """Decode and verify Supabase JWT using cached JWKS (RS256/ES256) or HS256 secret."""
    header = jwt.get_unverified_header(token)
    alg = (header.get("alg") or "").upper()

    if alg.startswith("HS") and settings.SUPABASE_JWT_SECRET:
        return jwt.decode(
            token,
            settings.SUPABASE_JWT_SECRET,
            algorithms=[alg],
            options={"verify_aud": False},
        )

    signing_key = _jwks_cache.get_signing_key(token)
    return jwt.decode(
        token,
        signing_key.key,
        algorithms=["RS256", "ES256", "EdDSA"],
        options={"verify_aud": False},
    )


async def _verify_via_supabase_api(token: str) -> AuthenticatedUser:
    client = get_http_client()
    response = await client.get(
        f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/user",
        headers={
            "apikey": settings.SUPABASE_SERVICE_ROLE_KEY,
            "Authorization": f"Bearer {token}",
        },
        timeout=10.0,
    )
    if response.status_code != 200:
        raise HTTPException(status_code=401, detail="Invalid or expired authentication token")

    user_data = response.json()
    user_id = user_data.get("id")
    if not user_id:
        raise HTTPException(status_code=401, detail="User ID not found in token")

    return AuthenticatedUser(
        id=user_id,
        email=user_data.get("email"),
        user_metadata=user_data.get("user_metadata", {}),
    )


async def get_current_user(authorization: Optional[str] = Header(None)) -> AuthenticatedUser:
    if not authorization:
        raise HTTPException(status_code=401, detail="Authorization header missing")

    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise HTTPException(
            status_code=401,
            detail="Invalid authorization header format. Expected 'Bearer <token>'",
        )

    token = parts[1]

    if not settings.SUPABASE_URL or not settings.SUPABASE_SERVICE_ROLE_KEY:
        raise HTTPException(status_code=500, detail="Supabase is not configured on the server")

    # Fast path: local JWT verification using cached JWKS or JWT secret
    try:
        payload = await asyncio.to_thread(_decode_jwt_local, token)
        user_id = payload.get("sub")
        if not user_id:
            raise HTTPException(status_code=401, detail="User ID not found in token")
        return AuthenticatedUser(
            id=user_id,
            email=payload.get("email"),
            user_metadata=payload.get("user_metadata") or {},
        )
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Authentication token expired")
    except jwt.InvalidTokenError as exc:
        logger.debug("Local JWT decode failed (%s); falling back to Supabase Auth API", exc)
    except HTTPException:
        raise
    except Exception as exc:
        logger.debug("JWKS verification error (%s); falling back to Supabase Auth API", exc)

    # Fallback: verify via Supabase Auth API using shared async httpx client
    try:
        return await _verify_via_supabase_api(token)
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("Auth verification failed: %s", exc)
        raise HTTPException(status_code=401, detail="Token verification failed")
