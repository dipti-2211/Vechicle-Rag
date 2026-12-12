"""Verify authenticated Supabase access tokens against the configured project."""
import logging
from functools import lru_cache
from typing import NamedTuple, Optional

import jwt
from jwt import PyJWKClient
from fastapi import Depends, HTTPException, Request, status

from app.config import get_settings

logger = logging.getLogger(__name__)


class CurrentUser(NamedTuple):
    """
    Auth context extracted from a verified Supabase JWT.

    Attributes:
        user_id:      The user's UUID (auth.users.id / JWT 'sub' claim).
                      None when no valid JWT is present on the request.
        is_anonymous: True when the JWT's 'is_anonymous' claim is true
                      (Supabase sets this for anonymous sign-in sessions).
                      Always False when user_id is None.
    """
    user_id: Optional[str]
    is_anonymous: bool = False


@lru_cache(maxsize=1)
def _get_jwks_client(jwks_url: str) -> PyJWKClient:
    """
    Return a cached PyJWKClient for the given JWKS URL.

    The client is instantiated once per process (lru_cache with maxsize=1)
    and internally caches the fetched public keys, so network round-trips are
    minimised. The jwks_url is part of the cache key so that if settings
    change between restarts a fresh client is created.

    Args:
        jwks_url: Full URL to the JWKS endpoint, e.g.
                  "https://<project>.supabase.co/auth/v1/.well-known/jwks.json"

    Returns:
        A configured PyJWKClient instance.
    """
    logger.info("Initialising PyJWKClient for JWKS URL: %s", jwks_url)
    return PyJWKClient(jwks_url, timeout=5)


def get_current_user(request: Request) -> CurrentUser:
    """
    Extract and verify the Supabase JWT from the Authorization header.

    Asymmetric tokens use project JWKS. Legacy HS256 requires its configured signing secret.

    Returns a CurrentUser(user_id, is_anonymous) namedtuple.
    user_id is None (and is_anonymous is False) when:
      - No Authorization header is present.
      - The token is malformed, expired, or fails signature verification.
      - SUPABASE_URL is not configured (local dev without auth).

    Args:
        request: The incoming FastAPI request.

    Returns:
        CurrentUser namedtuple. user_id may be None for unauthenticated requests.
    """
    settings = get_settings()

    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return CurrentUser(user_id=None, is_anonymous=False)

    token = auth_header[7:]  # strip "Bearer "

    if not settings.supabase_url:
        logger.warning(
            "SUPABASE_URL is not set — JWT verification skipped. "
            "All requests will be treated as unauthenticated."
        )
        return CurrentUser(user_id=None, is_anonymous=False)

    jwks_url = f"{settings.supabase_url.rstrip('/')}/auth/v1/.well-known/jwks.json"

    try:
        alg = jwt.get_unverified_header(token).get('alg')
        if alg == 'HS256' and settings.supabase_jwt_secret:
            key = settings.supabase_jwt_secret
        elif alg in ('RS256', 'ES256'):
            key = _get_jwks_client(jwks_url).get_signing_key_from_jwt(token).key
        else:
            raise jwt.InvalidTokenError()
        payload = jwt.decode(token, key, algorithms=[alg], audience='authenticated',
                             issuer=settings.supabase_url.rstrip('/') + '/auth/v1',
                             options={'require': ['sub', 'exp', 'aud', 'iss']})
        user_id: Optional[str] = payload.get("sub")
        is_anonymous: bool = bool(payload.get("is_anonymous", False))

        if not user_id:
            logger.debug("JWT verified but 'sub' claim is missing")
            return CurrentUser(user_id=None, is_anonymous=False)

        logger.debug("jwt_verified")
        return CurrentUser(user_id=user_id, is_anonymous=is_anonymous)

    except jwt.ExpiredSignatureError:
        logger.debug("JWT token expired")
        return CurrentUser(user_id=None, is_anonymous=False)
    except jwt.InvalidTokenError as e:
        logger.info("jwt_rejected")
        return CurrentUser(user_id=None, is_anonymous=False)
    except Exception as e:
        logger.warning("JWT verification error: %s", type(e).__name__)
        return CurrentUser(user_id=None, is_anonymous=False)


def require_user(
    current_user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    """
    Dependency that REQUIRES a valid authenticated user.

    Raises HTTP 401 if no valid JWT was provided.

    Returns:
        CurrentUser namedtuple with a guaranteed non-None user_id.
    """
    if current_user.user_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required. Please log in.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return current_user

