from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.api.auth import admin_guard


def client(token: str) -> TestClient:
    app = FastAPI()

    @app.get("/x", dependencies=[Depends(admin_guard(token))])
    def x():
        return {"ok": True}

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
