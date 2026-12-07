import html
import re
from datetime import date
from pathlib import Path
from urllib.parse import quote_plus

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.auth import ADMIN_COOKIE
from app.api.onboarding import onboarding_router
from app.domain import BusinessRules, Invoice, InvoiceStatus
from tests.fakes import FakeStore

BIZ = "biz_test"
TOKEN = "s3cret-admin"
AUTH = {"X-Admin-Token": TOKEN}
FIXTURE = Path(__file__).parent / "fixtures" / "invoices.csv"
HEADER = "invoice_id,customer_name,customer_phone,amount_due,due_date,credit_term_days\n"

VALID_RULES = {
    "owner_phone": "+919999900000",
    "escalation_thresholds_days": "15, 30, 45",
    "match_confidence_threshold": "0.8",
    "ambiguity_margin": "0.15",
    "approval_timeout_minutes": "90",
}


@pytest.fixture
def store():
    return FakeStore()


def make_client(store, admin_token: str = TOKEN, headers: dict | None = None) -> TestClient:
    app = FastAPI()
    app.include_router(onboarding_router(store, admin_token=admin_token, business_id=BIZ))
    return TestClient(app, headers=headers)


@pytest.fixture
def client(store):
    return make_client(store, headers=AUTH)


@pytest.fixture
def anon(store):
    return make_client(store)


def upload(client, content: str | bytes, name: str = "invoices.csv"):
    data = content.encode() if isinstance(content, str) else content
    return client.post("/onboarding/invoices", files={"file": (name, data, "text/csv")})


# --- admin token -----------------------------------------------------------------------------------------------------

ROUTES = [
    ("get", "/onboarding", {}),
    ("post", "/onboarding/rules", {"data": VALID_RULES}),
    ("post", "/onboarding/invoices", {"files": {"file": ("i.csv", b"x", "text/csv")}}),
]


@pytest.mark.parametrize("method,path,kwargs", ROUTES)
def test_missing_token_is_401(anon, method, path, kwargs):
    assert getattr(anon, method)(path, **kwargs).status_code == 401


@pytest.mark.parametrize("method,path,kwargs", ROUTES)
@pytest.mark.parametrize("how", ["header", "query", "cookie"])
def test_wrong_token_is_401(anon, method, path, kwargs, how):
    if how == "header":
        r = getattr(anon, method)(path, headers={"X-Admin-Token": "wrong"}, **kwargs)
    elif how == "query":
        r = getattr(anon, method)(path, params={"token": "wrong"}, **kwargs)
    else:
        anon.cookies.set(ADMIN_COOKIE, "wrong")
        r = getattr(anon, method)(path, **kwargs)
    assert r.status_code == 401


@pytest.mark.parametrize("method,path,kwargs", ROUTES)
@pytest.mark.parametrize("sent", [{}, {"X-Admin-Token": ""}])
def test_empty_configured_token_is_503(store, method, path, kwargs, sent):
    c = make_client(store, admin_token="")
    assert getattr(c, method)(path, headers=sent, **kwargs).status_code == 503


def test_correct_token_in_header_or_query_is_200(anon):
    assert anon.get("/onboarding", headers=AUTH).status_code == 200
    assert anon.get("/onboarding", params={"token": TOKEN}).status_code == 200


def test_rejected_rules_post_does_not_change_owner_phone(anon, store):
    store.save_rules(BusinessRules(business_id=BIZ, owner_phone="+911111111111"))
    r = anon.post("/onboarding/rules", data={**VALID_RULES, "owner_phone": "+912222222222"})
    assert r.status_code == 401
    r = anon.post("/onboarding/rules", params={"token": "wrong"}, data={**VALID_RULES, "owner_phone": "+912222222222"})
    assert r.status_code == 401
    assert store.get_rules(BIZ).owner_phone == "+911111111111"


def test_rejected_invoice_upload_saves_nothing(anon, store):
    r = anon.post("/onboarding/invoices", files={"file": ("i.csv", FIXTURE.read_bytes(), "text/csv")})
    assert r.status_code == 401
    assert store.invoices == {}


def test_query_token_sets_strict_http_only_admin_cookie_and_redirects_to_the_bare_form(anon):
    r = anon.get("/onboarding", params={"token": TOKEN}, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == "/onboarding"
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(f"{ADMIN_COOKIE}={TOKEN};")
    assert "HttpOnly" in cookie
    assert "SameSite=strict" in cookie
    assert "Path=/" in cookie


@pytest.mark.parametrize("sent", [{"headers": AUTH}, {"params": {"token": "wrong"}}])
def test_only_a_correct_query_token_sets_the_cookie(anon, sent):
    assert "set-cookie" not in anon.get("/onboarding", **sent).headers


def test_browser_flow_posts_with_the_cookie_alone(anon, store):
    """A browser opens /onboarding?token=... once, then submits the forms without a header or query token."""
    page = anon.get("/onboarding", params={"token": TOKEN}).text
    actions = re.findall(r'action="([^"]+)"', page)
    assert actions == ["/onboarding/rules", "/onboarding/invoices"]
    assert anon.post("/onboarding/rules", data=VALID_RULES).status_code == 200
    assert store.get_rules(BIZ).owner_phone == "+919999900000"
    r = anon.post("/onboarding/invoices", files={"file": ("i.csv", FIXTURE.read_bytes(), "text/csv")})
    assert r.status_code == 200
    assert re.findall(r'action="([^"]+)"', r.text) == actions


def test_pages_never_contain_the_token(store):
    secret = "a&b c/<x>"
    c = make_client(store, admin_token=secret)
    pages = [
        c.get("/onboarding", params={"token": secret}),
        c.post("/onboarding/rules", data=VALID_RULES),
        c.post("/onboarding/rules", data={**VALID_RULES, "owner_phone": ""}),
        c.post("/onboarding/invoices", files={"file": ("i.csv", FIXTURE.read_bytes(), "text/csv")}),
        c.post("/onboarding/invoices", files={"file": ("i.csv", b"x", "text/csv")}),
    ]
    assert [p.status_code for p in pages] == [200, 200, 400, 200, 400]
    for p in pages:
        assert "token=" not in p.text
        for form in (secret, html.escape(secret), quote_plus(secret)):
            assert form not in p.text


# --- GET /onboarding -------------------------------------------------------------------------------------------------


def test_form_has_every_rule_field_and_invoice_upload(client):
    r = client.get("/onboarding")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    for field in [
        'name="owner_phone"',
        'name="escalation_thresholds_days"',
        'name="match_confidence_threshold"',
        'name="ambiguity_margin"',
        'name="approval_timeout_minutes"',
        'name="file"',
    ]:
        assert field in r.text


def test_form_states_close_and_write_off_always_need_approval_without_inputs_for_them(client):
    text = client.get("/onboarding").text
    assert "Invoice close always requires owner approval" in text
    assert "Write-off always requires owner approval" in text
    assert "requires_approval" not in text  # no form field can toggle them


def test_form_has_no_auto_confirm_option_and_says_the_owner_approves_every_money_close(client):
    text = client.get("/onboarding").text
    assert "auto_confirm" not in text
    assert "Auto-confirm" not in text
    assert "Every action that closes money needs the owner's Approve" in text


def test_form_prefills_saved_rules_and_escapes_them(client, store):
    store.save_rules(
        BusinessRules(business_id=BIZ, owner_phone='+91"><script>x</script>', escalation_thresholds_days=[7, 21])
    )
    text = client.get("/onboarding").text
    assert "<script>x</script>" not in text
    assert "&lt;script&gt;" in text
    assert 'value="7, 21"' in text


# --- POST /onboarding/rules ------------------------------------------------------------------------------------------


def test_rules_round_trip(client, store):
    r = client.post("/onboarding/rules", data=VALID_RULES)
    assert r.status_code == 200
    assert store.get_rules(BIZ) == BusinessRules(
        business_id=BIZ,
        owner_phone="+919999900000",
        escalation_thresholds_days=[15, 30, 45],
        match_confidence_threshold=0.8,
        ambiguity_margin=0.15,
        approval_timeout_minutes=90,
    )
    form = client.get("/onboarding").text
    assert 'value="+919999900000"' in form
    assert 'value="15, 30, 45"' in form
    assert 'value="0.8"' in form
    assert 'value="0.15"' in form
    assert 'value="90"' in form


@pytest.mark.parametrize("stored", [True, False])
def test_saving_rules_keeps_the_stored_auto_confirm_value_and_ignores_a_submitted_one(client, store, stored):
    store.save_rules(BusinessRules(business_id=BIZ, owner_phone="+911111111111", auto_confirm_exact_match=stored))
    data = {**VALID_RULES, "auto_confirm_exact_match": "" if stored else "on"}
    assert client.post("/onboarding/rules", data=data).status_code == 200
    assert store.get_rules(BIZ).auto_confirm_exact_match is stored


def test_owner_phone_spaces_are_normalised(client, store):
    client.post("/onboarding/rules", data={**VALID_RULES, "owner_phone": " +91 99999-00000 "})
    assert store.get_rules(BIZ).owner_phone == "+919999900000"


def test_owner_phone_pasted_from_whatsapp_is_normalised(client, store):
    client.post("/onboarding/rules", data={**VALID_RULES, "owner_phone": "whatsapp:+919999900000"})
    assert store.get_rules(BIZ).owner_phone == "+919999900000"


@pytest.mark.parametrize(
    "field,value",
    [
        ("owner_phone", ""),
        ("owner_phone", "9999900000"),
        ("owner_phone", "+91abc"),
        ("escalation_thresholds_days", "30, 15, 45"),
        ("escalation_thresholds_days", "15, 15, 30"),
        ("escalation_thresholds_days", "0, 15"),
        ("escalation_thresholds_days", "-5, 15"),
        ("escalation_thresholds_days", "15, x"),
        ("escalation_thresholds_days", "15.5, 30"),
        ("escalation_thresholds_days", ""),
        ("match_confidence_threshold", "1.2"),
        ("match_confidence_threshold", "-0.1"),
        ("match_confidence_threshold", "high"),
        ("match_confidence_threshold", "nan"),
        ("ambiguity_margin", "0.6"),
        ("ambiguity_margin", "-0.01"),
        ("approval_timeout_minutes", "0"),
        ("approval_timeout_minutes", "-10"),
        ("approval_timeout_minutes", "1.5"),
        ("approval_timeout_minutes", "\u00b2"),
    ],
)
def test_invalid_rule_is_rejected_and_nothing_saved(client, store, field, value):
    r = client.post("/onboarding/rules", data={**VALID_RULES, field: value})
    assert r.status_code == 400
    assert f"{field}:" in r.text
    assert store.get_rules(BIZ) is None


def test_missing_rule_field_is_rejected(client, store):
    data = {k: v for k, v in VALID_RULES.items() if k != "approval_timeout_minutes"}
    r = client.post("/onboarding/rules", data=data)
    assert r.status_code == 400
    assert store.get_rules(BIZ) is None


def test_boundary_rule_values_are_accepted(client, store):
    data = {
        **VALID_RULES,
        "match_confidence_threshold": "1",
        "ambiguity_margin": "0.5",
        "approval_timeout_minutes": "1",
    }
    assert client.post("/onboarding/rules", data=data).status_code == 200
    saved = store.get_rules(BIZ)
    assert (saved.match_confidence_threshold, saved.ambiguity_margin, saved.approval_timeout_minutes) == (1.0, 0.5, 1)


def test_rule_error_page_escapes_submitted_values(client):
    r = client.post("/onboarding/rules", data={**VALID_RULES, "escalation_thresholds_days": "<b>bad</b>"})
    assert r.status_code == 400
    assert "<b>bad</b>" not in r.text
    assert "&lt;b&gt;bad&lt;/b&gt;" in r.text


def test_approval_flags_cannot_be_turned_off_via_form(client, store):
    data = {**VALID_RULES, "invoice_close_requires_approval": "false", "write_off_requires_approval": "false"}
    assert client.post("/onboarding/rules", data=data).status_code == 200
    saved = store.get_rules(BIZ)
    assert saved.invoice_close_requires_approval is True
    assert saved.write_off_requires_approval is True


# --- POST /onboarding/invoices ---------------------------------------------------------------------------------------


def test_valid_upload_upserts_every_invoice(client, store):
    r = upload(client, FIXTURE.read_bytes())
    assert r.status_code == 200
    assert "3 invoices" in r.text
    assert store.get_invoice(BIZ, "INV-2234") == Invoice(
        invoice_id="INV-2234",
        customer_name="Rajesh Traders",
        customer_phone="+919876543210",
        amount_due=15000,
        due_date=date(2026, 11, 20),
        credit_term_days=30,
    )
    sharma = store.get_invoice(BIZ, "INV-2235")
    assert sharma.customer_name == "Sharma & Sons"
    assert sharma.customer_phone is None
    assert sharma.amount_due == 150000
    assert sharma.due_date == date(2026, 12, 5)
    assert store.get_invoice(BIZ, "INV-2236").amount_due == 2499.50


def test_customer_phone_is_stored_in_the_same_form_as_inbound_senders(client, store):
    csv = HEADER + "INV-1,A,whatsapp:+91 98765-43210,100,2026-01-01,30\n"
    assert upload(client, csv).status_code == 200
    assert store.get_invoice(BIZ, "INV-1").customer_phone == "+919876543210"


def test_upload_without_phone_column_is_accepted(client, store):
    csv = "invoice_id,customer_name,amount_due,due_date,credit_term_days\nINV-1,A,100,2026-01-01,30\n"
    assert upload(client, csv).status_code == 200
    assert store.get_invoice(BIZ, "INV-1").customer_phone is None


def test_upload_tolerates_bom_whitespace_and_header_case(client, store):
    csv = (
        "\ufeff Invoice_ID , Customer_Name ,Amount_Due,Due_Date,Credit_Term_Days\r\n"
        ' INV-1 , A ,"12,34,567.5", 31/01/2026 , 0\r\n'
    )
    assert upload(client, csv.encode("utf-8")).status_code == 200
    inv = store.get_invoice(BIZ, "INV-1")
    assert (inv.customer_name, inv.amount_due, inv.due_date, inv.credit_term_days) == (
        "A",
        1234567.5,
        date(2026, 1, 31),
        0,
    )


@pytest.mark.parametrize(
    "row,field",
    [
        ("INV-9,Bad Co,,abc,2026-01-01,30", "amount_due"),
        ("INV-9,Bad Co,,0,2026-01-01,30", "amount_due"),
        ("INV-9,Bad Co,,-5,2026-01-01,30", "amount_due"),
        ('INV-9,Bad Co,,"1,5,0",2026-01-01,30', "amount_due"),
        ("INV-9,Bad Co,,100,2026-02-30,30", "due_date"),
        ("INV-9,Bad Co,,100,01-02-2026,30", "due_date"),
        ("INV-9,Bad Co,,100,13/13/2026,30", "due_date"),
        ("INV-9,Bad Co,,100,2026-01-01,thirty", "credit_term_days"),
        ("INV-9,Bad Co,,100,2026-01-01,-1", "credit_term_days"),
        ("INV-9,Bad Co,,\u0661\u0660\u0660,2026-01-01,30", "amount_due"),
        (",Bad Co,,100,2026-01-01,30", "invoice_id"),
        ("INV-9,,,100,2026-01-01,30", "customer_name"),
        ("INV-9,Bad Co,notaphone,100,2026-01-01,30", "customer_phone"),
    ],
)
def test_bad_row_rejects_whole_upload_with_row_number(client, store, row, field):
    csv = HEADER + "INV-1,Good Co,,100,2026-01-01,30\n" + row + "\n"
    r = upload(client, csv)
    assert r.status_code == 400
    assert f"row 3: {field}" in r.text  # header is row 1
    assert store.get_invoice(BIZ, "INV-1") is None  # nothing from the file was saved


def test_every_bad_row_is_reported(client):
    csv = HEADER + "INV-1,A,,x,2026-01-01,30\nINV-2,B,,100,2026-01-01,30\nINV-3,C,,100,bad,30\n"
    r = upload(client, csv)
    assert r.status_code == 400
    assert "row 2" in r.text
    assert "row 4" in r.text
    assert "row 3" not in r.text


def test_duplicate_invoice_id_in_file_is_rejected(client, store):
    csv = HEADER + "INV-1,A,,100,2026-01-01,30\nINV-1,B,,200,2026-01-01,30\n"
    r = upload(client, csv)
    assert r.status_code == 400
    assert "row 3" in r.text
    assert store.invoices == {}


def test_missing_required_column_is_rejected(client, store):
    r = upload(client, "invoice_id,customer_name,amount_due,due_date\nINV-1,A,100,2026-01-01\n")
    assert r.status_code == 400
    assert "credit_term_days" in r.text
    assert store.invoices == {}


@pytest.mark.parametrize("content", [b"", HEADER.encode(), b"\xff\xfe\x00bad"])
def test_empty_or_unreadable_upload_is_rejected(client, store, content):
    assert upload(client, content).status_code == 400
    assert store.invoices == {}


def test_upload_error_page_escapes_values(client):
    csv = HEADER + "<script>alert(1)</script>,A,,100,2026-01-01,30\nINV-2,B,,<img src=x>,2026-01-01,30\n"
    r = upload(client, csv)
    assert r.status_code == 400
    assert "<img src=x>" not in r.text
    assert "&lt;img src=x&gt;" in r.text


def test_reupload_keeps_payments_already_recorded(client, store):
    upload(client, FIXTURE.read_bytes())
    store.apply_payment(BIZ, "INV-2234", 5000)
    assert upload(client, FIXTURE.read_bytes()).status_code == 200
    inv = store.get_invoice(BIZ, "INV-2234")
    assert inv.amount_paid == 5000
    assert inv.status == InvoiceStatus.PARTIAL


def test_reupload_with_amount_due_below_amount_paid_is_rejected(client, store):
    upload(client, FIXTURE.read_bytes())
    store.apply_payment(BIZ, "INV-2234", 12000)
    csv = HEADER + "INV-2236,Gupta Kirana,,3000,2026-12-31,15\nINV-2234,Rajesh Traders,,10000,2026-11-20,30\n"
    r = upload(client, csv)
    assert r.status_code == 400
    assert "row 3" in r.text
    assert "10000" in r.text and "12000" in r.text
    inv = store.get_invoice(BIZ, "INV-2234")
    assert (inv.amount_due, inv.amount_paid, inv.status) == (15000, 12000, InvoiceStatus.PARTIAL)
    assert store.get_invoice(BIZ, "INV-2236").amount_due == 2499.50  # whole upload rejected


def test_reupload_lowering_amount_due_to_amount_paid_does_not_close_invoice(client, store):
    upload(client, FIXTURE.read_bytes())
    store.apply_payment(BIZ, "INV-2234", 12000)
    r = upload(client, HEADER + "INV-2234,Rajesh Traders,,12000,2026-11-20,30\n")
    assert r.status_code == 400
    assert "row 2" in r.text
    assert store.get_invoice(BIZ, "INV-2234").status == InvoiceStatus.PARTIAL


def test_reupload_of_fully_paid_invoice_with_same_amount_stays_paid(client, store):
    upload(client, FIXTURE.read_bytes())
    store.apply_payment(BIZ, "INV-2234", 15000)
    assert upload(client, FIXTURE.read_bytes()).status_code == 200
    inv = store.get_invoice(BIZ, "INV-2234")
    assert (inv.amount_paid, inv.status) == (15000, InvoiceStatus.PAID)


def test_reupload_raising_amount_due_reopens_as_partial(client, store):
    upload(client, FIXTURE.read_bytes())
    store.apply_payment(BIZ, "INV-2234", 15000)
    assert upload(client, HEADER + "INV-2234,Rajesh Traders,,20000,2026-11-20,30\n").status_code == 200
    inv = store.get_invoice(BIZ, "INV-2234")
    assert (inv.amount_due, inv.amount_paid, inv.status) == (20000, 15000, InvoiceStatus.PARTIAL)


def test_overpayment_error_shows_exact_large_amounts(client, store):
    upload(client, HEADER + "INV-1,A,,1234567.50,2026-11-20,30\n")
    store.apply_payment(BIZ, "INV-1", 1200000.25)
    r = upload(client, HEADER + "INV-1,A,,1100000,2026-11-20,30\n")
    assert r.status_code == 400
    assert "1100000" in r.text and "1200000.25" in r.text


# --- page on the shell (WB-54) ---------------------------------------------------------------------------------------


def steps(text: str) -> dict[str, str]:
    """Stepper label -> data-state ("" for upcoming)."""
    ol = re.search(r'<ol class="dh-stepper"[^>]*>(.*?)</ol>', text, re.S)
    assert ol, "no stepper"
    found = re.findall(r'<li(?: data-state="(\w+)")?[^>]*>.*?<span>([^<]+?)\s*<small>', ol.group(1), re.S)
    return {label.strip(): state for state, label in found}


def test_setup_page_uses_the_shell_with_setup_active(client):
    text = client.get("/onboarding").text
    assert text.count("<html") == 1
    assert 'class="wb-app"' in text
    assert '<a href="/onboarding" aria-current="page">Setup</a>' in text
    assert "/static/app.css" in text


def test_stepper_before_anything_is_set_up(client):
    assert steps(client.get("/onboarding").text) == {"Rules": "active", "Invoices": "", "Bank statement": ""}


def test_stepper_after_rules_then_invoices(client, store):
    store.save_rules(BusinessRules(business_id=BIZ, owner_phone="+919999900000"))
    assert steps(client.get("/onboarding").text) == {"Rules": "done", "Invoices": "active", "Bank statement": ""}
    assert upload(client, FIXTURE.read_bytes()).status_code == 200
    assert steps(client.get("/onboarding").text) == {"Rules": "done", "Invoices": "done", "Bank statement": "active"}


def test_rules_and_invoices_are_two_cards_with_designs_here_fields(client):
    text = client.get("/onboarding").text
    assert re.search(r'<section class="wb-card"[^>]*aria-labelledby="rules-h"', text)
    assert re.search(r'<section class="wb-card"[^>]*aria-labelledby="invoices-h"', text)
    for name in ["owner_phone", "escalation_thresholds_days", "match_confidence_threshold", "ambiguity_margin",
                 "approval_timeout_minutes"]:  # fmt: skip
        field = re.search(
            rf'<div class="dh-affix">\s*<label for="{name}">[^<]+</label>\s*<div>.*?id="{name}"', text, re.S
        )
        assert field, name
        assert f'aria-describedby="{name}-help"' in text
        assert f'id="{name}-help"' in text


def test_invoice_card_shows_columns_as_key_chips_and_a_sample_row(client):
    text = client.get("/onboarding").text
    for column in ["invoice_id", "customer_name", "customer_phone", "amount_due", "due_date", "credit_term_days"]:
        assert f'<kbd class="dh-key">{column}</kbd>' in text
    assert "INV-2234,Rajesh Traders,+919876543210,15000,2026-11-20,30" in text


def test_rule_errors_are_a_bad_notice_listing_each_error(client):
    data = {**VALID_RULES, "owner_phone": "x", "approval_timeout_minutes": "0"}
    r = client.post("/onboarding/rules", data=data)
    assert r.status_code == 400
    box = re.search(r'<div class="dh-notice wb-notice" data-kind="bad" role="alert">(.*?)</div>', r.text, re.S)
    assert box
    assert box.group(1).count("<li>") == 2
    assert "owner_phone:" in box.group(1) and "approval_timeout_minutes:" in box.group(1)


def test_invoice_errors_are_a_bad_notice_listing_each_row(client):
    r = upload(client, HEADER + "INV-1,A,,abc,2026-11-20,30\nINV-2,B,,10,bad,30\n")
    assert r.status_code == 400
    box = re.search(r'<div class="dh-notice wb-notice" data-kind="bad" role="alert">(.*?)</div>', r.text, re.S)
    assert box
    assert "row 2: amount_due" in box.group(1) and "row 3: due_date" in box.group(1)


def test_success_is_a_good_notice(client):
    r = client.post("/onboarding/rules", data=VALID_RULES)
    assert '<p class="dh-notice wb-notice" data-kind="good" role="status"><span>Rules saved.</span></p>' in r.text
    r = upload(client, FIXTURE.read_bytes())
    assert 'data-kind="good"' in r.text and "Uploaded 3 invoices." in r.text
