from datetime import datetime, timedelta, timezone

import jwt

from app.config import settings


def _now() -> datetime:
    return datetime.now(timezone.utc)


def create_access_token(user_id: str, token_version: int = 0, session_id: str | None = None) -> str:
    payload = {
        "sub": user_id,
        "type": "access",
        "tv": token_version,  # revocation epoch — see User.token_version (AL-59)
        "iat": _now(),
        "exp": _now() + timedelta(minutes=settings.access_token_minutes),
    }
    if session_id:
        payload["sid"] = session_id  # the sign-in this token belongs to (GRPH-P137)
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def create_refresh_token(user_id: str, token_version: int = 0, session_id: str | None = None) -> str:
    payload = {
        "sub": user_id,
        "type": "refresh",
        "tv": token_version,
        "iat": _now(),
    }
    if session_id:
        # Stable across refreshes: the CLI keeps presenting its ORIGINAL refresh token
        # (client.py never writes the rotated one back), so every refresh must name the
        # same session or the stored token would orphan its own sign-in.
        # No JWT `exp`: a 14-day clock from mint would 401 before `check_refresh` ran,
        # and a drain that uses its key every day would die on day 15 even though the
        # session idle window is counted from last activity (GRPH-P137 Sessions §4).
        payload["sid"] = session_id
    else:
        # Tokens minted before sessions still expire on the JWT clock alone.
        payload["exp"] = _now() + timedelta(days=settings.refresh_token_days)
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_token(token: str, expected_type: str | None = None) -> dict:
    """Raises jwt.PyJWTError on invalid/expired tokens."""
    payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    if expected_type and payload.get("type") != expected_type:
        raise jwt.InvalidTokenError("unexpected token type")
    return payload
