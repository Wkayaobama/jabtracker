"""API authentication.

Every request is denied unless it presents the operator's API token, with a
short explicit allowlist of public paths. Enforcement lives in ASGI middleware
rather than per-route dependencies so that a route added later is protected
by default: forgetting to opt in cannot open a hole.

The token is a single shared secret (``API_TOKEN``) because the app has one
operator and no user accounts. It is only accepted in the ``Authorization``
header — never a cookie or query string — so browsers attach no ambient
credential and cross-site request forgery does not apply.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from typing import Callable

from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import MIN_API_TOKEN_LENGTH

# Paths reachable without a token. Keep this list short: the liveness probe
# (which exposes no data) and the API reference.
PUBLIC_PATHS = frozenset(
    {
        "/api/health",
        "/api/docs",
        "/api/docs/oauth2-redirect",
        "/api/redoc",
        "/api/openapi.json",
    }
)

NOT_CONFIGURED_DETAIL = (
    "API_TOKEN is not configured (or is shorter than "
    f"{MIN_API_TOKEN_LENGTH} characters), so the API is refusing all requests. "
    'Generate one with `python -c "import secrets; '
    'print(secrets.token_urlsafe(32))"`, set API_TOKEN in .env and restart '
    "the backend."
)


def token_is_usable(token: str | None) -> bool:
    return bool(token) and len(token.strip()) >= MIN_API_TOKEN_LENGTH


def tokens_match(provided: bytes, expected: bytes) -> bool:
    """Constant-time comparison. Hashing first hides the token length too."""
    return hmac.compare_digest(
        hashlib.sha256(provided).digest(), hashlib.sha256(expected).digest()
    )


def _bearer_token(scope: Scope) -> bytes | None:
    for name, value in scope.get("headers") or []:
        if name == b"authorization":
            scheme, _, credential = value.partition(b" ")
            if scheme.lower() == b"bearer" and credential.strip():
                return credential.strip()
            return None
    return None


class ApiTokenMiddleware:
    """Deny-by-default bearer-token check for every non-public path."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        get_token: Callable[[], str],
        public_paths: frozenset[str] = PUBLIC_PATHS,
    ) -> None:
        self.app = app
        self._get_token = get_token
        self._public_paths = public_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return

        if scope["type"] != "http":
            # No WebSocket endpoints exist; refuse rather than pass through.
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return

        if scope["path"] in self._public_paths:
            await self.app(scope, receive, send)
            return

        expected = (self._get_token() or "").strip()
        if not token_is_usable(expected):
            await _reject(send, 503, NOT_CONFIGURED_DETAIL, code="auth_not_configured")
            return

        provided = _bearer_token(scope)
        if provided is None or not tokens_match(provided, expected.encode("utf-8")):
            await _reject(
                send,
                401,
                "Missing or invalid API token.",
                code="unauthorized",
                extra_headers=[(b"www-authenticate", b'Bearer realm="jabtracker"')],
            )
            return

        await self.app(scope, receive, send)


async def _reject(
    send: Send,
    status: int,
    detail: str,
    *,
    code: str,
    extra_headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    body = json.dumps({"detail": detail, "code": code}).encode("utf-8")
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cache-control", b"no-store"),
    ]
    headers.extend(extra_headers or [])
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})
