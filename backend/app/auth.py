"""Optional shared-password protection for the API and WebSocket.

Set the API_KEY environment variable to turn it on. Clients send the key as
``Authorization: Bearer <key>`` (or ``X-API-Key: <key>``); the WebSocket sends it
as its first message, ``{"type": "auth", "key": "<key>"}``. With API_KEY unset
(the default) everything stays open, exactly as before.
"""

import hmac
import logging
from typing import Optional

from fastapi import HTTPException, Request

from app.config import settings

logger = logging.getLogger(__name__)

# Close code used when a WebSocket fails authentication (4000-4999 are app-defined).
WS_UNAUTHORIZED = 4401


def auth_enabled() -> bool:
    return bool(settings.api_key)


def key_is_valid(candidate: Optional[str]) -> bool:
    """Constant-time comparison so response timing doesn't leak the key."""
    if not candidate:
        return False
    return hmac.compare_digest(candidate.encode(), settings.api_key.encode())


def _extract_key(request: Request) -> Optional[str]:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return request.headers.get("x-api-key")


async def require_api_key(request: Request) -> None:
    """FastAPI dependency: reject the request with 401 unless the key matches."""
    if not auth_enabled():
        return
    # Let CORS preflight requests through; browsers send them without credentials.
    if request.method == "OPTIONS":
        return
    if not key_is_valid(_extract_key(request)):
        raise HTTPException(
            status_code=401,
            detail="Invalid or missing API key",
            headers={"WWW-Authenticate": "Bearer"},
        )
