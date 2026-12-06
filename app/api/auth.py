import hmac

from fastapi import HTTPException, Request


def admin_guard(admin_token: str):
    """FastAPI dependency: header `X-Admin-Token` (preferred) or `?token=`. 503 when no token is configured."""

    def require_admin(request: Request) -> None:
        if not admin_token:
            raise HTTPException(status_code=503, detail="admin token is not configured")
        sent = request.headers.get("x-admin-token") or request.query_params.get("token") or ""
        if not hmac.compare_digest(sent.encode(), admin_token.encode()):
            raise HTTPException(status_code=401, detail="invalid admin token")

    return require_admin
