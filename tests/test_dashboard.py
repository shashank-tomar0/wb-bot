"""Dashboard approvals (WB-40): the owner approves on the web through the same Pipeline.handle_owner_reply checks.

Real Pipeline, RuleEngine and Replies through create_app; FakeStore (it has the outbox) and fakes for SIE and Twilio.
Approvals are opened by uploading a bank statement, so the rule engine decides them.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.api.auth import ADMIN_COOKIE
from app.config import Settings
from app.domain import (
    Action,
    ApprovalStatus,
    Decision,
    ExtractedPayment,
    InputType,
    Invoice,
    InvoiceStatus,
    Language,
    LogRecord,
    PendingApproval,
)
from app.main import Deps, create_app
from tests.fakes import FakeExtractor, FakeMatcher, FakeMessenger, FakeStore, FakeTranscriber

BIZ = "biz_001"
OWNER = "+919800000000"
ADMIN = "admin-s3cret"
IST = timezone(timedelta(hours=5, minutes=30))
T0 = datetime(2026, 11, 25, 10, 0, tzinfo=IST)
HTML = {"Accept": "text/html,application/xhtml+xml"}
STATEMENT = (
    "Date,Narration,Chq/Ref No,Credit\n"
    "25/11/2026,UPI/412345678901/RAJESH TRADERS/rajesh@okaxis,0000412345678901,15000.00\n"
)


class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class World:
    def __init__(self, scores: dict[str, float] | None = None):
        self.store = FakeStore()
        self.store.upsert_invoices(
            BIZ,
            [
                Invoice(
                    invoice_id="INV-2234",
                    customer_name="Rajesh Traders",
                    customer_phone="+919811111111",
                    amount_due=15000,
                    due_date=date(2026, 11, 20),
                    credit_term_days=30,
                )
            ],
        )
        self.messenger = FakeMessenger()
        self.clock = Clock(T0)
        settings = Settings(_env_file=None, business_id=BIZ, owner_phone=OWNER, admin_token=ADMIN)
        deps = Deps(
            store=self.store,
            messenger=self.messenger,
            extractor=FakeExtractor(ExtractedPayment(amount=15000)),
            transcriber=FakeTranscriber(""),
            matcher=FakeMatcher(scores if scores is not None else {"INV-2234": 0.95}, confident=True),
            clock=self.clock,
        )
        self.client = TestClient(create_app(settings, deps=deps))
        self.client.__enter__()  # lifespan seeds the owner's rules
        self.client.cookies.set(ADMIN_COOKIE, ADMIN)

    def upload_statement(self) -> str:
        response = self.client.post("/statements", files={"file": ("s.csv", STATEMENT.encode(), "text/csv")})
        assert response.status_code == 200, response.text
        [approval] = response.json()["approvals"]
        return approval["approval_id"]

    def choose(self, approval_id: str, choice: str):
        return self.client.post(f"/approvals/{approval_id}/{choice}", follow_redirects=False)

    def page(self, url: str = "/approvals") -> str:
        response = self.client.get(url, headers=HTML)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        return response.text


def test_approvals_page_lists_each_pending_approval_with_its_three_buttons():
    w = World()
    approval_id = w.upload_statement()

    page = w.page()

    assert "Rajesh Traders" in page
    assert "INV-2234" in page
    assert "15,000" in page
    assert "Mark paid" in page
    approval = w.store.get_approval(approval_id)
    assert approval.decision.rule_applied in page
    assert approval.decision.reason in page
    assert "25 Nov, 10:00 IST" in page  # requested time, same style as the rest of the app
    for choice in ("approve", "reject", "info"):
        assert f'action="/approvals/{approval_id}/{choice}"' in page
    assert page.count('method="post"') == 3
    assert ADMIN not in page  # the token never goes into links or form actions
    assert 'name="viewport"' in page  # usable on a phone browser


def test_approvals_without_html_accept_stays_json():
    w = World()
    approval_id = w.upload_statement()

    response = w.client.get("/approvals")

    assert response.headers["content-type"].startswith("application/json")
    assert [a["approval_id"] for a in response.json()] == [approval_id]


def test_approve_button_applies_the_payment_and_redirects_back_with_a_notice():
    w = World()
    approval_id = w.upload_statement()

    response = w.choose(approval_id, "approve")

    assert response.status_code == 303
    assert response.headers["location"].startswith("/approvals")
    assert w.store.get_invoice(BIZ, "INV-2234").status == InvoiceStatus.PAID
    approval = w.store.get_approval(approval_id)
    assert (approval.status, approval.approver) == (ApprovalStatus.APPROVED, OWNER)
    page = w.page(response.headers["location"])
    assert f"Approved {approval_id}: payment recorded." in page
    assert approval_id in page
    assert f'action="/approvals/{approval_id}/approve"' not in page  # no longer pending


@pytest.mark.parametrize(
    ("choice", "status", "notice"),
    [("reject", ApprovalStatus.REJECTED, "Rejected"), ("info", ApprovalStatus.NEEDS_INFO, "more info")],
)
def test_reject_and_info_hold_the_approval_without_moving_money(choice, status, notice):
    w = World()
    approval_id = w.upload_statement()

    response = w.choose(approval_id, choice)

    assert response.status_code == 303
    assert w.store.get_approval(approval_id).status == status
    assert w.store.get_invoice(BIZ, "INV-2234").amount_paid == 0
    assert notice in w.page(response.headers["location"])


def test_second_click_is_refused_by_the_pipeline_and_says_so():
    w = World()
    approval_id = w.upload_statement()
    w.choose(approval_id, "approve")

    response = w.choose(approval_id, "approve")

    assert response.status_code == 303
    assert w.store.get_invoice(BIZ, "INV-2234").amount_paid == 15000  # paid once
    assert "no longer pending" in w.page(response.headers["location"])
    assert w.store.logs(BIZ)[-1].step == "approval_not_pending"


def test_stale_approval_is_refused_by_the_pipeline_safety_check():
    w = World()
    approval_id = w.upload_statement()
    w.store.apply_payment(BIZ, "INV-2234", 5000)  # balance changed after the owner was asked

    response = w.choose(approval_id, "approve")

    assert w.store.get_invoice(BIZ, "INV-2234").amount_paid == 5000
    assert "Not applied" in w.page(response.headers["location"])


def test_expired_approval_cannot_be_approved_from_the_page():
    w = World()
    approval_id = w.upload_statement()
    w.clock.now = T0 + timedelta(hours=2)

    response = w.choose(approval_id, "approve")

    assert w.store.get_approval(approval_id).status == ApprovalStatus.TIMED_OUT
    assert w.store.get_invoice(BIZ, "INV-2234").amount_paid == 0
    assert "no longer pending" in w.page(response.headers["location"])


def test_unknown_choice_is_404_and_changes_nothing():
    w = World()
    approval_id = w.upload_statement()

    assert w.choose(approval_id, "approved").status_code == 404
    assert w.store.get_approval(approval_id).status == ApprovalStatus.PENDING


def test_unknown_approval_is_404():
    w = World()

    assert w.choose("apr_999", "approve").status_code == 404


def test_approval_of_another_business_is_404():
    w = World()
    pending = w.store.get_approval(w.upload_statement())
    other = w.store.create_approval(
        "biz_other", PendingApproval(**pending.model_dump(include=set(PendingApproval.model_fields)))
    )

    assert w.choose(other, "approve").status_code == 404
    assert w.store.get_approval(other).status == ApprovalStatus.PENDING


def test_get_never_changes_state():
    w = World()
    approval_id = w.upload_statement()

    response = w.client.get(f"/approvals/{approval_id}/approve")

    assert response.status_code in (404, 405)
    assert w.store.get_approval(approval_id).status == ApprovalStatus.PENDING


def test_choice_needs_the_admin_cookie_or_token():
    w = World()
    approval_id = w.upload_statement()
    w.client.cookies.clear()

    assert w.choose(approval_id, "approve").status_code == 401
    assert w.client.post(f"/approvals/{approval_id}/approve?token={ADMIN}", follow_redirects=False).status_code == 303
    assert w.store.get_approval(approval_id).status == ApprovalStatus.APPROVED


def test_owner_inbox_shows_held_messages_for_the_owner_only():
    w = World()
    w.store.enqueue_outbound(BIZ, OWNER, "Approve apr_1? Reply 1/2/3", "approval", "apr_1")
    w.store.enqueue_outbound(BIZ, "+919811111111", "customer secret", "text")

    page = w.page()

    assert "Approve apr_1? Reply 1/2/3" in page
    assert "customer secret" not in page


def test_page_escapes_every_value():
    w = World()
    evil = "<script>alert(1)</script>"
    w.store.create_approval(
        BIZ,
        PendingApproval(
            decision=Decision(
                action=Action.MARK_PAID,
                invoice_id=f"INV{evil}",
                amount=10,
                requires_approval=True,
                rule_applied=f"rule{evil}",
                reason=f"reason{evil}",
            ),
            customer_phone=f"+91{evil}",
            language=Language.ENGLISH,
            input_type=InputType.TEXT,
            extracted_fields={"statement_amount": 10},
            match_confidence=0.9,
            requested_at=T0,
        ),
    )
    w.store.enqueue_outbound(BIZ, OWNER, f"inbox{evil}", "text")

    page = w.page("/approvals?approval=%3Cb%3E&result=payment_applied")

    assert "<script>" not in page
    assert "<b>" not in page
    assert "&lt;script&gt;" in page


def test_notice_query_with_unknown_result_shows_no_notice():
    w = World()

    page = w.page("/approvals?approval=apr_1&result=you_have_been_hacked")

    assert "you_have_been_hacked" not in page


def _with_customer_phone(w: World, approval_id: str) -> None:
    record = w.store.get_approval(approval_id)
    w.store.approvals[approval_id] = record.model_copy(update={"customer_phone": "+919811111111"})


def _raise(*args, **kwargs):
    raise RuntimeError("twilio down")


def test_approve_when_the_customer_cannot_be_notified_logs_it_and_says_so():
    w = World()
    approval_id = w.upload_statement()
    _with_customer_phone(w, approval_id)
    w.messenger.send_text = _raise

    response = w.choose(approval_id, "approve")

    assert response.status_code == 303
    assert w.store.get_invoice(BIZ, "INV-2234").status == InvoiceStatus.PAID
    approval = w.store.get_approval(approval_id)
    record = w.store.logs(BIZ)[-1]
    assert record.step == "customer_notify_failed"
    assert (record.customer_id, record.approver) == ("+919811111111", OWNER)
    assert (record.rule_applied, record.rule_reason) == (approval.decision.rule_applied, approval.decision.reason)
    assert record.approval_status == ApprovalStatus.APPROVED
    assert "RuntimeError: twilio down" in record.extracted_fields["error"]
    assert "Payment recorded; the customer could not be notified" in w.page(response.headers["location"])


def test_approve_that_fails_otherwise_logs_an_error_and_redirects_with_a_generic_notice():
    w = World()
    approval_id = w.upload_statement()
    w.store.apply_payment = _raise

    response = w.choose(approval_id, "approve")

    assert response.status_code == 303
    record = w.store.logs(BIZ)[-1]
    assert record.step == "error"
    assert "RuntimeError: twilio down" in record.extracted_fields["error"]
    page = w.page(response.headers["location"])
    assert f"Something went wrong with {approval_id}" in page
    assert "twilio down" not in page


def test_owner_inbox_hides_prompts_for_approvals_that_are_no_longer_pending():
    w = World()
    answered = w.upload_statement()
    w.store.enqueue_outbound(BIZ, OWNER, f"Approve {answered}? Reply 1/2/3", "approval", answered)
    w.store.enqueue_outbound(BIZ, OWNER, "Approve apr_999? Reply 1/2/3", "approval", "apr_999")
    w.store.enqueue_outbound(BIZ, OWNER, "a plain note", "text")
    w.choose(answered, "reject")

    page = w.page()

    assert f"Approve {answered}?" not in page
    assert "Approve apr_999? Reply 1/2/3" in page
    assert "a plain note" in page


# --- WB-52: approvals and audit log on the shared shell --------------------------------------------------------------


def _log(step: str, at: datetime, **fields) -> LogRecord:
    values = {
        "timestamp": at,
        "business_id": BIZ,
        "customer_id": "+919811111111",
        "input_type": InputType.TEXT,
        "input_language": Language.HINDI,
        "extracted_fields": {"amount": 15000},
        "match_candidate": "INV-2234",
        "match_confidence": 0.93,
        "rule_applied": "exact_match",
        "rule_reason": "amount equals balance",
        "decision": Action.MARK_PAID,
        "approval_status": ApprovalStatus.NOT_REQUIRED,
        "approver": None,
        "final_message_sent": "धन्यवाद, ₹15,000 मिल गए",
        "step": step,
    }
    return LogRecord(**{**values, **fields})


def test_approvals_page_is_a_decision_card_on_the_shell():
    w = World()
    approval_id = w.upload_statement()

    page = w.page()

    assert '<a href="/approvals" aria-current="page">' in page  # the shared side nav, Approvals active
    assert page.count("<html") == 1
    assert '<article class="wb-card wb-decision"' in page
    assert "Rajesh Traders" in page and "INV-2234" in page
    assert '<span class="dh-badge dh-badge--green">Mark paid</span>' in page
    assert "₹15,000" in page
    assert "Bank statement row" in page
    assert "95%" in page  # match confidence
    assert "10:00 IST" in page
    for choice, cls in (
        ("approve", "dh-rim-button wb-big"),
        ("reject", "dh-rim-button wb-big dh-rim-button--white wb-rim-bad"),
        ("info", "dh-rim-button wb-big dh-rim-button--white"),
    ):
        form = f'<form method="post" action="/approvals/{approval_id}/{choice}">'
        assert form in page
        assert f'class="{cls}"' in page.split(form, 1)[1].split("</form>", 1)[0]


def test_approvals_page_with_nothing_pending_shows_the_empty_state():
    w = World()

    page = w.page()

    assert 'class="dh-empty"' in page
    assert "Nothing waiting for you" in page
    assert 'method="post"' not in page


@pytest.mark.parametrize(
    ("setup", "kind"),
    [
        (lambda w: None, "good"),
        (lambda w: w.store.apply_payment(BIZ, "INV-2234", 5000), "warn"),
        (lambda w: setattr(w.store, "apply_payment", _raise), "bad"),
    ],
)
def test_notice_after_an_action_uses_the_shell_notice_with_a_kind(setup, kind):
    w = World()
    approval_id = w.upload_statement()
    setup(w)

    page = w.page(w.choose(approval_id, "approve").headers["location"])

    assert f'class="dh-notice wb-notice" data-kind="{kind}"' in page
    assert page.count('class="dh-notice') == 1


def test_owner_inbox_is_a_quiet_list_on_the_approvals_page():
    w = World()
    w.store.enqueue_outbound(BIZ, OWNER, "Approve apr_1? Reply 1/2/3", "approval", "apr_1")

    page = w.page()

    inbox = page.split('class="wb-inbox"', 1)[1]
    assert "Approve apr_1? Reply 1/2/3" in inbox


def test_logs_page_is_a_sticky_table_newest_first_with_ist_times_and_step_badges():
    w = World()
    utc = UTC
    w.store.append_log(_log("customer_reply", datetime(2026, 11, 25, 4, 30, tzinfo=utc)))  # 10:00 IST
    w.store.append_log(_log("approval_requested", datetime(2026, 11, 25, 4, 31, tzinfo=utc)))
    w.store.append_log(_log("stale_decision", datetime(2026, 11, 25, 4, 32, tzinfo=utc)))
    w.store.append_log(_log("error", datetime(2026, 11, 25, 4, 33, tzinfo=utc)))
    w.store.append_log(_log("payment_applied", datetime(2026, 11, 25, 4, 34, tzinfo=utc)))

    page = w.page("/logs")

    assert '<a href="/logs" aria-current="page">' in page
    assert '<table class="wb-table">' in page and "<thead>" in page
    body = page.split("<tbody>", 1)[1]
    order = [body.index(f">{step}</span>") for step in ("payment_applied", "error", "stale_decision")]
    assert order == sorted(order)  # newest first
    assert "2026-11-25 10:00 IST" in page
    assert '<span class="dh-badge dh-badge--green">payment_applied</span>' in page
    assert '<span class="dh-badge dh-badge--blue">approval_requested</span>' in page
    assert '<span class="dh-badge wb-badge-warn">stale_decision</span>' in page
    assert '<span class="dh-badge wb-badge-bad">error</span>' in page
    assert '<span class="dh-badge">customer_reply</span>' in page
    assert "धन्यवाद, ₹15,000 मिल गए" in page  # Hindi message text as is
    assert "93%" in page


def test_each_log_row_expands_to_its_full_json_escaped():
    w = World()
    evil = "<script>alert(1)</script>"
    w.store.append_log(_log("error", T0, extracted_fields={"error": evil, "note": "भुगतान"}))

    page = w.page("/logs")

    details = page.split("<details", 1)[1].split("</details>", 1)[0]
    assert "&quot;error&quot;: &quot;&lt;script&gt;alert(1)&lt;/script&gt;&quot;" in details
    assert "भुगतान" in details  # not \u-escaped
    assert "\n  &quot;step&quot;: &quot;error&quot;" in details  # pretty-printed
    assert "<script>" not in page


def test_logs_step_filter_links_and_filtering():
    w = World()
    w.store.append_log(_log("customer_reply", T0))
    w.store.append_log(_log("payment_applied", T0, final_message_sent="applied-row"))

    page = w.page("/logs?step=payment_applied")

    assert 'href="/logs?step=payment_applied" aria-current="page"' in page
    assert 'href="/logs"' in page and 'href="/logs?step=error"' in page
    assert "applied-row" in page
    assert ">customer_reply</span>" not in page.split("<tbody>", 1)[1]


def test_logs_filter_with_no_matches_shows_an_empty_state_and_escapes_the_step():
    w = World()
    w.store.append_log(_log("customer_reply", T0))

    page = w.page("/logs?step=%3Cb%3Ex")

    assert 'class="dh-empty"' in page
    assert "<b>x" not in page and "&lt;b&gt;x" in page


def _card(w: World, decision: Decision, fields: dict, input_type: InputType = InputType.TEXT) -> str:
    w.store.create_approval(
        BIZ,
        PendingApproval(
            decision=decision,
            customer_phone="+919811111111",
            language=Language.ENGLISH,
            input_type=input_type,
            extracted_fields=fields,
            match_confidence=0.99,
            requested_at=T0,
        ),
    )
    page = w.page()
    return page.split('<article class="wb-card wb-decision"', 1)[1].split("</article>", 1)[0]


def _stat(card: str, label: str) -> str:
    return card.split(f'<span class="wb-stat-label">{label}</span>', 1)[1].split("</span>", 2)[0].rsplit(">", 1)[1]


def test_mismatch_card_shows_what_the_customer_said_not_the_bank_amount():
    w = World()
    decision = Decision(
        action=Action.FLAG_MISMATCH,
        invoice_id="INV-2234",
        amount=4000,
        requires_approval=True,
        rule_applied="statement_amount_conflict",
        reason="Customer said 3500.00; bank statement shows 4000.00.",
    )

    card = _card(w, decision, {"amount": 3500, "statement_amount": 4000})

    assert _stat(card, "Customer says") == "₹3,500"
    assert _stat(card, "Bank statement shows") == "₹4,000"
    assert "Approving records nothing" in card


def test_paid_card_says_how_much_approve_records():
    w = World()
    decision = Decision(
        action=Action.MARK_PAID,
        invoice_id="INV-2234",
        amount=15000,
        requires_approval=True,
        rule_applied="exact_match_close",
        reason="Paid 15000.00 equals balance 15000.00 on INV-2234.",
    )

    card = _card(w, decision, {"amount": 15000})

    assert _stat(card, "Customer says") == "₹15,000"
    assert "Approving records ₹15,000 on INV-2234" in card


def test_bank_row_card_labels_the_amount_as_the_bank_credit():
    w = World()
    decision = Decision(
        action=Action.MARK_PARTIAL,
        invoice_id="INV-2234",
        amount=4000,
        requires_approval=True,
        rule_applied="partial_payment_hold",
        reason="Paid 4000.00 of balance 15000.00.",
    )

    card = _card(w, decision, {"amount": 4000}, InputType.STATEMENT_ROW)

    assert _stat(card, "Bank credit") == "₹4,000"
    assert "Customer says" not in card
    assert "Approving records ₹4,000 on INV-2234" in card


def test_requested_time_uses_the_same_format_as_the_rest_of_the_app():
    w = World()
    decision = Decision(
        action=Action.MARK_PAID,
        invoice_id="INV-2234",
        amount=15000,
        requires_approval=True,
        rule_applied="exact_match_close",
        reason="r",
    )

    card = _card(w, decision, {"amount": 15000})

    assert "25 Nov, 10:00 IST" in card


def test_two_pending_approvals_on_one_invoice_warn_on_both_cards():
    w = World()
    partial = dict(
        action=Action.MARK_PARTIAL,
        invoice_id="INV-2234",
        requires_approval=True,
        rule_applied="partial_payment_hold",
        reason="r",
    )
    for amount in (4000, 3500):
        w.store.create_approval(
            BIZ,
            PendingApproval(
                decision=Decision(amount=amount, **partial),
                customer_phone="+919811111111",
                language=Language.ENGLISH,
                input_type=InputType.TEXT,
                extracted_fields={"amount": amount},
                match_confidence=0.9,
                requested_at=T0,
            ),
        )

    cards = w.page().split('<article class="wb-card wb-decision"')[1:]

    assert len(cards) == 2
    warnings = sorted(c.split("1 other pending approval is for INV-2234 (", 1)[1].split(")", 1)[0] for c in cards)
    assert warnings == ["₹3,500", "₹4,000"]  # each card names the other one


def test_a_single_pending_approval_has_no_sibling_warning():
    w = World()
    w.store.create_approval(
        BIZ,
        PendingApproval(
            decision=Decision(
                action=Action.MARK_PAID,
                invoice_id="INV-2234",
                amount=15000,
                requires_approval=True,
                rule_applied="exact_match_close",
                reason="r",
            ),
            customer_phone="+919811111111",
            language=Language.ENGLISH,
            input_type=InputType.TEXT,
            extracted_fields={"amount": 15000},
            match_confidence=0.9,
            requested_at=T0,
        ),
    )

    assert "other pending approval" not in w.page()


def test_approvals_page_reloads_itself_so_new_claims_appear_without_a_click():
    assert '<meta http-equiv="refresh" content="8">' in World().page()
