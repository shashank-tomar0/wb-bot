import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.auth import ADMIN_COOKIE
from app.config import Settings
from app.domain import BusinessRules
from app.main import Deps, create_app
from app.store import SqliteStore
from tests.fakes import FakeMessenger


def test_production_app_with_empty_keys_starts_and_reports_unconfigured(tmp_path):
    settings = Settings(_env_file=None, database_path=str(tmp_path / "wb.sqlite3"))

    with TestClient(create_app(settings)) as client:
        response = client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"ok": True, "sie": False, "twilio": False, "whatsapp_mode": "twilio"}


def test_healthz_reports_configured_services(tmp_path):
    settings = Settings(
        _env_file=None,
        database_path=str(tmp_path / "wb.sqlite3"),
        sie_api_key="sk",
        twilio_account_sid="AC1",
        twilio_auth_token="tok",
    )

    with TestClient(create_app(settings)) as client:
        assert client.get("/healthz").json() == {"ok": True, "sie": True, "twilio": True, "whatsapp_mode": "twilio"}


def test_module_level_app_imports_with_empty_keys(tmp_path):
    env = {"PATH": "", "DATABASE_PATH": str(tmp_path / "wb.sqlite3"), "SIE_API_KEY": "", "TWILIO_AUTH_TOKEN": ""}

    result = subprocess.run(
        [sys.executable, "-c", "import app.main; print(type(app.main.app).__name__)"],
        capture_output=True,
        text=True,
        env=env,
        cwd=Path(__file__).parents[1],
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "FastAPI"


def test_startup_seeds_owner_rules_once_and_keeps_existing_rules():
    store = SqliteStore(":memory:")
    settings = Settings(_env_file=None, business_id="biz_9", owner_phone="whatsapp:+919800000000")

    with TestClient(create_app(settings, deps=Deps(store=store, messenger=FakeMessenger()))):
        pass
    assert store.get_rules("biz_9") == BusinessRules(business_id="biz_9", owner_phone="+919800000000")

    store.save_rules(BusinessRules(business_id="biz_9", owner_phone="+919811111111", approval_timeout_minutes=5))
    with TestClient(create_app(settings, deps=Deps(store=store, messenger=FakeMessenger()))):
        pass
    assert store.get_rules("biz_9").owner_phone == "+919811111111"
    assert store.get_rules("biz_9").approval_timeout_minutes == 5


def test_startup_seeds_a_normalised_owner_phone():
    store = SqliteStore(":memory:")
    settings = Settings(_env_file=None, business_id="biz_9", owner_phone="+91 98000-00000")

    with TestClient(create_app(settings, deps=Deps(store=store, messenger=FakeMessenger()))):
        pass

    assert store.get_rules("biz_9").owner_phone == "+919800000000"


def test_invalid_owner_phone_fails_at_startup_naming_the_setting():
    settings = Settings(_env_file=None, owner_phone="garbage")

    with pytest.raises(ValueError, match="OWNER_PHONE"):
        create_app(settings, deps=Deps(store=SqliteStore(":memory:"), messenger=FakeMessenger()))


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_api_docs_are_off_by_default(path):
    app = create_app(Settings(_env_file=None), deps=Deps(store=SqliteStore(":memory:"), messenger=FakeMessenger()))

    assert TestClient(app).get(path).status_code == 404


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_api_docs_can_be_turned_on(path):
    app = create_app(
        Settings(_env_file=None), deps=Deps(store=SqliteStore(":memory:"), messenger=FakeMessenger()), docs=True
    )

    assert TestClient(app).get(path).status_code == 200


def test_logs_page_opened_with_query_token_sets_the_admin_cookie_for_later_requests():
    settings = Settings(_env_file=None, admin_token="s3cret")
    client = TestClient(create_app(settings, deps=Deps(store=SqliteStore(":memory:"), messenger=FakeMessenger())))

    bootstrap = client.get("/logs", params={"token": "s3cret"}, follow_redirects=False)

    assert bootstrap.status_code == 303
    assert bootstrap.headers["location"] == "/logs"
    cookie = bootstrap.headers["set-cookie"]
    assert cookie.startswith(f"{ADMIN_COOKIE}=s3cret;")
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Path=/" in cookie
    assert "secure" not in cookie.lower()
    page = client.get("/logs")
    assert page.status_code == 200
    assert "s3cret" not in page.text
    assert client.get("/logs.json").status_code == 200
    assert client.get("/onboarding").status_code == 200


@pytest.mark.parametrize("path", ["/logs", "/logs.json", "/approvals", "/onboarding"])
def test_admin_cookie_is_secure_when_the_public_url_is_https(path):
    settings = Settings(_env_file=None, admin_token="s3cret", public_base_url="https://bot.example.com")
    client = TestClient(create_app(settings, deps=Deps(store=SqliteStore(":memory:"), messenger=FakeMessenger())))

    bootstrap = client.get(path, params={"token": "s3cret"}, follow_redirects=False)

    assert bootstrap.status_code == 303
    assert "Secure" in bootstrap.headers["set-cookie"]


def test_logs_page_with_header_token_sets_no_cookie():
    settings = Settings(_env_file=None, admin_token="s3cret")
    client = TestClient(create_app(settings, deps=Deps(store=SqliteStore(":memory:"), messenger=FakeMessenger())))

    page = client.get("/logs", headers={"X-Admin-Token": "s3cret"})

    assert page.status_code == 200
    assert "set-cookie" not in page.headers


# --- Twilio trial mode wiring (WB-39) --------------------------------------------------------------------------------


def test_trial_mode_wires_the_outbox_and_answers_a_customer_in_twiml():
    from twilio.request_validator import RequestValidator

    from app.domain import ExtractedPayment, Invoice
    from tests.fakes import FakeExtractor, FakeMatcher, FakeStore, FakeTranscriber

    store = FakeStore()
    store.upsert_invoices(
        "biz_9",
        [
            Invoice(
                invoice_id="INV-1",
                customer_name="R",
                customer_phone="+919811111111",
                amount_due=500,
                due_date="2026-11-20",
                credit_term_days=30,
            )
        ],
    )
    settings = Settings(
        _env_file=None,
        business_id="biz_9",
        owner_phone="+919800000000",
        whatsapp_mode="twilio_trial",
        twilio_auth_token="tok",
        public_base_url="https://bot.example.com",
    )
    deps = Deps(
        store=store,  # no messenger: production wiring must pick OutboxMessenger, not Twilio REST
        extractor=FakeExtractor(ExtractedPayment(amount=500, invoice_ref="INV-1")),
        transcriber=FakeTranscriber(""),
        matcher=FakeMatcher({"INV-1": 1.0}, True),
    )
    form = {"MessageSid": "SM1", "NumMedia": "0", "From": "whatsapp:+919811111111", "Body": "paid 500 INV-1"}
    signature = RequestValidator("tok").compute_signature("https://bot.example.com/twilio/whatsapp", form)

    with TestClient(create_app(settings, deps=deps)) as client:
        assert client.get("/healthz").json()["whatsapp_mode"] == "twilio_trial"
        response = client.post("/twilio/whatsapp", data=form, headers={"X-Twilio-Signature": signature})

    assert response.status_code == 200
    assert response.text.count("<Message>") == 1
    [prompt] = store.outbound("biz_9", "+919800000000")
    assert prompt["kind"] == "approval"
    assert prompt["body"].endswith("Approve on the dashboard: https://bot.example.com/approvals")


def test_unknown_whatsapp_mode_fails_at_startup_naming_the_setting():
    settings = Settings(_env_file=None, whatsapp_mode="twilio-trial")

    with pytest.raises(ValueError, match="WHATSAPP_MODE"):
        create_app(settings, deps=Deps(store=SqliteStore(":memory:"), messenger=FakeMessenger()))
