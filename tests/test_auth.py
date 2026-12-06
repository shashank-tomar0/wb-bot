import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api.auth import ADMIN_COOKIE, admin_guard


def client(token: str, **guard) -> TestClient:
    app = FastAPI()

    @app.get("/x", dependencies=[Depends(admin_guard(token, **guard))])
    def x():
        return {"ok": True}

    @app.post("/x", dependencies=[Depends(admin_guard(token, **guard))])
    def post_x():
        return {"posted": True}

    return TestClient(app)


def test_header_and_query_token_accepted():
    c = client("s3cret")
    assert c.get("/x", headers={"X-Admin-Token": "s3cret"}).status_code == 200
    assert c.get("/x?token=s3cret").status_code == 200


def test_wrong_or_missing_token_401_and_unconfigured_503():
    assert client("s3cret").get("/x").status_code == 401
    assert client("s3cret").get("/x?token=nope").status_code == 401
    assert client("").get("/x?token=").status_code == 503


def test_cookie_token_accepted():
    c = client("s3cret")
    c.cookies.set("wb_admin", "s3cret")
    assert c.get("/x").status_code == 200


def test_get_with_query_token_sets_the_cookie_and_redirects_to_the_url_without_it():
    c = client("s3cret")

    r = c.get("/x?page=2&token=s3cret&sort=new", follow_redirects=False)

    assert r.status_code == 303
    assert r.headers["location"] == "/x?page=2&sort=new"
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(f"{ADMIN_COOKIE}=s3cret;")
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Path=/" in cookie
    assert "secure" not in cookie.lower()
    assert "s3cret" not in r.text


def test_redirect_without_other_params_goes_to_the_bare_path():
    r = client("s3cret").get("/x?token=s3cret", follow_redirects=False)

    assert r.headers["location"] == "/x"


def test_browser_following_the_redirect_lands_on_the_page_with_the_cookie_alone():
    c = client("s3cret")

    r = c.get("/x?token=s3cret")

    assert r.status_code == 200
    assert str(r.url) == "http://testserver/x"
    assert c.get("/x").status_code == 200


def test_secure_cookie_flag_is_set_when_asked():
    r = client("s3cret", secure_cookie=True).get("/x?token=s3cret", follow_redirects=False)

    assert r.status_code == 303
    assert "Secure" in r.headers["set-cookie"]


@pytest.mark.parametrize("sent", [{"headers": {"X-Admin-Token": "s3cret"}}, {"params": {"token": "nope"}}])
def test_only_a_correct_query_token_redirects(sent):
    r = client("s3cret").get("/x", follow_redirects=False, **sent)

    assert r.status_code in (200, 401)
    assert "set-cookie" not in r.headers


def test_post_with_query_token_is_served_without_a_redirect():
    r = client("s3cret").post("/x?token=s3cret", follow_redirects=False)

    assert r.status_code == 200
    assert r.json() == {"posted": True}
