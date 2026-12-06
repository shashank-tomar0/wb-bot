import hmac

from fastapi import HTTPException, Request

ADMIN_COOKIE = "wb_admin"


def admin_guard(admin_token: str):
    """FastAPI dependency: header `X-Admin-Token`, the `wb_admin` cookie, or `?token=`.

    `?token=` only bootstraps a browser session: it reaches access logs, so pages set the HttpOnly cookie and
    never put the token in links or form actions. 503 when no token is configured.
    """

    def require_admin(request: Request) -> None:
        if not admin_token:
            raise HTTPException(status_code=503, detail="admin token is not configured")
        sent = (
            request.headers.get("x-admin-token")
            or request.cookies.get(ADMIN_COOKIE)
            or request.query_params.get("token")
            or ""
        )
        if not hmac.compare_digest(sent.encode(), admin_token.encode()):
            raise HTTPException(status_code=401, detail="invalid admin token")

    return require_admin


def remember_admin(response, token: str) -> None:
    """Turn a one-time `?token=` into the HttpOnly session cookie the admin pages use afterwards."""
    response.set_cookie(ADMIN_COOKIE, token, httponly=True, samesite="strict", path="/")
