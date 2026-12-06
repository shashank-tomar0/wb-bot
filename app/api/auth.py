import hmac

from fastapi import HTTPException, Request, Response

ADMIN_COOKIE = "wb_admin"


def admin_guard(admin_token: str, *, secure_cookie: bool = False):
    """FastAPI dependency: header `X-Admin-Token`, the `wb_admin` cookie, or `?token=`.

    `?token=` only bootstraps a browser session: it reaches access logs and browser history, so a GET carrying the
    right token gets the HttpOnly cookie and a 303 to the same URL without `token`. Pages never put the token in links
    or form actions. `secure_cookie` marks the cookie Secure (the app sets it when PUBLIC_BASE_URL is https).
    503 when no token is configured.
    """

    def require_admin(request: Request) -> None:
        if not admin_token:
            raise HTTPException(status_code=503, detail="admin token is not configured")
        query_token = request.query_params.get("token")
        if request.method == "GET" and query_token is not None and _same(query_token, admin_token):
            raise _session_redirect(request, admin_token, secure_cookie)
        sent = request.headers.get("x-admin-token") or request.cookies.get(ADMIN_COOKIE) or query_token or ""
        if not _same(sent, admin_token):
            raise HTTPException(status_code=401, detail="invalid admin token")

    return require_admin


def remember_admin(response: Response, token: str, secure: bool) -> None:
    """Turn a one-time `?token=` into the HttpOnly session cookie the admin pages use afterwards."""
    response.set_cookie(ADMIN_COOKIE, token, httponly=True, samesite="strict", path="/", secure=secure)


def _session_redirect(request: Request, token: str, secure: bool) -> HTTPException:
    cookie = Response()
    remember_admin(cookie, token, secure)
    url = request.url.remove_query_params("token")
    location = f"{url.path}?{url.query}" if url.query else url.path
    headers = {"Location": location, "Set-Cookie": cookie.headers["set-cookie"]}
    return HTTPException(status_code=303, detail="admin session started", headers=headers)


def _same(sent: str, expected: str) -> bool:
    return hmac.compare_digest(sent.encode(), expected.encode())
