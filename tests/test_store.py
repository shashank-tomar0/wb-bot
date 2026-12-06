from datetime import UTC, date, datetime

import pytest

from app.domain import (
    Action,
    ApprovalStatus,
    BusinessRules,
    Decision,
    InputType,
    Invoice,
    InvoiceStatus,
    Language,
    LogRecord,
)
from app.store import SqliteStore


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "wb.sqlite3")


def invoice(invoice_id: str, amount_due: float = 1000.0, **kw) -> Invoice:
    return Invoice(
        invoice_id=invoice_id,
        customer_name="Ramesh Traders",
        customer_phone="+919800000001",
        amount_due=amount_due,
        due_date=date(2024, 5, 1),
        credit_term_days=30,
        **kw,
    )


def decision(invoice_id: str = "INV-1") -> Decision:
    return Decision(
        action=Action.MARK_PAID,
        invoice_id=invoice_id,
        amount=1000.0,
        requires_approval=True,
        rule_applied="exact_match",
        reason="amount matches balance",
    )


def log_record(business_id: str, step: str) -> LogRecord:
    return LogRecord(
        timestamp=datetime(2024, 5, 2, 10, 0, tzinfo=UTC),
        business_id=business_id,
        customer_id="+919800000001",
        input_type=InputType.TEXT,
        input_language=Language.HINGLISH,
        extracted_fields={"amount": 1000.0, "upi_ref": "123456789012"},
        match_candidate="INV-1",
        match_confidence=0.92,
        rule_applied="exact_match",
        decision=Action.MARK_PAID,
        approval_status=ApprovalStatus.PENDING,
        approver=None,
        final_message_sent=None,
        step=step,
    )


def test_memory_store_works():
    store = SqliteStore(":memory:")
    store.upsert_invoices("biz_1", [invoice("INV-1")])
    assert store.get_invoice("biz_1", "INV-1") == invoice("INV-1")


def test_rules_round_trip(db_path):
    rules = BusinessRules(business_id="biz_1", owner_phone="+919811111111", escalation_thresholds_days=[10, 20])
    SqliteStore(db_path).save_rules(rules)
    assert SqliteStore(db_path).get_rules("biz_1") == rules


def test_save_rules_replaces_previous(db_path):
    SqliteStore(db_path).save_rules(BusinessRules(business_id="biz_1", owner_phone="+911"))
    SqliteStore(db_path).save_rules(BusinessRules(business_id="biz_1", owner_phone="+912"))
    assert SqliteStore(db_path).get_rules("biz_1").owner_phone == "+912"


def test_unknown_rules_is_none(db_path):
    assert SqliteStore(db_path).get_rules("nope") is None


def test_invoices_round_trip(db_path):
    inv = invoice("INV-1", amount_paid=200.0, status=InvoiceStatus.PARTIAL)
    SqliteStore(db_path).upsert_invoices("biz_1", [inv])
    assert SqliteStore(db_path).get_invoice("biz_1", "INV-1") == inv


def test_upsert_replaces_existing_invoice(db_path):
    SqliteStore(db_path).upsert_invoices("biz_1", [invoice("INV-1", 1000.0)])
    SqliteStore(db_path).upsert_invoices("biz_1", [invoice("INV-1", 1500.0)])
    store = SqliteStore(db_path)
    assert store.get_invoice("biz_1", "INV-1").amount_due == 1500.0
    assert len(store.open_invoices("biz_1")) == 1


def test_open_invoices_excludes_paid(db_path):
    SqliteStore(db_path).upsert_invoices(
        "biz_1",
        [
            invoice("INV-1"),
            invoice("INV-2", amount_paid=100.0, status=InvoiceStatus.PARTIAL),
            invoice("INV-3", amount_paid=1000.0, status=InvoiceStatus.PAID),
        ],
    )
    ids = {i.invoice_id for i in SqliteStore(db_path).open_invoices("biz_1")}
    assert ids == {"INV-1", "INV-2"}


def test_invoices_of_another_business_never_leak(db_path):
    store = SqliteStore(db_path)
    store.upsert_invoices("biz_1", [invoice("INV-1", 1000.0)])
    store.upsert_invoices("biz_2", [invoice("INV-1", 5000.0), invoice("INV-9")])
    fresh = SqliteStore(db_path)
    assert [i.invoice_id for i in fresh.open_invoices("biz_1")] == ["INV-1"]
    assert fresh.get_invoice("biz_1", "INV-1").amount_due == 1000.0
    assert fresh.get_invoice("biz_1", "INV-9") is None
    fresh.apply_payment("biz_2", "INV-1", 5000.0)
    assert fresh.get_invoice("biz_1", "INV-1").status == InvoiceStatus.OPEN


def test_partial_then_full_payment(db_path):
    SqliteStore(db_path).upsert_invoices("biz_1", [invoice("INV-1", 1000.0)])

    first = SqliteStore(db_path).apply_payment("biz_1", "INV-1", 400.0)
    assert (first.amount_paid, first.status) == (400.0, InvoiceStatus.PARTIAL)
    assert SqliteStore(db_path).get_invoice("biz_1", "INV-1") == first

    second = SqliteStore(db_path).apply_payment("biz_1", "INV-1", 600.0)
    assert (second.amount_paid, second.status) == (1000.0, InvoiceStatus.PAID)
    assert SqliteStore(db_path).get_invoice("biz_1", "INV-1") == second
    assert SqliteStore(db_path).open_invoices("biz_1") == []


def test_overpayment_is_paid(db_path):
    SqliteStore(db_path).upsert_invoices("biz_1", [invoice("INV-1", 1000.0)])
    assert SqliteStore(db_path).apply_payment("biz_1", "INV-1", 1200.0).status == InvoiceStatus.PAID


def test_apply_payment_unknown_invoice_raises(db_path):
    with pytest.raises(KeyError):
        SqliteStore(db_path).apply_payment("biz_1", "INV-404", 100.0)


def test_approval_round_trip(db_path):
    aid = SqliteStore(db_path).create_approval("biz_1", decision(), "+919800000001", "hi")
    assert SqliteStore(db_path).get_approval(aid) == {
        "approval_id": aid,
        "business_id": "biz_1",
        "decision": decision(),
        "customer_phone": "+919800000001",
        "language": "hi",
        "status": ApprovalStatus.PENDING,
        "approver": None,
    }


def test_approval_ids_are_unique_across_connections(db_path):
    a = SqliteStore(db_path).create_approval("biz_1", decision(), "+91", "en")
    b = SqliteStore(db_path).create_approval("biz_1", decision(), "+91", "en")
    assert a != b


def test_unknown_approval_is_none(db_path):
    assert SqliteStore(db_path).get_approval("apr_missing") is None


def test_set_approval_status_round_trips(db_path):
    aid = SqliteStore(db_path).create_approval("biz_1", decision(), "+91", "en")
    SqliteStore(db_path).set_approval_status(aid, ApprovalStatus.APPROVED, "+919811111111")
    got = SqliteStore(db_path).get_approval(aid)
    assert (got["status"], got["approver"]) == (ApprovalStatus.APPROVED, "+919811111111")


def test_pending_approvals_filters_status_and_business(db_path):
    store = SqliteStore(db_path)
    pending = store.create_approval("biz_1", decision("INV-1"), "+91", "en")
    done = store.create_approval("biz_1", decision("INV-2"), "+91", "en")
    store.create_approval("biz_2", decision("INV-3"), "+91", "en")
    store.set_approval_status(done, ApprovalStatus.REJECTED, "+919811111111")
    assert [a["approval_id"] for a in SqliteStore(db_path).pending_approvals("biz_1")] == [pending]


def test_logs_round_trip_in_order_per_business(db_path):
    store = SqliteStore(db_path)
    steps = ["extract", "match", "decide", "approve", "reply"]
    for i, step in enumerate(steps):
        store.append_log(log_record("biz_1", step))
        if i == 2:
            store.append_log(log_record("biz_2", "other"))
    got = SqliteStore(db_path).logs("biz_1")
    assert [r.step for r in got] == steps
    assert got[0] == log_record("biz_1", "extract")
    assert [r.step for r in SqliteStore(db_path).logs("biz_2")] == ["other"]
