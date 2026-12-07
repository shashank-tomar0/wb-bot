import inspect
import sys
import threading
from datetime import UTC, date, datetime, timedelta

import pytest

from app import ports
from app.domain import (
    Action,
    ApprovalRecord,
    ApprovalStatus,
    BalanceChangedError,
    BusinessRules,
    Decision,
    ExtractedPayment,
    InputType,
    Invoice,
    InvoiceStatus,
    Language,
    LogRecord,
    PendingApproval,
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


def pending(invoice_id: str = "INV-1", phone: str | None = "+919800000001") -> PendingApproval:
    return PendingApproval(
        decision=decision(invoice_id),
        customer_phone=phone,
        language=Language.HINDI,
        input_type=InputType.UPI_REF,
        extracted_fields={"amount": 1000.0, "upi_ref": "123456789012"},
        match_confidence=0.81,
        requested_at=datetime(2024, 5, 2, 10, 0, tzinfo=UTC),
    )


def test_approval_round_trip(db_path):
    aid = SqliteStore(db_path).create_approval("biz_1", pending())
    assert SqliteStore(db_path).get_approval(aid) == ApprovalRecord(
        approval_id=aid, business_id="biz_1", **pending().model_dump()
    )


def test_approval_without_customer_phone_round_trips(db_path):
    aid = SqliteStore(db_path).create_approval("biz_1", pending(phone=None))
    assert SqliteStore(db_path).get_approval(aid).customer_phone is None


def test_approval_ids_are_unique_across_connections(db_path):
    a = SqliteStore(db_path).create_approval("biz_1", pending())
    b = SqliteStore(db_path).create_approval("biz_1", pending())
    assert a != b


def test_unknown_approval_is_none(db_path):
    assert SqliteStore(db_path).get_approval("apr_missing") is None


def test_resolve_approval_round_trips(db_path):
    aid = SqliteStore(db_path).create_approval("biz_1", pending())
    assert SqliteStore(db_path).resolve_approval(aid, ApprovalStatus.APPROVED, "+919811111111") is True
    got = SqliteStore(db_path).get_approval(aid)
    assert (got.status, got.approver) == (ApprovalStatus.APPROVED, "+919811111111")
    assert got.decision == decision()


def test_resolve_approval_only_once(db_path):
    aid = SqliteStore(db_path).create_approval("biz_1", pending())
    assert SqliteStore(db_path).resolve_approval(aid, ApprovalStatus.APPROVED, "+911") is True
    assert SqliteStore(db_path).resolve_approval(aid, ApprovalStatus.REJECTED, "+912") is False
    got = SqliteStore(db_path).get_approval(aid)
    assert (got.status, got.approver) == (ApprovalStatus.APPROVED, "+911")


def test_resolve_unknown_approval_is_false(db_path):
    assert SqliteStore(db_path).resolve_approval("apr_missing", ApprovalStatus.APPROVED, "+911") is False


def test_pending_approvals_filters_status_and_business(db_path):
    store = SqliteStore(db_path)
    open_id = store.create_approval("biz_1", pending("INV-1"))
    done = store.create_approval("biz_1", pending("INV-2"))
    store.create_approval("biz_2", pending("INV-3"))
    store.resolve_approval(done, ApprovalStatus.REJECTED, "+919811111111")
    got = SqliteStore(db_path).pending_approvals("biz_1")
    assert [a.approval_id for a in got] == [open_id]
    assert isinstance(got[0], ApprovalRecord)
    assert got[0].decision.invoice_id == "INV-1"


def test_two_decimal_rounding_reaches_paid(db_path):
    SqliteStore(db_path).upsert_invoices("biz_1", [invoice("INV-1", 100.0)])
    store = SqliteStore(db_path)
    for _ in range(9):
        store.apply_payment("biz_1", "INV-1", 10.10)
    last = store.apply_payment("biz_1", "INV-1", 9.10)
    assert (last.amount_paid, last.status) == (100.0, InvoiceStatus.PAID)
    assert SqliteStore(db_path).get_invoice("biz_1", "INV-1") == last


@pytest.mark.parametrize("shared", [True, False], ids=["shared_connection", "separate_connections"])
def test_concurrent_payments_do_not_lose_updates(db_path, shared):
    SqliteStore(db_path).upsert_invoices("biz_1", [invoice("INV-1", 1000.0)])
    stores = [SqliteStore(db_path)] * 2 if shared else [SqliteStore(db_path), SqliteStore(db_path)]
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def pay(store: SqliteStore) -> None:
        try:
            barrier.wait()
            store.apply_payment("biz_1", "INV-1", 400.0)
        except BaseException as e:  # surfaced below
            errors.append(e)

    # A tiny switch interval makes a read-compute-write race show up reliably.
    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        threads = [threading.Thread(target=pay, args=(s,)) for s in stores]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        sys.setswitchinterval(old_interval)
    assert errors == []
    got = SqliteStore(db_path).get_invoice("biz_1", "INV-1")
    assert (got.amount_paid, got.status) == (800.0, InvoiceStatus.PARTIAL)


def test_apply_payment_with_matching_expected_balance_applies(db_path):
    SqliteStore(db_path).upsert_invoices("biz_1", [invoice("INV-1", 1000.0, amount_paid=400.0)])
    got = SqliteStore(db_path).apply_payment("biz_1", "INV-1", 600.0, expected_balance=600.0)
    assert (got.amount_paid, got.status) == (1000.0, InvoiceStatus.PAID)
    assert SqliteStore(db_path).get_invoice("biz_1", "INV-1") == got


def test_apply_payment_compares_expected_balance_at_two_decimals(db_path):
    SqliteStore(db_path).upsert_invoices("biz_1", [invoice("INV-1", 100.0, amount_paid=89.9)])
    got = SqliteStore(db_path).apply_payment("biz_1", "INV-1", 10.1, expected_balance=10.1)
    assert (got.amount_paid, got.status) == (100.0, InvoiceStatus.PAID)


def test_apply_payment_with_stale_expected_balance_changes_nothing(db_path):
    SqliteStore(db_path).upsert_invoices("biz_1", [invoice("INV-1", 1000.0, amount_paid=400.0)])
    before = SqliteStore(db_path).get_invoice("biz_1", "INV-1")
    with pytest.raises(BalanceChangedError):
        SqliteStore(db_path).apply_payment("biz_1", "INV-1", 1000.0, expected_balance=1000.0)
    assert SqliteStore(db_path).get_invoice("biz_1", "INV-1") == before


def test_apply_payment_with_expected_balance_on_unknown_invoice_raises_key_error(db_path):
    with pytest.raises(KeyError):
        SqliteStore(db_path).apply_payment("biz_1", "INV-404", 100.0, expected_balance=100.0)


def test_store_stays_usable_after_a_balance_changed_refusal(db_path):
    store = SqliteStore(db_path)
    store.upsert_invoices("biz_1", [invoice("INV-1", 1000.0)])
    with pytest.raises(BalanceChangedError):
        store.apply_payment("biz_1", "INV-1", 500.0, expected_balance=999.0)
    assert store.apply_payment("biz_1", "INV-1", 500.0, expected_balance=1000.0).amount_paid == 500.0


@pytest.mark.parametrize("shared", [True, False], ids=["shared_connection", "separate_connections"])
def test_concurrent_compare_and_apply_has_exactly_one_winner(db_path, shared):
    SqliteStore(db_path).upsert_invoices("biz_1", [invoice("INV-1", 15000.0)])
    stores = [SqliteStore(db_path)] * 2 if shared else [SqliteStore(db_path), SqliteStore(db_path)]
    barrier = threading.Barrier(2)
    applied: list[Invoice] = []
    refused: list[BalanceChangedError] = []
    errors: list[BaseException] = []

    def pay(store: SqliteStore) -> None:
        try:
            barrier.wait()
            applied.append(store.apply_payment("biz_1", "INV-1", 15000.0, expected_balance=15000.0))
        except BalanceChangedError as e:
            refused.append(e)
        except BaseException as e:  # surfaced below
            errors.append(e)

    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        threads = [threading.Thread(target=pay, args=(s,)) for s in stores]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        sys.setswitchinterval(old_interval)
    assert errors == []
    assert (len(applied), len(refused)) == (1, 1)
    got = SqliteStore(db_path).get_invoice("biz_1", "INV-1")
    assert (got.amount_paid, got.status) == (15000.0, InvoiceStatus.PAID)


def test_file_db_parent_directory_is_created(tmp_path):
    path = tmp_path / "nested" / "dir" / "wb.sqlite3"
    SqliteStore(str(path)).save_rules(BusinessRules(business_id="biz_1", owner_phone="+911"))
    assert path.exists()
    assert SqliteStore(str(path)).get_rules("biz_1").owner_phone == "+911"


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


def test_log_rule_reason_round_trips(db_path):
    record = log_record("biz_1", "decide").model_copy(update={"rule_reason": "paid 1000.00 == balance 1000.00"})
    SqliteStore(db_path).append_log(record)
    assert SqliteStore(db_path).logs("biz_1") == [record]


def test_sqlite_store_has_every_port_method_with_matching_parameters():
    for name, proto_fn in vars(ports.Store).items():
        if name.startswith("_") or not callable(proto_fn):
            continue
        impl = getattr(SqliteStore, name, None)
        assert impl is not None, f"SqliteStore missing {name}"
        assert list(inspect.signature(impl).parameters) == list(inspect.signature(proto_fn).parameters), name


def test_inbound_message_seen_once(db_path):
    store = SqliteStore(db_path)
    assert store.mark_inbound_seen("SM1") is True
    assert store.mark_inbound_seen("SM1") is False
    assert store.mark_inbound_seen("SM2") is True


def test_inbound_seen_survives_reconnect(db_path):
    assert SqliteStore(db_path).mark_inbound_seen("SM1") is True
    assert SqliteStore(db_path).mark_inbound_seen("SM1") is False


def credit(upi_ref: str | None, amount: float = 1000.0) -> ExtractedPayment:
    return ExtractedPayment(
        amount=amount,
        upi_ref=upi_ref,
        payer_name="RAMESH TRADERS",
        paid_on=date(2024, 5, 2),
        raw_text=f"UPI/{upi_ref}/RAMESH TRADERS",
    )


def test_statement_credit_round_trips_after_reconnect(db_path):
    SqliteStore(db_path).save_statement_credits("biz_1", [credit("111111111111"), credit("222222222222", 500.0)])
    store = SqliteStore(db_path)
    assert store.find_statement_credit("biz_1", "111111111111") == credit("111111111111")
    assert store.find_statement_credit("biz_1", "222222222222") == credit("222222222222", 500.0)


def test_unknown_statement_credit_is_none(db_path):
    SqliteStore(db_path).save_statement_credits("biz_1", [credit("111111111111")])
    assert SqliteStore(db_path).find_statement_credit("biz_1", "999999999999") is None


def test_reuploaded_statement_credit_keeps_the_first_amount(db_path):
    SqliteStore(db_path).save_statement_credits("biz_1", [credit("111111111111", 1000.0)])
    SqliteStore(db_path).save_statement_credits("biz_1", [credit("111111111111", 750.0), credit("222222222222", 500.0)])
    store = SqliteStore(db_path)
    assert store.find_statement_credit("biz_1", "111111111111") == credit("111111111111", 1000.0)
    assert store.find_statement_credit("biz_1", "222222222222") == credit("222222222222", 500.0)


def test_reupload_leaves_a_claimed_credit_and_its_claim_untouched(db_path):
    store = SqliteStore(db_path)
    store.save_statement_credits("biz_1", [credit("123456789012", 1000.0)])
    holder = claimed_by_approval(store, ApprovalStatus.APPROVED)
    SqliteStore(db_path).save_statement_credits("biz_1", [credit("123456789012", 5000.0)])
    fresh = SqliteStore(db_path)
    assert fresh.find_statement_credit("biz_1", "123456789012") == credit("123456789012", 1000.0)
    assert fresh.claim_payment_ref("biz_1", "123456789012", holder) is True
    assert fresh.claim_payment_ref("biz_1", "123456789012", fresh.create_approval("biz_1", pending())) is False


def test_statement_credits_of_another_business_never_leak(db_path):
    SqliteStore(db_path).save_statement_credits("biz_2", [credit("111111111111")])
    assert SqliteStore(db_path).find_statement_credit("biz_1", "111111111111") is None


def test_statement_credit_without_upi_ref_is_skipped(db_path):
    store = SqliteStore(db_path)
    store.save_statement_credits("biz_1", [credit(None), credit("111111111111")])
    assert store.find_statement_credit("biz_1", "111111111111") == credit("111111111111")


def test_approval_payment_ref_round_trips(db_path):
    approval = pending().model_copy(update={"payment_ref": "123456789012"})
    aid = SqliteStore(db_path).create_approval("biz_1", approval)
    assert SqliteStore(db_path).get_approval(aid).payment_ref == "123456789012"


def test_first_claim_on_a_payment_ref_wins(db_path):
    store = SqliteStore(db_path)
    assert store.claim_payment_ref("biz_1", "123456789012", "apr_a") is True
    assert store.claim_payment_ref("biz_1", "123456789012", "apr_b") is False


def test_reclaim_by_the_same_approval_is_true(db_path):
    assert SqliteStore(db_path).claim_payment_ref("biz_1", "123456789012", "apr_a") is True
    assert SqliteStore(db_path).claim_payment_ref("biz_1", "123456789012", "apr_a") is True


def test_claim_survives_reconnect(db_path):
    assert SqliteStore(db_path).claim_payment_ref("biz_1", "123456789012", "apr_a") is True
    assert SqliteStore(db_path).claim_payment_ref("biz_1", "123456789012", "apr_b") is False


def test_claims_are_scoped_per_business(db_path):
    store = SqliteStore(db_path)
    assert store.claim_payment_ref("biz_1", "123456789012", "apr_a") is True
    assert store.claim_payment_ref("biz_2", "123456789012", "apr_b") is True


def test_claims_are_scoped_per_ref(db_path):
    store = SqliteStore(db_path)
    assert store.claim_payment_ref("biz_1", "111111111111", "apr_a") is True
    assert store.claim_payment_ref("biz_1", "222222222222", "apr_b") is True


@pytest.mark.parametrize("shared", [True, False], ids=["shared_connection", "separate_connections"])
def test_concurrent_claims_on_one_ref_have_exactly_one_winner(db_path, shared):
    stores = [SqliteStore(db_path)] * 2 if shared else [SqliteStore(db_path), SqliteStore(db_path)]
    barrier = threading.Barrier(2)
    results: dict[str, bool] = {}
    errors: list[BaseException] = []

    def claim(store: SqliteStore, approval_id: str) -> None:
        try:
            barrier.wait()
            results[approval_id] = store.claim_payment_ref("biz_1", "123456789012", approval_id)
        except BaseException as e:  # surfaced below
            errors.append(e)

    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        threads = [threading.Thread(target=claim, args=(s, f"apr_{i}")) for i, s in enumerate(stores)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        sys.setswitchinterval(old_interval)
    assert errors == []
    assert sorted(results.values()) == [False, True]
    winner = next(aid for aid, won in results.items() if won)
    assert SqliteStore(db_path).claim_payment_ref("biz_1", "123456789012", winner) is True


DEAD = [ApprovalStatus.REJECTED, ApprovalStatus.NEEDS_INFO, ApprovalStatus.TIMED_OUT]


def claimed_by_approval(store: SqliteStore, status: ApprovalStatus | None = None) -> str:
    holder = store.create_approval("biz_1", pending())
    assert store.claim_payment_ref("biz_1", "123456789012", holder) is True
    if status is not None:
        assert store.resolve_approval(holder, status, "+919800000009") is True
    return holder


@pytest.mark.parametrize("status", DEAD)
def test_claim_held_by_dead_approval_is_taken_over(db_path, status):
    store = SqliteStore(db_path)
    old = claimed_by_approval(store, status)
    new = store.create_approval("biz_1", pending())
    assert store.claim_payment_ref("biz_1", "123456789012", new) is True
    assert SqliteStore(db_path).claim_payment_ref("biz_1", "123456789012", new) is True
    assert SqliteStore(db_path).claim_payment_ref("biz_1", "123456789012", old) is False


@pytest.mark.parametrize("status", [None, ApprovalStatus.APPROVED], ids=["pending", "approved"])
def test_claim_held_by_live_approval_is_never_taken_over(db_path, status):
    store = SqliteStore(db_path)
    holder = claimed_by_approval(store, status)
    new = store.create_approval("biz_1", pending())
    assert store.claim_payment_ref("biz_1", "123456789012", new) is False
    assert store.claim_payment_ref("biz_1", "123456789012", holder) is True


def test_taken_over_claim_is_kept_once_new_holder_is_approved(db_path):
    store = SqliteStore(db_path)
    claimed_by_approval(store, ApprovalStatus.REJECTED)
    new = store.create_approval("biz_1", pending())
    assert store.claim_payment_ref("biz_1", "123456789012", new) is True
    assert store.resolve_approval(new, ApprovalStatus.APPROVED, "+919800000009") is True
    third = store.create_approval("biz_1", pending())
    assert store.claim_payment_ref("biz_1", "123456789012", third) is False


@pytest.mark.parametrize("shared", [True, False], ids=["shared_connection", "separate_connections"])
def test_concurrent_takeovers_of_a_dead_claim_have_exactly_one_winner(db_path, shared):
    claimed_by_approval(SqliteStore(db_path), ApprovalStatus.TIMED_OUT)
    stores = [SqliteStore(db_path)] * 2 if shared else [SqliteStore(db_path), SqliteStore(db_path)]
    contenders = [s.create_approval("biz_1", pending()) for s in stores]
    barrier = threading.Barrier(2)
    results: dict[str, bool] = {}
    errors: list[BaseException] = []

    def claim(store: SqliteStore, approval_id: str) -> None:
        try:
            barrier.wait()
            results[approval_id] = store.claim_payment_ref("biz_1", "123456789012", approval_id)
        except BaseException as e:  # surfaced below
            errors.append(e)

    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        threads = [threading.Thread(target=claim, args=pair) for pair in zip(stores, contenders, strict=True)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        sys.setswitchinterval(old_interval)
    assert errors == []
    assert sorted(results.values()) == [False, True]
    winner = next(aid for aid, won in results.items() if won)
    loser = next(aid for aid, won in results.items() if not won)
    assert SqliteStore(db_path).claim_payment_ref("biz_1", "123456789012", winner) is True
    assert SqliteStore(db_path).claim_payment_ref("biz_1", "123456789012", loser) is False


def test_take_outbound_returns_held_bodies_oldest_first_then_empties(db_path):
    store = SqliteStore(db_path)
    store.enqueue_outbound("biz_1", "+919800000001", "first", "text")
    store.enqueue_outbound("biz_1", "+919800000001", "second", "approval", "apr_1")
    assert store.take_outbound("biz_1", "+919800000001") == ["first", "second"]
    assert store.take_outbound("biz_1", "+919800000001") == []
    assert store.outbound("biz_1") == []


def test_take_outbound_with_nothing_held_is_empty(db_path):
    assert SqliteStore(db_path).take_outbound("biz_1", "+919800000001") == []


def test_take_outbound_only_takes_that_phone_and_business(db_path):
    store = SqliteStore(db_path)
    store.enqueue_outbound("biz_1", "+919800000001", "mine", "text")
    store.enqueue_outbound("biz_1", "+919800000002", "other phone", "text")
    store.enqueue_outbound("biz_2", "+919800000001", "other business", "text")
    assert store.take_outbound("biz_1", "+919800000001") == ["mine"]
    assert [m["body"] for m in store.outbound("biz_1")] == ["other phone"]
    assert store.take_outbound("biz_2", "+919800000001") == ["other business"]


def test_outbound_lists_held_messages_without_removing_them(db_path):
    store = SqliteStore(db_path)
    store.enqueue_outbound("biz_1", "+919800000009", "Approve INV-1?", "approval", "apr_1")
    store.enqueue_outbound("biz_1", "+919800000001", "Payment received", "text")
    held = store.outbound("biz_1")
    assert [{k: m[k] for k in ("to", "body", "kind", "approval_id")} for m in held] == [
        {"to": "+919800000009", "body": "Approve INV-1?", "kind": "approval", "approval_id": "apr_1"},
        {"to": "+919800000001", "body": "Payment received", "kind": "text", "approval_id": None},
    ]
    assert all(datetime.fromisoformat(m["created_at"]).tzinfo is not None for m in held)
    assert len(store.outbound("biz_1")) == 2


def test_outbound_filters_by_phone_and_business(db_path):
    store = SqliteStore(db_path)
    store.enqueue_outbound("biz_1", "+919800000001", "a", "text")
    store.enqueue_outbound("biz_1", "+919800000002", "b", "text")
    store.enqueue_outbound("biz_2", "+919800000001", "c", "text")
    assert [m["body"] for m in store.outbound("biz_1", "+919800000001")] == ["a"]
    assert [m["body"] for m in store.outbound("biz_1")] == ["a", "b"]


def test_outbox_survives_reconnect(db_path):
    SqliteStore(db_path).enqueue_outbound("biz_1", "+919800000001", "held", "text")
    assert [m["body"] for m in SqliteStore(db_path).outbound("biz_1")] == ["held"]
    assert SqliteStore(db_path).take_outbound("biz_1", "+919800000001") == ["held"]
    assert SqliteStore(db_path).outbound("biz_1") == []


@pytest.mark.parametrize("shared", [True, False], ids=["shared_connection", "separate_connections"])
def test_concurrent_takes_for_one_phone_get_disjoint_sets_covering_everything(db_path, shared):
    stores = [SqliteStore(db_path)] * 2 if shared else [SqliteStore(db_path), SqliteStore(db_path)]
    bodies = [f"msg {i}" for i in range(50)]
    barrier = threading.Barrier(3)
    taken: list[list[str]] = [[], []]
    errors: list[BaseException] = []

    def enqueue() -> None:
        try:
            barrier.wait()
            for b in bodies:
                stores[0].enqueue_outbound("biz_1", "+919800000001", b, "text")
        except BaseException as e:  # surfaced below
            errors.append(e)

    def take(i: int) -> None:
        try:
            barrier.wait()
            for _ in range(200):
                taken[i].extend(stores[i].take_outbound("biz_1", "+919800000001"))
        except BaseException as e:  # surfaced below
            errors.append(e)

    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        threads = [threading.Thread(target=enqueue), *(threading.Thread(target=take, args=(i,)) for i in (0, 1))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        sys.setswitchinterval(old_interval)
    assert errors == []
    rest = SqliteStore(db_path).take_outbound("biz_1", "+919800000001")
    assert set(taken[0]).isdisjoint(taken[1])
    assert sorted(taken[0] + taken[1] + rest) == sorted(bodies)
    for got in taken:
        assert got == sorted(got, key=bodies.index)


def test_chat_returns_lines_oldest_first_with_utc_timestamps(db_path):
    store = SqliteStore(db_path)
    store.record_chat("biz_1", "+919800000001", "in", "paid 500 for INV-1")
    store.record_chat("biz_1", "+919800000001", "out", "Payment received", "text")
    store.record_chat("biz_1", "+919800000009", "out", "Approve INV-1?", "approval")
    store.record_chat("biz_1", "+919800000001", "in", "voice note text", "voice")
    lines = store.chat("biz_1")
    assert [{k: v for k, v in m.items() if k != "created_at"} for m in lines] == [
        {"phone": "+919800000001", "direction": "in", "body": "paid 500 for INV-1", "kind": "text"},
        {"phone": "+919800000001", "direction": "out", "body": "Payment received", "kind": "text"},
        {"phone": "+919800000009", "direction": "out", "body": "Approve INV-1?", "kind": "approval"},
        {"phone": "+919800000001", "direction": "in", "body": "voice note text", "kind": "voice"},
    ]
    stamps = [datetime.fromisoformat(m["created_at"]) for m in lines]
    assert all(s.utcoffset() == timedelta(0) for s in stamps)
    assert stamps == sorted(stamps)


def test_chat_filters_by_phone(db_path):
    store = SqliteStore(db_path)
    store.record_chat("biz_1", "+919800000001", "in", "a")
    store.record_chat("biz_1", "+919800000002", "in", "b")
    store.record_chat("biz_1", "+919800000001", "out", "c")
    assert [m["body"] for m in store.chat("biz_1", "+919800000001")] == ["a", "c"]
    assert [m["body"] for m in store.chat("biz_1", "+919800000002")] == ["b"]
    assert store.chat("biz_1", "+919800000003") == []


def test_chat_of_another_business_never_leaks(db_path):
    store = SqliteStore(db_path)
    store.record_chat("biz_1", "+919800000001", "in", "mine")
    store.record_chat("biz_2", "+919800000001", "in", "theirs")
    assert [m["body"] for m in store.chat("biz_1")] == ["mine"]
    assert [m["body"] for m in store.chat("biz_1", "+919800000001")] == ["mine"]
    assert [m["body"] for m in store.chat("biz_2")] == ["theirs"]
    assert store.chat("biz_3") == []


def test_chat_survives_reconnect(db_path):
    SqliteStore(db_path).record_chat("biz_1", "+919800000001", "in", "hello")
    SqliteStore(db_path).record_chat("biz_1", "+919800000001", "out", "hi")
    assert [(m["direction"], m["body"]) for m in SqliteStore(db_path).chat("biz_1")] == [("in", "hello"), ("out", "hi")]
