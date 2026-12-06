from datetime import date
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.onboarding import onboarding_router
from app.domain import BusinessRules, Invoice, InvoiceStatus
from tests.fakes import FakeStore

BIZ = "biz_test"
FIXTURE = Path(__file__).parent / "fixtures" / "invoices.csv"
HEADER = "invoice_id,customer_name,customer_phone,amount_due,due_date,credit_term_days\n"

VALID_RULES = {
    "owner_phone": "+919999900000",
    "auto_confirm_exact_match": "on",
    "escalation_thresholds_days": "15, 30, 45",
    "match_confidence_threshold": "0.8",
    "ambiguity_margin": "0.15",
    "approval_timeout_minutes": "90",
}


@pytest.fixture
def store():
    return FakeStore()


@pytest.fixture
def client(store):
    app = FastAPI()
    app.include_router(onboarding_router(store, business_id=BIZ))
    return TestClient(app)


def upload(client, content: str | bytes, name: str = "invoices.csv"):
    data = content.encode() if isinstance(content, str) else content
    return client.post("/onboarding/invoices", files={"file": (name, data, "text/csv")})


# --- GET /onboarding -------------------------------------------------------------------------------------------------


def test_form_has_every_rule_field_and_invoice_upload(client):
    r = client.get("/onboarding")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    for field in [
        'name="owner_phone"',
        'name="auto_confirm_exact_match"',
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
        auto_confirm_exact_match=True,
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
    assert "checked" in form


def test_unchecked_auto_confirm_saves_false(client, store):
    data = {k: v for k, v in VALID_RULES.items() if k != "auto_confirm_exact_match"}
    assert client.post("/onboarding/rules", data=data).status_code == 200
    assert store.get_rules(BIZ).auto_confirm_exact_match is False


def test_owner_phone_spaces_are_normalised(client, store):
    client.post("/onboarding/rules", data={**VALID_RULES, "owner_phone": " +91 99999-00000 "})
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
