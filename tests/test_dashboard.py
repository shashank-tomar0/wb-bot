"""Dashboard approvals (WB-40): the owner approves on the web through the same Pipeline.handle_owner_reply checks.

Real Pipeline, RuleEngine and Replies through create_app; FakeStore (it has the outbox) and fakes for SIE and Twilio.
Approvals are opened by uploading a bank statement, so the rule engine decides them.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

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
    assert "mark_paid" in page
    approval = w.store.get_approval(approval_id)
    assert approval.decision.rule_applied in page
    assert approval.decision.reason in page
    assert "2026-11-25" in page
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
