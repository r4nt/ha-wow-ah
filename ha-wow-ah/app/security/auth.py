"""Authentication guards and header validators for Ingress UI (:8109) and Agent API (:8180)."""

from __future__ import annotations

import re
from urllib.parse import urlparse

from fastapi import HTTPException, Request, status
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.responses import JSONResponse, Response

from app.config import Settings
from app.security.vault import AgentTokenManager

HA_INGRESS_PROXY_IP = "172.30.32.2"
_SAFE_INGRESS_PATH_RE = re.compile(r"^/[A-Za-z0-9/_\-]+$")


def extract_bearer_token(authorization_header: str | None) -> str | None:
    if not authorization_header:
        return None
    parts = authorization_header.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip() or None


def sanitize_ingress_base_path(raw: str | None) -> str:
    if not raw:
        return ""
    cleaned = raw.strip().rstrip("/")
    if not cleaned or "//" in cleaned or ".." in cleaned:
        return ""
    if not _SAFE_INGRESS_PATH_RE.match(cleaned):
        return ""
    return cleaned


class AgentBearerAuthMiddleware(BaseHTTPMiddleware):
    """Protects the entire :8180 Agent ASGI app (REST + MCP), allowing only /health unauthed."""

    def __init__(self, app, token_manager: AgentTokenManager) -> None:  # type: ignore[no-untyped-def]
        super().__init__(app)
        self._token_manager = token_manager

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.url.path == "/health":
            return await call_next(request)
        token = extract_bearer_token(request.headers.get("Authorization"))
        if not token or not self._token_manager.verify(token):
            return JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "Valid Bearer AGENT_TOKEN required"},
            )
        return await call_next(request)


def ensure_ingress_origin(request: Request, settings: Settings) -> None:
    if settings.dev_mode:
        return
    client_host = request.client.host if request.client else ""
    if client_host != HA_INGRESS_PROXY_IP:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin UI is accessible only via Home Assistant Ingress",
        )


def _normalize_hostport(raw: str, *, default_port: int | None = None) -> str | None:
    text = raw.strip().lower()
    if not text:
        return None
    parsed = urlparse(f"http://{text}")
    if not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    if port is None or port == default_port:
        return host
    return f"{host}:{port}"


def _origin_scheme_hostport(origin: str) -> tuple[str, str] | None:
    parsed = urlparse(origin.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    default_port = 443 if parsed.scheme == "https" else 80
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    hp = host if (port is None or port == default_port) else f"{host}:{port}"
    return parsed.scheme, hp


def ensure_same_origin_post(request: Request) -> None:
    fetch_site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
    if fetch_site:
        if fetch_site != "same-origin":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cross-origin POST requests are forbidden",
            )
        return

    origin = (request.headers.get("Origin") or "").strip()
    if origin:
        if origin.lower() == "null":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Opaque Origin POST requests are forbidden",
            )
        parsed_origin = _origin_scheme_hostport(origin)
        if parsed_origin is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Origin mismatch on POST request",
            )
        origin_scheme, origin_hp = parsed_origin
        default_port = 443 if origin_scheme == "https" else 80
        allowed_hosts: set[str] = set()
        for hdr in (request.headers.get("Host"), request.headers.get("X-Forwarded-Host")):
            if hdr:
                first = hdr.split(",", 1)[0].strip()
                norm = _normalize_hostport(first, default_port=default_port)
                if norm:
                    allowed_hosts.add(norm)
        if origin_hp not in allowed_hosts:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Origin mismatch on POST request",
            )
        return

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Missing Origin or Sec-Fetch-Site header on POST request",
    )
