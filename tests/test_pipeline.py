import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import pytest

from app.domain import (
    Action,
    ApprovalStatus,
    BusinessRules,
    Decision,
    ExtractedPayment,
    InboundMessage,
    InputType,
    Invoice,
    InvoiceStatus,
    Language,
    MatchCandidate,
    MatchResult,
    Tone,
)
from app.language import detect_language
from app.pipeline import Pipeline
from app.replies import Replies
from app.rules import RuleEngine
from app.store import SqliteStore
from tests.fakes import (
    FakeDecisionEngine,
    FakeExtractor,
    FakeMatcher,
    FakeMessenger,
    FakeReplyWriter,
    FakeStore,
    FakeTranscriber,
)

BIZ = "biz_001"
OWNER = "+919800000000"
CUSTOMER = "+919811111111"
OTHER_CUSTOMER = "+919822222222"
T0 = datetime(2026, 11, 25, 10, 0)

MARK_PAID = Decision(
    action=Action.MARK_PAID,
    invoice_id="INV-2234",
    amount=15000,
    requires_approval=True,
    rule_applied="exact_match_close",
    reason="15000 == balance 15000",
)
MARK_PARTIAL = Decision(
    action=Action.MARK_PARTIAL,
    invoice_id="INV-2234",
    amount=10000,
    requires_approval=True,
    rule_applied="partial_payment_hold",
    reason="10000 < balance 15000",
)
ASK = Decision(
    action=Action.ASK_CLARIFICATION,
    invoice_id=None,
    amount=8000,
    requires_approval=False,
    rule_applied="low_confidence_ask",
    reason="top-2 within margin",
)


class Clock:
    def __init__(self, now: datetime):
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class World:
    def __init__(
        self,
        decision: Decision,
        payment: ExtractedPayment | None = None,
        scores: dict[str, float] | None = None,
        confident: bool = True,
        transcript: str = "",
    ):
        self.store = FakeStore()
        self.store.save_rules(BusinessRules(business_id=BIZ, owner_phone=OWNER, approval_timeout_minutes=60))
        self.store.upsert_invoices(
            BIZ,
            [
                Invoice(
                    invoice_id="INV-2234",
                    customer_name="Rajesh Traders",
                    customer_phone=CUSTOMER,
                    amount_due=15000,
                    due_date=date(2026, 11, 20),
                    credit_term_days=30,
                ),
                Invoice(
                    invoice_id="INV-2235",
                    customer_name="Rajesh Textiles",
                    amount_due=8000,
                    due_date=date(2026, 11, 22),
                    credit_term_days=30,
                ),
            ],
        )
        self.payment = payment or ExtractedPayment(amount=15000, invoice_ref="2234", language=Language.HINDI)
        self.extractor = FakeExtractor(self.payment)
        self.messenger = FakeMessenger()
        self.clock = Clock(T0)
        self.pipeline = self.make_pipeline(decision, scores or {"INV-2234": 0.93}, confident, transcript)

    def make_pipeline(self, decision, scores=None, confident=True, transcript=""):
        return Pipeline(
            store=self.store,
            extractor=self.extractor,
            transcriber=FakeTranscriber(transcript),
            matcher=FakeMatcher(scores or {"INV-2234": 0.93}, confident),
            decider=FakeDecisionEngine(decision),
            replies=FakeReplyWriter(),
            messenger=self.messenger,
            clock=self.clock,
        )

    def customer_says(self, text="maine 15000 bhej diya for invoice 2234", sender=CUSTOMER, input_type=InputType.TEXT):
        self.pipeline.handle_customer_message(
            InboundMessage(business_id=BIZ, sender_phone=sender, input_type=input_type, text=text, received_at=T0)
        )

    def invoice(self, invoice_id="INV-2234") -> Invoice:
        return self.store.get_invoice(BIZ, invoice_id)

    def approval_requests(self) -> list[dict]:
        return [m for m in self.messenger.sent if m["kind"] == "approval"]

    def texts_to(self, phone) -> list[str]:
        return [m["body"] for m in self.messenger.sent if m["kind"] == "text" and m["to"] == phone]

    def only_approval_id(self) -> str:
        [request] = self.approval_requests()
        return request["approval_id"]

    def status(self, approval_id) -> ApprovalStatus:
        return self.store.get_approval(approval_id).status

    def steps(self) -> list[str]:
        return [r.step for r in self.store.logs(BIZ)]


def assert_untouched(world: World):
    inv = world.invoice()
    assert inv.amount_paid == 0
    assert inv.status == InvoiceStatus.OPEN


def test_case1_hindi_text_waits_for_owner_then_confirms_in_hindi():
    w = World(MARK_PAID)

    w.customer_says()

    assert_untouched(w)
    [request] = w.approval_requests()
    assert request["to"] == OWNER
    assert w.texts_to(CUSTOMER) == ["[hi] checking"]

    w.pipeline.handle_owner_reply(OWNER, request["approval_id"], ApprovalStatus.APPROVED)

    assert w.invoice().status == InvoiceStatus.PAID
    assert w.invoice().amount_paid == 15000
    assert w.texts_to(CUSTOMER) == ["[hi] checking", "[hi] mark_paid"]
    assert w.status(request["approval_id"]) == ApprovalStatus.APPROVED


def test_case2_voice_note_is_transcribed_before_extraction():
    transcript = "bhai 15000 transfer kar diya invoice 2234 ke liye"
    w = World(
        MARK_PAID,
        payment=ExtractedPayment(amount=15000, invoice_ref="2234", language=Language.HINGLISH),
        transcript=transcript,
    )

    w.pipeline.handle_customer_message(
        InboundMessage(
            business_id=BIZ,
            sender_phone=CUSTOMER,
            input_type=InputType.VOICE,
            media_url="https://media/1",
            media_content_type="audio/ogg",
            received_at=T0,
        )
    )

    assert w.extractor.calls == [transcript]
    assert w.texts_to(CUSTOMER) == ["[hinglish] checking"]
    assert len(w.approval_requests()) == 1
    assert_untouched(w)
    transcribe_log = next(r for r in w.store.logs(BIZ) if r.step == "transcribe")
    assert transcribe_log.input_type == InputType.VOICE
    assert transcribe_log.extracted_fields == {"transcript": transcript}


def test_case3_upi_reference_message_is_matched_and_routed_to_owner():
    w = World(MARK_PAID, payment=ExtractedPayment(amount=15000, upi_ref="412345678901", language=Language.ENGLISH))

    w.customer_says("UPI ref 412345678901", input_type=InputType.UPI_REF)

    assert w.texts_to(CUSTOMER) == ["[en] checking"]
    match_log = next(r for r in w.store.logs(BIZ) if r.step == "match")
    assert match_log.input_type == InputType.UPI_REF
    assert match_log.match_candidate == "INV-2234"
    assert match_log.match_confidence == 0.93
    assert_untouched(w)


def test_case3_statement_row_goes_to_owner_without_customer_reply():
    w = World(MARK_PAID)
    row = ExtractedPayment(amount=15000, upi_ref="412345678901", payer_name="RAJESH TRADERS")

    w.pipeline.handle_statement(BIZ, [row])

    assert w.texts_to(CUSTOMER) == []
    assert_untouched(w)
    approval_id = w.only_approval_id()
    assert {r.input_type for r in w.store.logs(BIZ)} == {InputType.STATEMENT_ROW}

    w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.APPROVED)

    assert w.invoice().status == InvoiceStatus.PAID
    assert w.texts_to(CUSTOMER) == []
    assert [m["to"] for m in w.messenger.sent] == [OWNER]
    logs = w.store.logs(BIZ)
    assert [r.step for r in logs] == ["extract", "match", "decide", "approval_requested", "payment_applied"]
    assert all(r.final_message_sent is None for r in logs)
    applied = logs[-1]
    assert (applied.match_candidate, applied.match_confidence) == ("INV-2234", 0.93)
    assert (applied.rule_applied, applied.decision) == ("exact_match_close", Action.MARK_PAID)
    assert (applied.approval_status, applied.approver) == (ApprovalStatus.APPROVED, OWNER)
    assert applied.extracted_fields["upi_ref"] == "412345678901"


class RecordingDecider(FakeDecisionEngine):
    def __init__(self, decision: Decision):
        super().__init__(decision)
        self.payments: list[ExtractedPayment] = []

    def decide(self, payment, match, invoice, rules, today) -> Decision:
        self.payments.append(payment)
        return super().decide(payment, match, invoice, rules, today)


BANK_ROW = ExtractedPayment(
    amount=15000, upi_ref="412345678901", payer_name="RAJESH TRADERS", raw_text="UPI/412345678901/RAJESH TRADERS"
)


def upi_world(customer_payment: ExtractedPayment) -> tuple[World, RecordingDecider]:
    w = World(MARK_PAID, payment=customer_payment)
    w.pipeline.decider = decider = RecordingDecider(MARK_PAID)
    return w, decider


def customer_extract(w: World) -> dict:
    """The customer's own extract record; a supersede (WB-23) may add a second one for the merged payment."""
    return next(r for r in w.store.logs(BIZ) if r.step == "extract" and r.customer_id == CUSTOMER).extracted_fields


def test_demo_case3_english_upi_ref_is_matched_against_statement_csv_row():
    w, decider = upi_world(ExtractedPayment(upi_ref="412345678901", language=Language.ENGLISH))
    w.pipeline.handle_statement(BIZ, [BANK_ROW])

    w.customer_says("Paid via UPI ref 412345678901", input_type=InputType.UPI_REF)

    used = decider.payments[-1]
    assert (used.amount, used.payer_name, used.upi_ref) == (15000, "RAJESH TRADERS", "412345678901")
    assert w.texts_to(CUSTOMER) == ["[en] checking"]
    credit = customer_extract(w)["statement_credit"]
    assert credit["amount"] == 15000
    assert credit["row"]["raw_text"] == "UPI/412345678901/RAJESH TRADERS"
    assert_untouched(w)


def test_upi_ref_amount_conflicting_with_statement_keeps_customer_amount_and_passes_bank_amount_to_rules():
    w, decider = upi_world(
        ExtractedPayment(amount=10000, upi_ref="412345678901", payer_name="Rajesh T", language=Language.ENGLISH)
    )
    w.pipeline.handle_statement(BIZ, [BANK_ROW])

    w.customer_says("Paid 10000 via UPI ref 412345678901", input_type=InputType.UPI_REF)

    used = decider.payments[-1]
    assert (used.amount, used.statement_amount, used.payer_name) == (10000, 15000, "Rajesh T")
    fields = customer_extract(w)
    assert (fields["amount"], fields["statement_amount"]) == (10000, 15000)
    assert fields["statement_credit"]["amount"] == 15000
    assert "10000" in fields["statement_mismatch"] and "15000" in fields["statement_mismatch"]
    assert_untouched(w)


def test_upi_ref_without_customer_amount_takes_the_bank_amount():
    w, decider = upi_world(ExtractedPayment(upi_ref="412345678901", language=Language.ENGLISH))
    w.pipeline.handle_statement(BIZ, [BANK_ROW])

    w.customer_says("UPI ref 412345678901", input_type=InputType.UPI_REF)

    used = decider.payments[-1]
    assert (used.amount, used.statement_amount) == (15000, 15000)


def test_upi_ref_missing_from_statements_proceeds_with_customer_values():
    w, decider = upi_world(ExtractedPayment(amount=15000, upi_ref="999999999999", language=Language.ENGLISH))
    w.pipeline.handle_statement(BIZ, [BANK_ROW])

    w.customer_says("UPI ref 999999999999", input_type=InputType.UPI_REF)

    assert (decider.payments[-1].amount, decider.payments[-1].statement_amount) == (15000, None)
    fields = customer_extract(w)
    assert fields["statement_credit"] is None
    assert "statement_mismatch" not in fields


# --- one bank credit, one approval ---------------------------------------------------------------------------------


def pending_ids(w: World) -> list[str]:
    return [a.approval_id for a in w.store.pending_approvals(BIZ)]


def test_every_approval_carries_the_payment_ref():
    w = World(MARK_PAID, payment=ExtractedPayment(amount=15000, upi_ref="412345678901", language=Language.ENGLISH))
    w.customer_says("UPI ref 412345678901", input_type=InputType.UPI_REF)
    w.pipeline.handle_statement(BIZ, [ExtractedPayment(amount=8000, upi_ref="555555555555")])

    refs = [w.store.get_approval(a).payment_ref for a in pending_ids(w)]

    assert refs == ["412345678901", "555555555555"]


def test_approval_without_upi_ref_has_no_payment_ref():
    w = World(MARK_PAID)
    w.customer_says()

    assert w.store.get_approval(w.only_approval_id()).payment_ref is None


def test_customer_ref_for_a_credit_already_pending_for_them_creates_no_second_approval():
    w = World(MARK_PAID, payment=ExtractedPayment(upi_ref="412345678901", language=Language.ENGLISH))
    w.pipeline.handle_statement(BIZ, [BANK_ROW])
    w.customer_says("UPI ref 412345678901", input_type=InputType.UPI_REF)
    [customer_approval] = pending_ids(w)

    w.customer_says("UPI ref 412345678901", input_type=InputType.UPI_REF)

    assert pending_ids(w) == [customer_approval]
    assert len(w.approval_requests()) == 2
    assert w.texts_to(CUSTOMER) == ["[en] checking", "[en] checking"]
    duplicate = next(r for r in w.store.logs(BIZ) if r.step == "duplicate_payment_ref")
    assert duplicate.customer_id == CUSTOMER
    assert duplicate.approval_status == ApprovalStatus.PENDING
    assert duplicate.extracted_fields["existing_approval_id"] == customer_approval
    assert w.steps().count("approval_requested") == 2


def test_statement_reupload_creates_no_second_approval():
    w = World(MARK_PAID)
    w.pipeline.handle_statement(BIZ, [BANK_ROW])
    [first] = pending_ids(w)

    w.pipeline.handle_statement(BIZ, [BANK_ROW])

    assert pending_ids(w) == [first]
    assert len(w.approval_requests()) == 1
    assert w.steps()[-1] == "duplicate_payment_ref"


def test_same_ref_from_another_business_is_not_a_duplicate():
    w = World(MARK_PAID)
    w.store.save_rules(BusinessRules(business_id="biz_002", owner_phone="+919899999999"))
    w.pipeline.handle_statement("biz_002", [BANK_ROW])

    w.pipeline.handle_statement(BIZ, [BANK_ROW])

    assert len(pending_ids(w)) == 1
    assert "duplicate_payment_ref" not in w.steps()


def test_double_pay_from_statement_row_and_customer_ref_applies_the_credit_once():
    """PR #19 review: statement row approval + customer UPI-ref approval, owner approves both."""
    w = World(MARK_PAID, payment=ExtractedPayment(upi_ref="412345678901", language=Language.ENGLISH))
    w.store.upsert_invoices(
        BIZ,
        [
            Invoice(
                invoice_id="INV-2236",
                customer_name="Rajesh Traders",
                customer_phone=CUSTOMER,
                amount_due=15000,
                due_date=date(2026, 11, 24),
                credit_term_days=30,
            )
        ],
    )
    w.pipeline.handle_statement(BIZ, [BANK_ROW])
    [statement_approval] = pending_ids(w)
    w.pipeline.handle_owner_reply(OWNER, statement_approval, ApprovalStatus.APPROVED)
    w.pipeline.decider = FakeDecisionEngine(MARK_PAID.model_copy(update={"invoice_id": "INV-2236"}))
    w.customer_says("UPI ref 412345678901", input_type=InputType.UPI_REF)
    [customer_approval] = pending_ids(w)

    w.pipeline.handle_owner_reply(OWNER, customer_approval, ApprovalStatus.APPROVED)

    assert w.invoice("INV-2234").amount_paid == 15000
    assert w.invoice("INV-2236").amount_paid == 0
    # The owner's Approve resolved first; the claim then failed, so the approval is APPROVED without money.
    approved = w.store.get_approval(customer_approval)
    assert (approved.status, approved.approver) == (ApprovalStatus.APPROVED, OWNER)
    refused = w.store.logs(BIZ)[-1]
    assert (refused.step, refused.approval_status, refused.approver) == (
        "payment_ref_already_applied",
        ApprovalStatus.APPROVED,
        OWNER,
    )
    assert refused.extracted_fields["applied"] is False
    assert "payment_applied" not in [r.step for r in w.store.logs(BIZ) if r.customer_id == CUSTOMER]
    [notice] = w.texts_to(OWNER)
    assert "412345678901" in notice and customer_approval in notice and "\n" not in notice
    assert w.texts_to(CUSTOMER) == ["[en] checking"]


class RejectLandsFirstStore(FakeStore):
    """The owner's Reject (another worker) resolves the approval just before our Approve's resolve_approval."""

    def resolve_approval(self, approval_id, status, approver) -> bool:
        if status == ApprovalStatus.APPROVED:
            super().resolve_approval(approval_id, ApprovalStatus.REJECTED, OWNER)
        return super().resolve_approval(approval_id, status, approver)


def test_approve_that_loses_to_a_reject_leaves_no_stranded_claim():
    w = World(MARK_PAID)
    racy = RejectLandsFirstStore()
    racy.rules, racy.invoices = w.store.rules, w.store.invoices
    w.store = racy
    w.pipeline = w.make_pipeline(MARK_PAID)
    w.pipeline.handle_statement(BIZ, [BANK_ROW])
    approval_id = w.only_approval_id()

    w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.APPROVED)

    assert w.status(approval_id) == ApprovalStatus.REJECTED
    assert racy.claims == {}
    assert_untouched(w)
    assert w.steps()[-1] == "approval_not_pending"


def test_approved_ref_claims_the_credit_for_that_approval():
    w = World(MARK_PAID)
    w.pipeline.handle_statement(BIZ, [BANK_ROW])
    approval_id = w.only_approval_id()

    w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.APPROVED)

    assert w.store.claim_payment_ref(BIZ, "412345678901", "apr_other") is False
    assert w.invoice().amount_paid == 15000


def test_approving_a_decision_that_moves_no_money_does_not_claim_the_credit():
    flag = Decision(
        action=Action.FLAG_MISMATCH,
        invoice_id="INV-2234",
        amount=15000,
        requires_approval=True,
        rule_applied="statement_amount_conflict",
        reason="customer 10000, bank 15000",
    )
    w = World(flag)
    w.pipeline.handle_statement(BIZ, [BANK_ROW])

    w.pipeline.handle_owner_reply(OWNER, w.only_approval_id(), ApprovalStatus.APPROVED)

    assert w.store.claim_payment_ref(BIZ, "412345678901", "apr_other") is True
    assert_untouched(w)


def test_rejected_or_timed_out_approval_does_not_claim_the_credit():
    w = World(MARK_PAID)
    w.pipeline.handle_statement(BIZ, [BANK_ROW])
    w.pipeline.handle_owner_reply(OWNER, w.only_approval_id(), ApprovalStatus.REJECTED)
    w.pipeline.handle_statement(BIZ, [BANK_ROW])
    [second] = pending_ids(w)
    w.clock.now = T0 + timedelta(minutes=61)
    w.pipeline.handle_owner_reply(OWNER, second, ApprovalStatus.APPROVED)
    w.clock.now = T0
    w.pipeline.handle_statement(BIZ, [BANK_ROW])
    [third] = pending_ids(w)

    w.pipeline.handle_owner_reply(OWNER, third, ApprovalStatus.APPROVED)

    assert w.status(third) == ApprovalStatus.APPROVED
    assert w.invoice().amount_paid == 15000


# --- a duplicate with different evidence supersedes the pending approval (WB-23) ------------------------------------


def superseding_world() -> World:
    """Real rules and replies: the merged payment reaches the owner as statement_amount_conflict with both amounts."""
    w = World(MARK_PAID, payment=ExtractedPayment(amount=10000, upi_ref="412345678901", language=Language.ENGLISH))
    w.pipeline.decider = RuleEngine()
    w.pipeline.replies = Replies()
    return w


def customer_pays_10000_by_ref(w: World):
    w.customer_says("Paid 10000 via UPI ref 412345678901", input_type=InputType.UPI_REF)


def assert_superseded_into_one_conflict_approval(w: World):
    [first_request, second_request] = w.approval_requests()
    old_id, new_id = first_request["approval_id"], second_request["approval_id"]
    assert pending_ids(w) == [new_id]

    old = w.store.get_approval(old_id)
    assert (old.status, old.approver) == (ApprovalStatus.REJECTED, "system")
    new = w.store.get_approval(new_id)
    assert (new.decision.action, new.decision.rule_applied) == (Action.FLAG_MISMATCH, "statement_amount_conflict")
    assert (new.payment_ref, new.customer_phone) == ("412345678901", CUSTOMER)
    assert (new.extracted_fields["amount"], new.extracted_fields["statement_amount"]) == (10000, 15000)
    assert "Bank statement: ₹15,000 (verified)" in second_request["body"]
    assert "Customer said ₹10,000" in second_request["body"]

    superseded = next(r for r in w.store.logs(BIZ) if r.step == "approval_superseded")
    assert superseded.extracted_fields["superseded_approval_id"] == old_id
    assert superseded.extracted_fields["approval_id"] == new_id
    [notice] = w.texts_to(OWNER)
    assert old_id in notice and new_id in notice and "\n" not in notice
    assert "10,000" in notice and "15,000" in notice
    assert "duplicate_payment_ref" not in w.steps()

    for approval_id in (old_id, new_id):
        w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.APPROVED)
    assert w.invoice().amount_paid <= 15000
    assert "payment_applied" not in w.steps()  # a flagged conflict moves no money even when approved


def test_customer_10000_then_statement_15000_supersedes_into_one_conflict_approval():
    w = superseding_world()
    customer_pays_10000_by_ref(w)
    assert w.store.get_approval(w.only_approval_id()).decision.rule_applied == "partial_payment_hold"

    w.pipeline.handle_statement(BIZ, [BANK_ROW])

    assert_superseded_into_one_conflict_approval(w)
    assert w.texts_to(CUSTOMER)[0] == w.pipeline.replies.pending_acknowledgement(Language.ENGLISH, w.invoice())


def test_statement_15000_then_customer_10000_supersedes_into_one_conflict_approval():
    w = superseding_world()
    w.pipeline.handle_statement(BIZ, [BANK_ROW])
    assert w.store.get_approval(w.only_approval_id()).decision.rule_applied == "exact_match_close"

    customer_pays_10000_by_ref(w)

    assert_superseded_into_one_conflict_approval(w)
    assert w.texts_to(CUSTOMER)[0] == w.pipeline.replies.pending_acknowledgement(Language.ENGLISH, w.invoice())


def test_statement_reupload_after_supersede_does_not_supersede_again():
    w = superseding_world()
    customer_pays_10000_by_ref(w)
    w.pipeline.handle_statement(BIZ, [BANK_ROW])
    [merged] = pending_ids(w)

    w.pipeline.handle_statement(BIZ, [BANK_ROW])
    customer_pays_10000_by_ref(w)

    assert pending_ids(w) == [merged]
    assert len(w.approval_requests()) == 2
    assert w.steps().count("approval_superseded") == 1
    assert w.steps().count("duplicate_payment_ref") == 2


def test_customer_amount_then_matching_statement_supersedes_and_approve_all_applies_once():
    w = superseding_world()
    w.extractor.result = ExtractedPayment(amount=15000, upi_ref="412345678901", language=Language.ENGLISH)
    w.customer_says("Paid 15000 via UPI ref 412345678901", input_type=InputType.UPI_REF)

    w.pipeline.handle_statement(BIZ, [BANK_ROW])

    [old_id, new_id] = [r["approval_id"] for r in w.approval_requests()]
    assert pending_ids(w) == [new_id]
    assert w.store.get_approval(new_id).decision.rule_applied == "exact_match_close"
    assert "Bank statement: ₹15,000 (verified)" in w.approval_requests()[1]["body"]
    for approval_id in (old_id, new_id, new_id):
        w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.APPROVED)
    assert w.invoice().amount_paid == 15000


class InvoiceRefMatcher:
    """Matches only on the invoice ref, like SieMatcher's exact path: a bare statement row matches no invoice."""

    def match(self, payment, open_invoices, rules) -> MatchResult:
        ref = (payment.invoice_ref or "").casefold()
        hits = [
            MatchCandidate(invoice_id=i.invoice_id, score=1.0) for i in open_invoices if i.invoice_id.casefold() == ref
        ]
        return MatchResult(best=hits[0] if hits else None, candidates=hits, confident=bool(hits))


def sqlite_world(tmp_path) -> World:
    """Real SqliteStore, RuleEngine and Replies; the customer's message names INV-2234, the bank row names nothing."""
    w = World(
        MARK_PAID,
        payment=ExtractedPayment(
            amount=15000, upi_ref="412345678901", invoice_ref="INV-2234", language=Language.ENGLISH
        ),
    )
    store = SqliteStore(str(tmp_path / "wb.db"))
    store.save_rules(w.store.get_rules(BIZ))
    store.upsert_invoices(BIZ, w.store.open_invoices(BIZ))
    w.store = store
    w.pipeline = w.make_pipeline(MARK_PAID)
    w.pipeline.matcher = InvoiceRefMatcher()
    w.pipeline.decider = RuleEngine()
    w.pipeline.replies = Replies()
    return w


def test_unmatched_statement_row_supersedes_a_pending_customer_approval_for_its_ref(tmp_path):
    """PR #24 review d2: customer ₹15,000 ref R, then a ₹10,000 bank row for R that matches no invoice."""
    w = sqlite_world(tmp_path)
    w.customer_says("Paid 15000 for INV-2234 via UPI ref 412345678901", input_type=InputType.UPI_REF)
    [customer_approval] = pending_ids(w)
    assert w.store.get_approval(customer_approval).decision.rule_applied == "exact_match_close"

    w.pipeline.handle_statement(BIZ, [BANK_ROW.model_copy(update={"amount": 10000})])

    [merged] = pending_ids(w)
    assert merged != customer_approval
    assert w.status(customer_approval) == ApprovalStatus.REJECTED
    new = w.store.get_approval(merged)
    assert new.decision.rule_applied == "statement_amount_conflict"
    assert (new.extracted_fields["amount"], new.extracted_fields["statement_amount"]) == (15000, 10000)
    [notice] = w.texts_to(OWNER)
    assert "customer said ₹15,000, bank statement shows ₹10,000." in notice

    for approval_id in (customer_approval, merged, merged):
        w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.APPROVED)
    assert w.invoice().amount_paid <= 10000


def test_approve_never_applies_more_than_the_bank_credit_for_its_ref(tmp_path):
    """Defence in depth: a decision for ₹15,000 whose ref has a ₹10,000 bank credit is refused, not applied."""
    w = sqlite_world(tmp_path)
    w.pipeline.handle_statement(BIZ, [BANK_ROW.model_copy(update={"amount": 10000})])
    w.pipeline.decider = FakeDecisionEngine(MARK_PAID)  # ignores statement_amount, as a buggy rule might
    w.customer_says("Paid 15000 for INV-2234 via UPI ref 412345678901", input_type=InputType.UPI_REF)
    approval_id = w.only_approval_id()

    w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.APPROVED)

    assert_untouched(w)
    refused = w.store.logs(BIZ)[-1]
    assert (refused.step, refused.approval_status, refused.approver) == (
        "amount_exceeds_bank_credit",
        ApprovalStatus.APPROVED,
        OWNER,
    )
    assert refused.extracted_fields["applied"] is False
    assert refused.extracted_fields["decision_amount"] == 15000
    assert refused.extracted_fields["bank_credit_amount"] == 10000
    [notice] = w.texts_to(OWNER)
    assert approval_id in notice and "₹15,000" in notice and "₹10,000" in notice and "\n" not in notice
    # Nothing moved, so the credit is still free for a correct approval.
    assert w.store.claim_payment_ref(BIZ, "412345678901", "apr_other") is True


# --- the customer who sent the ref gets the confirmation (WB-26) ---------------------------------------------------


def customer_ref_world(tmp_path) -> World:
    """Real SqliteStore, RuleEngine and Replies; the bank row matches INV-2234 so it opens an approval on its own."""
    w = sqlite_world(tmp_path)
    w.pipeline.matcher = FakeMatcher({"INV-2234": 0.93}, confident=True)
    w.extractor.result = ExtractedPayment(amount=15000, upi_ref="412345678901", language=Language.HINDI)
    return w


def test_statement_then_customer_ref_with_same_amount_moves_the_approval_to_the_customer(tmp_path):
    w = customer_ref_world(tmp_path)
    w.pipeline.handle_statement(BIZ, [BANK_ROW])
    [statement_approval] = pending_ids(w)
    assert w.store.get_approval(statement_approval).customer_phone is None

    w.customer_says("maine UPI ref 412345678901 se 15000 bheje", input_type=InputType.UPI_REF)

    [pending] = pending_ids(w)
    assert pending != statement_approval
    old = w.store.get_approval(statement_approval)
    assert (old.status, old.approver) == (ApprovalStatus.REJECTED, "system")
    new = w.store.get_approval(pending)
    assert (new.customer_phone, new.language, new.payment_ref) == (CUSTOMER, Language.HINDI, "412345678901")
    assert (new.decision.action, new.decision.rule_applied) == (Action.MARK_PAID, "exact_match_close")
    superseded = next(r for r in w.store.logs(BIZ) if r.step == "approval_superseded")
    assert superseded.extracted_fields["reason"] == "customer_identified"
    assert superseded.extracted_fields["superseded_approval_id"] == statement_approval
    assert superseded.extracted_fields["approval_id"] == pending
    assert [r["approval_id"] for r in w.approval_requests()] == [statement_approval, pending]
    assert w.texts_to(OWNER) == []
    assert "duplicate_payment_ref" not in w.steps()
    assert_untouched(w)


def test_approving_the_customer_identified_approval_pays_once_and_confirms_in_their_language(tmp_path):
    w = customer_ref_world(tmp_path)
    w.pipeline.handle_statement(BIZ, [BANK_ROW])
    [statement_approval] = pending_ids(w)
    w.customer_says("maine UPI ref 412345678901 se 15000 bheje", input_type=InputType.UPI_REF)
    [pending] = pending_ids(w)

    for approval_id in (statement_approval, pending, pending):
        w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.APPROVED)

    assert w.invoice().status == InvoiceStatus.PAID
    assert w.invoice().amount_paid == 15000
    assert w.steps().count("payment_applied") == 1
    [acknowledgement, confirmation] = w.texts_to(CUSTOMER)
    assert detect_language(acknowledgement) == detect_language(confirmation) == Language.HINDI
    assert "INV-2234" in confirmation and "₹15,000" in confirmation


def test_customer_ref_for_an_approval_already_carrying_their_phone_is_a_plain_duplicate(tmp_path):
    w = customer_ref_world(tmp_path)
    w.pipeline.handle_statement(BIZ, [BANK_ROW])
    w.customer_says("maine UPI ref 412345678901 se 15000 bheje", input_type=InputType.UPI_REF)
    [pending] = pending_ids(w)

    w.customer_says("maine UPI ref 412345678901 se 15000 bheje", input_type=InputType.UPI_REF)

    assert pending_ids(w) == [pending]
    assert w.steps().count("approval_superseded") == 1
    assert w.steps()[-2] == "duplicate_payment_ref"
    assert w.store.claim_payment_ref(BIZ, "412345678901", "apr_other") is True


# --- the stored bank credit is the evidence on re-upload (WB-34) ---------------------------------------------------


def test_statement_reupload_with_another_amount_for_a_stored_ref_keeps_the_approval_and_logs_the_conflict(tmp_path):
    w = customer_ref_world(tmp_path)
    w.pipeline.handle_statement(BIZ, [BANK_ROW.model_copy(update={"amount": 4000})])
    [original] = pending_ids(w)
    assert w.store.get_approval(original).decision.rule_applied == "partial_payment_hold"

    w.pipeline.handle_statement(BIZ, [BANK_ROW])

    assert pending_ids(w) == [original]
    assert len(w.approval_requests()) == 1
    assert w.texts_to(OWNER) == []
    assert "approval_superseded" not in w.steps()
    conflict = w.store.logs(BIZ)[-1]
    assert (conflict.step, conflict.input_type) == ("statement_credit_conflict", InputType.STATEMENT_ROW)
    fields = conflict.extracted_fields
    assert (fields["stored_amount"], fields["uploaded_amount"]) == (4000, 15000)
    assert fields["row"]["upi_ref"] == "412345678901"
    assert fields["row"]["amount"] == 15000


def test_conflicting_reupload_after_the_approval_ended_creates_no_new_approval(tmp_path):
    w = customer_ref_world(tmp_path)
    w.pipeline.handle_statement(BIZ, [BANK_ROW.model_copy(update={"amount": 4000})])
    w.pipeline.handle_owner_reply(OWNER, w.only_approval_id(), ApprovalStatus.REJECTED)

    w.pipeline.handle_statement(BIZ, [BANK_ROW])

    assert pending_ids(w) == []
    assert len(w.approval_requests()) == 1
    assert w.steps()[-1] == "statement_credit_conflict"


def test_two_rows_for_one_ref_in_one_upload_use_the_first_as_the_evidence(tmp_path):
    w = customer_ref_world(tmp_path)

    w.pipeline.handle_statement(BIZ, [BANK_ROW.model_copy(update={"amount": 4000}), BANK_ROW])

    [approval] = w.store.pending_approvals(BIZ)
    assert approval.decision.amount == 4000
    assert len(w.approval_requests()) == 1
    assert w.steps()[-1] == "statement_credit_conflict"


def test_reupload_row_with_the_stored_amount_is_decided_on_the_stored_record(tmp_path):
    w = customer_ref_world(tmp_path)
    w.pipeline.handle_statement(BIZ, [BANK_ROW])
    [original] = pending_ids(w)

    w.pipeline.handle_statement(BIZ, [BANK_ROW.model_copy(update={"payer_name": "R TRADERS", "raw_text": "edited"})])

    assert pending_ids(w) == [original]
    assert w.steps()[-1] == "duplicate_payment_ref"
    extract = [r for r in w.store.logs(BIZ) if r.step == "extract"][-1]
    assert (extract.extracted_fields["payer_name"], extract.extracted_fields["raw_text"]) == (
        "RAJESH TRADERS",
        "UPI/412345678901/RAJESH TRADERS",
    )


# --- approve re-checks the invoice; unsent prompts are not approvable; reasons in the log (WB-29) ------------------


def approve_every_request(w: World) -> None:
    for request in w.approval_requests():
        w.pipeline.handle_owner_reply(OWNER, request["approval_id"], ApprovalStatus.APPROVED)


def customer_pays(w: World, amount: float, upi_ref: str | None = None) -> None:
    w.extractor.result = ExtractedPayment(
        amount=amount, invoice_ref="INV-2234", upi_ref=upi_ref, language=Language.ENGLISH
    )
    w.customer_says(f"Paid {amount} for INV-2234" + (f" via UPI ref {upi_ref}" if upi_ref else ""))


def test_same_text_sent_twice_without_ref_pays_the_invoice_once(tmp_path):
    w = sqlite_world(tmp_path)
    customer_pays(w, 15000)
    [first] = pending_ids(w)

    customer_pays(w, 15000)

    assert pending_ids(w) == [first]
    assert len(w.approval_requests()) == 1
    duplicate = w.store.logs(BIZ)[-2]
    assert (duplicate.step, duplicate.approval_status) == ("duplicate_request", ApprovalStatus.PENDING)
    assert duplicate.extracted_fields["existing_approval_id"] == first
    assert w.texts_to(CUSTOMER)[-1] == w.pipeline.replies.pending_acknowledgement(Language.ENGLISH, w.invoice())
    approve_every_request(w)
    assert w.invoice().amount_paid == 15000


def test_same_amount_for_another_invoice_is_not_a_duplicate(tmp_path):
    w = sqlite_world(tmp_path)
    w.store.upsert_invoices(
        BIZ,
        [
            Invoice(
                invoice_id="INV-2236",
                customer_name="Rajesh Traders",
                customer_phone=CUSTOMER,
                amount_due=15000,
                due_date=date(2026, 11, 24),
                credit_term_days=30,
            )
        ],
    )
    customer_pays(w, 15000)
    w.extractor.result = ExtractedPayment(amount=15000, invoice_ref="INV-2236", language=Language.ENGLISH)

    w.customer_says("Paid 15000 for INV-2236")

    assert len(pending_ids(w)) == 2
    assert "duplicate_request" not in w.steps()


def test_two_refs_for_one_invoice_both_approved_pay_it_once_and_tell_the_owner(tmp_path):
    w = sqlite_world(tmp_path)
    customer_pays(w, 15000, upi_ref="412345678901")
    customer_pays(w, 15000, upi_ref="499999999999")
    [first, second] = pending_ids(w)

    approve_every_request(w)

    assert w.invoice().amount_paid == 15000
    assert w.invoice().status == InvoiceStatus.PAID
    stale = w.store.logs(BIZ)[-1]
    assert (stale.step, stale.approval_status, stale.approver) == ("stale_decision", ApprovalStatus.APPROVED, OWNER)
    numbers = stale.extracted_fields
    assert numbers["applied"] is False
    assert (numbers["decision_action"], numbers["decision_amount"]) == (Action.MARK_PAID, 15000)
    assert (numbers["invoice_balance"], numbers["invoice_status"]) == (0, InvoiceStatus.PAID)
    [notice] = w.texts_to(OWNER)
    assert second in notice and "INV-2234" in notice and "₹15,000" in notice and "₹0" in notice
    assert "\n" not in notice
    # The stale approval took no claim, so its credit is still free.
    assert w.store.claim_payment_ref(BIZ, "499999999999", "apr_other") is True
    assert w.steps().count("payment_applied") == 1
    assert len(w.texts_to(CUSTOMER)) == 3  # two acknowledgements and one confirmation


def test_partial_approval_after_invoice_amount_lowered_to_it_applies_nothing(tmp_path):
    w = sqlite_world(tmp_path)
    customer_pays(w, 10000)
    approval_id = w.only_approval_id()
    assert w.store.get_approval(approval_id).decision.rule_applied == "partial_payment_hold"
    w.store.upsert_invoices(BIZ, [w.invoice().model_copy(update={"amount_due": 10000})])

    w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.APPROVED)

    assert (w.invoice().amount_paid, w.invoice().status) == (0, InvoiceStatus.OPEN)
    stale = w.store.logs(BIZ)[-1]
    assert stale.step == "stale_decision"
    assert (stale.extracted_fields["decision_amount"], stale.extracted_fields["invoice_balance"]) == (10000, 10000)
    [notice] = w.texts_to(OWNER)
    assert approval_id in notice and "₹10,000" in notice


def test_partial_approval_on_unchanged_invoice_is_applied(tmp_path):
    w = sqlite_world(tmp_path)
    customer_pays(w, 10000)

    w.pipeline.handle_owner_reply(OWNER, w.only_approval_id(), ApprovalStatus.APPROVED)

    assert (w.invoice().amount_paid, w.invoice().status) == (10000, InvoiceStatus.PARTIAL)
    assert "stale_decision" not in w.steps()


class PromptFailingMessenger(FakeMessenger):
    def __init__(self, failures: int):
        super().__init__()
        self.failures = failures

    def send_approval_request(self, to, approval_id, body):
        if self.failures:
            self.failures -= 1
            raise RuntimeError("twilio 503")
        return super().send_approval_request(to, approval_id, body)


def test_owner_prompt_that_cannot_be_sent_leaves_nothing_to_approve(tmp_path):
    w = sqlite_world(tmp_path)
    w.messenger = w.pipeline.messenger = PromptFailingMessenger(failures=1)

    customer_pays(w, 15000)

    assert w.store.pending_approvals(BIZ) == []
    failed = w.store.logs(BIZ)[-2]
    assert (failed.step, failed.approval_status, failed.approver) == (
        "approval_prompt_failed",
        ApprovalStatus.REJECTED,
        "system",
    )
    assert failed.extracted_fields["error"] == "RuntimeError: twilio 503"
    approval = w.store.get_approval(failed.extracted_fields["approval_id"])
    assert (approval.status, approval.approver) == (ApprovalStatus.REJECTED, "system")
    assert "approval_requested" not in w.steps()
    w.pipeline.handle_owner_reply(OWNER, approval.approval_id, ApprovalStatus.APPROVED)
    assert_untouched(w)


def test_statement_row_whose_prompt_fails_does_not_stop_the_next_rows(tmp_path):
    w = sqlite_world(tmp_path)
    w.pipeline.matcher = FakeMatcher({"INV-2234": 0.93}, confident=True)
    w.messenger = w.pipeline.messenger = PromptFailingMessenger(failures=1)

    w.pipeline.handle_statement(BIZ, [BANK_ROW, BANK_ROW.model_copy(update={"upi_ref": "499999999999"})])

    [pending] = w.store.pending_approvals(BIZ)
    assert pending.payment_ref == "499999999999"
    assert w.steps().count("approval_prompt_failed") == 1
    assert w.steps().count("approval_requested") == 1


def test_every_record_with_a_decision_carries_its_reason(tmp_path):
    w = sqlite_world(tmp_path)
    customer_pays(w, 15000)
    w.pipeline.handle_owner_reply(OWNER, w.only_approval_id(), ApprovalStatus.APPROVED)

    with_decision = [r for r in w.store.logs(BIZ) if r.decision is not None]
    assert [r.step for r in with_decision] == [
        "decide",
        "approval_requested",
        "customer_reply",
        "payment_applied",
        "customer_reply",
    ]
    reason = "Paid 15000.00 equals balance 15000.00 on INV-2234."
    assert {r.rule_reason for r in with_decision} == {reason}
    assert all(r.rule_reason is None for r in w.store.logs(BIZ) if r.decision is None)


def test_owner_notice_formats_money_without_paise_when_whole():
    w = superseding_world()
    w.extractor.result = ExtractedPayment(amount=1234.5, upi_ref="412345678901", language=Language.ENGLISH)
    w.customer_says("Paid 1234.50 via UPI ref 412345678901", input_type=InputType.UPI_REF)

    w.pipeline.handle_statement(BIZ, [BANK_ROW.model_copy(update={"amount": 150000})])

    [notice] = w.texts_to(OWNER)
    assert "customer said ₹1,234.50, bank statement shows ₹1,50,000." in notice


def test_statement_credits_are_kept_even_when_the_row_is_not_matched():
    w = World(ASK, scores={}, confident=False)

    w.pipeline.handle_statement(BIZ, [BANK_ROW])

    assert w.store.find_statement_credit(BIZ, "412345678901") == BANK_ROW
    assert w.approval_requests() == []


def test_expire_approvals_before_onboarding_is_a_no_op():
    w = World(MARK_PAID)

    w.pipeline.expire_approvals("not_onboarded")

    assert w.store.logs("not_onboarded") == []


def test_case4_ambiguous_payer_asks_customer_and_does_not_guess():
    w = World(ASK, scores={"INV-2234": 0.52, "INV-2235": 0.5}, confident=False)

    w.customer_says("Rajesh ne 8000 bheja")

    # INV-2235 is not the sender's invoice, so it is never named to them.
    assert w.texts_to(CUSTOMER) == ["[hi] ask_clarification INV-2234"]
    assert w.approval_requests() == []
    assert w.store.pending_approvals(BIZ) == []
    assert_untouched(w)
    assert w.invoice("INV-2235").amount_paid == 0
    decide_log = next(r for r in w.store.logs(BIZ) if r.step == "decide")
    assert decide_log.decision == Action.ASK_CLARIFICATION
    assert decide_log.approval_status == ApprovalStatus.NOT_REQUIRED


def test_case5_partial_payment_is_held_for_owner_and_reject_leaves_invoice_open():
    w = World(MARK_PARTIAL, payment=ExtractedPayment(amount=10000, invoice_ref="2234", language=Language.HINDI))

    w.customer_says("10000 bheje hain 2234 ke")
    approval_id = w.only_approval_id()
    assert_untouched(w)

    w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.REJECTED)

    assert_untouched(w)
    assert w.status(approval_id) == ApprovalStatus.REJECTED
    assert w.texts_to(CUSTOMER) == ["[hi] checking"]
    held = w.store.logs(BIZ)[-1]
    assert held.step == "approval_held"
    assert held.approval_status == ApprovalStatus.REJECTED
    assert held.approver == OWNER


def test_case5_approved_partial_payment_marks_invoice_partial():
    w = World(MARK_PARTIAL, payment=ExtractedPayment(amount=10000, invoice_ref="2234", language=Language.HINDI))
    w.customer_says("10000 bheje hain 2234 ke")

    w.pipeline.handle_owner_reply(OWNER, w.only_approval_id(), ApprovalStatus.APPROVED)

    assert w.invoice().status == InvoiceStatus.PARTIAL
    assert w.invoice().amount_paid == 10000


def test_needs_info_holds_without_touching_invoice():
    w = World(MARK_PAID)
    w.customer_says()
    approval_id = w.only_approval_id()

    w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.NEEDS_INFO)

    assert_untouched(w)
    assert w.status(approval_id) == ApprovalStatus.NEEDS_INFO
    assert w.store.logs(BIZ)[-1].step == "approval_held"


def test_approve_from_non_owner_is_refused_and_logged():
    w = World(MARK_PAID)
    w.customer_says()
    approval_id = w.only_approval_id()

    w.pipeline.handle_owner_reply(CUSTOMER, approval_id, ApprovalStatus.APPROVED)

    assert_untouched(w)
    assert w.status(approval_id) == ApprovalStatus.PENDING
    assert w.texts_to(CUSTOMER) == ["[hi] checking"]
    refused = w.store.logs(BIZ)[-1]
    assert refused.step == "owner_reply_refused"
    assert refused.approver == CUSTOMER
    assert refused.approval_status == ApprovalStatus.PENDING

    w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.APPROVED)

    assert w.invoice().status == InvoiceStatus.PAID


def test_non_owner_reply_after_owner_decided_is_still_refused_and_logged():
    w = World(MARK_PAID)
    w.customer_says()
    approval_id = w.only_approval_id()
    w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.REJECTED)

    w.pipeline.handle_owner_reply(CUSTOMER, approval_id, ApprovalStatus.APPROVED)

    assert_untouched(w)
    assert w.status(approval_id) == ApprovalStatus.REJECTED
    refused = w.store.logs(BIZ)[-1]
    assert (refused.step, refused.approver) == ("owner_reply_refused", CUSTOMER)


def test_double_approve_applies_payment_once():
    w = World(MARK_PARTIAL, payment=ExtractedPayment(amount=10000, invoice_ref="2234", language=Language.HINDI))
    w.customer_says()
    approval_id = w.only_approval_id()
    w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.APPROVED)
    sent_before, logs_before = len(w.messenger.sent), len(w.store.logs(BIZ))

    w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.APPROVED)

    assert w.invoice().amount_paid == 10000
    assert len(w.messenger.sent) == sent_before
    assert w.steps()[logs_before:] == ["approval_not_pending"]


class RacyStore(FakeStore):
    """Another worker resolves the approval between our read and our resolve_approval call."""

    def resolve_approval(self, approval_id, status, approver) -> bool:
        super().resolve_approval(approval_id, ApprovalStatus.APPROVED, "other-worker")
        return False


def test_concurrent_approve_that_loses_resolve_applies_nothing():
    w = World(MARK_PAID)
    racy = RacyStore()
    racy.rules, racy.invoices = w.store.rules, w.store.invoices
    w.store = racy
    w.pipeline = w.make_pipeline(MARK_PAID)
    w.customer_says()
    approval_id = w.only_approval_id()
    sent_before = len(w.messenger.sent)

    w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.APPROVED)

    assert_untouched(w)
    assert len(w.messenger.sent) == sent_before
    assert w.steps()[-1] == "approval_not_pending"
    assert "payment_applied" not in w.steps()


def test_approval_is_stored_with_everything_needed_after_restart():
    w = World(MARK_PAID, payment=ExtractedPayment(amount=15000, upi_ref="412345678901", language=Language.ENGLISH))
    w.customer_says("UPI ref 412345678901", input_type=InputType.UPI_REF)

    record = w.store.get_approval(w.only_approval_id())

    assert record.requested_at == T0
    assert record.customer_phone == CUSTOMER
    assert record.language == Language.ENGLISH
    assert record.input_type == InputType.UPI_REF
    assert record.extracted_fields["upi_ref"] == "412345678901"
    assert record.match_confidence == 0.93
    assert record.decision == MARK_PAID


def test_statement_row_approval_has_no_customer_phone():
    w = World(MARK_PAID)
    w.pipeline.handle_statement(BIZ, [ExtractedPayment(amount=15000, upi_ref="412345678901")])

    record = w.store.get_approval(w.only_approval_id())

    assert record.customer_phone is None
    assert record.input_type == InputType.STATEMENT_ROW


def test_approve_after_restart_executes_and_logs_original_fields():
    w = World(MARK_PAID, payment=ExtractedPayment(amount=15000, upi_ref="412345678901", language=Language.ENGLISH))
    w.customer_says("UPI ref 412345678901", input_type=InputType.UPI_REF)
    approval_id = w.only_approval_id()

    restarted = w.make_pipeline(MARK_PAID)
    restarted.handle_owner_reply(OWNER, approval_id, ApprovalStatus.APPROVED)

    assert w.invoice().status == InvoiceStatus.PAID
    assert w.texts_to(CUSTOMER)[-1] == "[en] mark_paid"
    applied = next(r for r in w.store.logs(BIZ) if r.step == "payment_applied")
    assert applied.input_type == InputType.UPI_REF
    assert applied.extracted_fields["upi_ref"] == "412345678901"
    assert applied.match_confidence == 0.93
    assert (applied.match_candidate, applied.customer_id) == ("INV-2234", CUSTOMER)
    assert (applied.input_language, applied.rule_applied) == (Language.ENGLISH, "exact_match_close")


def test_timeout_survives_restart():
    w = World(MARK_PAID)
    w.customer_says()
    approval_id = w.only_approval_id()

    w.clock.now = T0 + timedelta(minutes=60)
    w.make_pipeline(MARK_PAID).expire_approvals(BIZ)

    assert w.status(approval_id) == ApprovalStatus.TIMED_OUT
    held = w.store.logs(BIZ)[-1]
    assert (held.step, held.approval_status, held.input_type) == ("approval_held", ApprovalStatus.TIMED_OUT, "text")
    assert held.match_confidence == 0.93


class RecordingReplies(FakeReplyWriter):
    def __init__(self):
        self.calls: list[tuple] = []

    def customer_reply(self, decision, language, invoice, candidates=None):
        self.calls.append((decision, invoice, candidates))
        return super().customer_reply(decision, language, invoice, candidates)


def test_clarification_never_acts_on_guessed_invoice_id():
    guessed = ASK.model_copy(update={"invoice_id": "INV-2234", "requires_approval": True})
    w = World(guessed, scores={"INV-2234": 0.52, "INV-2235": 0.5}, confident=False)
    w.pipeline.replies = replies = RecordingReplies()

    w.customer_says("Rajesh ne 8000 bheja")

    assert w.approval_requests() == []
    assert w.store.pending_approvals(BIZ) == []
    assert_untouched(w)
    [(_, invoice, candidates)] = replies.calls
    assert invoice is None
    assert candidates == ["INV-2234"]


def test_paid_confirmation_carries_no_reminder_tone():
    w = World(MARK_PAID.model_copy(update={"reminder_tone": Tone.ESCALATED}))
    w.pipeline.replies = replies = RecordingReplies()
    w.customer_says()

    w.pipeline.handle_owner_reply(OWNER, w.only_approval_id(), ApprovalStatus.APPROVED)

    [(decision, _, _)] = replies.calls
    assert decision.action == Action.MARK_PAID
    assert decision.reminder_tone is None


def test_approve_after_reject_is_ignored():
    w = World(MARK_PAID)
    w.customer_says()
    approval_id = w.only_approval_id()
    w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.REJECTED)

    w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.APPROVED)

    assert_untouched(w)
    assert w.status(approval_id) == ApprovalStatus.REJECTED


def test_money_action_is_gated_even_if_decision_claims_no_approval_needed():
    w = World(MARK_PAID.model_copy(update={"requires_approval": False}))

    w.customer_says()

    assert_untouched(w)
    assert len(w.approval_requests()) == 1


def test_confirmation_uses_language_stored_on_the_approval():
    w = World(MARK_PAID)
    w.customer_says()
    hindi_approval = w.only_approval_id()
    w.extractor.result = ExtractedPayment(amount=8000, invoice_ref="2235", language=Language.ENGLISH)
    w.customer_says("paid 8000", sender=OTHER_CUSTOMER)

    fresh = w.make_pipeline(MARK_PAID)
    fresh.handle_owner_reply(OWNER, hindi_approval, ApprovalStatus.APPROVED)

    assert w.texts_to(CUSTOMER)[-1] == "[hi] mark_paid"
    assert w.texts_to(OTHER_CUSTOMER) == ["[en] checking"]


def test_pending_approval_times_out_and_later_approve_is_ignored():
    w = World(MARK_PAID)
    w.customer_says()
    approval_id = w.only_approval_id()

    w.clock.now = T0 + timedelta(minutes=59)
    w.pipeline.expire_approvals(BIZ)
    assert w.status(approval_id) == ApprovalStatus.PENDING

    w.clock.now = T0 + timedelta(minutes=60)
    w.pipeline.expire_approvals(BIZ)
    assert w.status(approval_id) == ApprovalStatus.TIMED_OUT
    held = w.store.logs(BIZ)[-1]
    assert held.step == "approval_held"
    assert held.approval_status == ApprovalStatus.TIMED_OUT

    w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.APPROVED)
    assert_untouched(w)


def test_late_approve_is_refused_even_before_expiry_sweep():
    w = World(MARK_PAID)
    w.customer_says()
    approval_id = w.only_approval_id()

    w.clock.now = T0 + timedelta(minutes=61)
    w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.APPROVED)

    assert_untouched(w)
    assert w.status(approval_id) == ApprovalStatus.TIMED_OUT


def test_every_step_is_logged_with_spec_fields():
    w = World(MARK_PAID)
    w.customer_says()
    w.clock.now = T0 + timedelta(minutes=5)
    w.pipeline.handle_owner_reply(OWNER, w.only_approval_id(), ApprovalStatus.APPROVED)

    logs = w.store.logs(BIZ)
    assert [r.step for r in logs] == [
        "extract",
        "match",
        "decide",
        "approval_requested",
        "customer_reply",
        "payment_applied",
        "customer_reply",
    ]
    for r in logs:
        assert r.business_id == BIZ
        assert r.customer_id == CUSTOMER
        assert r.input_language == Language.HINDI
        assert r.input_type == InputType.TEXT
    assert logs[0].timestamp == T0
    assert logs[-1].timestamp == T0 + timedelta(minutes=5)
    assert logs[0].extracted_fields["amount"] == 15000
    assert logs[0].extracted_fields["invoice_ref"] == "2234"
    decide = logs[2]
    assert (decide.match_candidate, decide.match_confidence) == ("INV-2234", 0.93)
    assert (decide.rule_applied, decide.decision) == ("exact_match_close", Action.MARK_PAID)
    assert [r.approval_status for r in logs[3:]] == [ApprovalStatus.PENDING] * 2 + [ApprovalStatus.APPROVED] * 2
    assert logs[4].final_message_sent == "[hi] checking"
    assert logs[5].approver == OWNER
    assert logs[6].final_message_sent == "[hi] mark_paid"


def test_unknown_business_is_an_error():
    w = World(MARK_PAID)
    with pytest.raises(LookupError):
        w.pipeline.handle_customer_message(
            InboundMessage(
                business_id="nope", sender_phone=CUSTOMER, input_type=InputType.TEXT, text="hi", received_at=T0
            )
        )


UNKNOWN_SENDER = "+919877700001"


class RecordingMatcher(FakeMatcher):
    def __init__(self, scores: dict[str, float], confident: bool):
        super().__init__(scores, confident)
        self.seen: list[list[str]] = []

    def match(self, payment, open_invoices, rules) -> MatchResult:
        self.seen.append([i.invoice_id for i in open_invoices])
        return super().match(payment, open_invoices, rules)


def add_invoice(w: World, invoice_id: str, name: str, phone: str | None, amount: float = 20000) -> None:
    w.store.upsert_invoices(
        BIZ,
        [
            Invoice(
                invoice_id=invoice_id,
                customer_name=name,
                customer_phone=phone,
                amount_due=amount,
                due_date=date(2026, 11, 14),
                credit_term_days=30,
            )
        ],
    )


def ambiguous_world(scores: dict[str, float]) -> tuple[World, RecordingMatcher]:
    w = World(ASK, scores=scores, confident=False)
    w.pipeline.matcher = matcher = RecordingMatcher(scores, confident=False)
    return w, matcher


def logged_filter(w: World) -> str | None:
    return next(r for r in w.store.logs(BIZ) if r.step == "match").extracted_fields.get("invoice_filter")


def test_case4_unknown_sender_is_asked_for_the_invoice_number_without_any_ids():
    w, matcher = ambiguous_world({"INV-2234": 0.52, "INV-2235": 0.5})

    w.customer_says("Rajesh ne 8000 bheja", sender=UNKNOWN_SENDER)

    assert w.texts_to(UNKNOWN_SENDER) == ["[hi] ask_clarification"]
    assert matcher.seen == [["INV-2234", "INV-2235"]]
    assert logged_filter(w) == "sender_unknown"
    assert w.store.pending_approvals(BIZ) == []


def test_case4_sender_on_file_for_both_candidates_is_offered_both():
    w, matcher = ambiguous_world({"INV-2234": 0.52, "INV-2236": 0.5})
    add_invoice(w, "INV-2236", "Rajesh Trading Co", CUSTOMER)

    w.customer_says("Rajesh ne 8000 bheja")

    assert w.texts_to(CUSTOMER) == ["[hi] ask_clarification INV-2234,INV-2236"]
    # Two customer names share the phone, so the phone does not pick one customer.
    assert matcher.seen == [["INV-2234", "INV-2235", "INV-2236"]]
    assert logged_filter(w) == "sender_several_customers"


def test_clarification_names_no_invoice_when_no_candidate_is_the_senders():
    w, _ = ambiguous_world({"INV-2234": 0.52, "INV-2235": 0.5})
    add_invoice(w, "INV-2240", "Gupta Kirana Store", OTHER_CUSTOMER)

    w.customer_says("Rajesh ne 8000 bheja", sender=OTHER_CUSTOMER)

    assert w.texts_to(OTHER_CUSTOMER) == ["[hi] ask_clarification"]


def test_whatsapp_prefixed_sender_is_compared_by_normalised_phone():
    w, matcher = ambiguous_world({"INV-2234": 0.52, "INV-2235": 0.5})
    sender = "whatsapp:+91 98111-11111"

    w.customer_says("Rajesh ne 8000 bheja", sender=sender)

    assert w.texts_to(sender) == ["[hi] ask_clarification INV-2234"]
    assert matcher.seen == [["INV-2234"]]


def test_invalid_sender_phone_is_treated_as_unknown():
    w, matcher = ambiguous_world({"INV-2234": 0.52, "INV-2235": 0.5})

    w.customer_says("Rajesh ne 8000 bheja", sender="not-a-phone")

    assert w.texts_to("not-a-phone") == ["[hi] ask_clarification"]
    assert matcher.seen == [["INV-2234", "INV-2235"]]
    assert logged_filter(w) == "sender_unknown"


def test_sender_matching_one_customer_restricts_matching_to_their_open_invoices():
    w, matcher = ambiguous_world({"INV-2234": 0.52, "INV-2237": 0.5})
    add_invoice(w, "INV-2237", "Rajesh Traders", CUSTOMER)

    w.customer_says("Rajesh ne 8000 bheja")

    assert matcher.seen == [["INV-2234", "INV-2237"]]
    assert logged_filter(w) == "sender_customer"
    assert w.texts_to(CUSTOMER) == ["[hi] ask_clarification INV-2234,INV-2237"]


def test_statement_rows_match_against_all_open_invoices():
    w, matcher = ambiguous_world({"INV-2234": 0.93})
    w.pipeline.matcher.confident = True
    w.pipeline.decider = FakeDecisionEngine(MARK_PAID)

    w.pipeline.handle_statement(BIZ, [BANK_ROW])

    assert matcher.seen == [["INV-2234", "INV-2235"]]
    assert logged_filter(w) is None


def demo_case4_reply(sender: str, second_phone: str) -> str:
    """Spec demo case 4 with the real rules and templates: payer 'Sharma' fits two open invoices."""
    w = World(
        ASK,
        payment=ExtractedPayment(amount=20000, payer_name="Sharma", language=Language.HINGLISH),
        scores={"INV-2255": 0.71, "INV-2256": 0.69},
        confident=False,
    )
    add_invoice(w, "INV-2255", "Sharma Traders", "+919844444444")
    add_invoice(w, "INV-2256", "Sharma Trading Co", second_phone)
    w.pipeline.decider = RuleEngine()
    w.pipeline.replies = Replies()

    w.customer_says("Sharma ji ki taraf se 20000 bhej diya hai", sender=sender)

    decide = next(r for r in w.store.logs(BIZ) if r.step == "decide")
    assert decide.rule_applied == "low_confidence_ask"
    assert w.approval_requests() == []
    [reply] = w.texts_to(sender)
    return reply


def test_demo_case4_sender_on_file_for_both_invoices_is_asked_which_one():
    reply = demo_case4_reply("+919844444444", second_phone="+919844444444")

    assert reply == (
        "Namaste, ₹20,000 ke payment ke baare mein batane ke liye dhanyavaad. "
        "Aapke naam par ek se zyada bill open hain (INV-2255, INV-2256). Kripya bataiye yeh payment kis bill ka hai?"
    )


def test_demo_case4_unknown_sender_is_asked_for_the_bill_number_without_ids():
    reply = demo_case4_reply(UNKNOWN_SENDER, second_phone="+919844444455")

    assert reply == (
        "Namaste, ₹20,000 ke payment ke baare mein batane ke liye dhanyavaad. "
        "Kripya bill number bata dijiye, taaki hum sahi bill mein entry kar sakein."
    )
    assert "INV-" not in reply


# --- approve applies with expected_balance (WB-33) -----------------------------------------------------------------


class PaidMeanwhileStore(FakeStore):
    """Another worker's approval pays the invoice after our re-check passed and before our apply_payment runs."""

    def apply_payment(self, business_id, invoice_id, amount, *, expected_balance=None):
        if not getattr(self, "raced", False):
            self.raced = True
            super().apply_payment(business_id, invoice_id, self.invoices[(business_id, invoice_id)].balance)
        return super().apply_payment(business_id, invoice_id, amount, expected_balance=expected_balance)


def paid_meanwhile_world(payment: ExtractedPayment | None = None) -> World:
    w = World(MARK_PAID, payment=payment)
    racy = PaidMeanwhileStore()
    racy.rules, racy.invoices = w.store.rules, w.store.invoices
    w.store = racy
    w.pipeline = w.make_pipeline(MARK_PAID)
    return w


def test_approve_racing_another_payment_applies_nothing_and_tells_the_owner():
    w = paid_meanwhile_world()
    w.customer_says()
    approval_id = w.only_approval_id()

    w.pipeline.handle_owner_reply(OWNER, approval_id, ApprovalStatus.APPROVED)

    assert w.invoice().amount_paid == 15000
    assert w.invoice().status == InvoiceStatus.PAID
    stale = w.store.logs(BIZ)[-1]
    assert (stale.step, stale.approval_status, stale.approver) == ("stale_decision", ApprovalStatus.APPROVED, OWNER)
    numbers = stale.extracted_fields
    assert numbers["applied"] is False
    assert (numbers["decision_action"], numbers["decision_amount"]) == (Action.MARK_PAID, 15000)
    assert (numbers["invoice_balance"], numbers["invoice_status"]) == (0, InvoiceStatus.PAID)
    [notice] = w.texts_to(OWNER)
    assert approval_id in notice and "INV-2234" in notice and "₹15,000" in notice and "₹0" in notice
    assert "payment_applied" not in w.steps()
    assert w.texts_to(CUSTOMER) == ["[hi] checking"]


@pytest.mark.xfail(
    strict=True,
    reason="WB-33 contract gap: the claim must precede apply (cross-invoice double pay), and no port releases it",
)
def test_approve_racing_another_payment_leaves_its_bank_credit_unclaimed():
    w = paid_meanwhile_world(
        ExtractedPayment(amount=15000, invoice_ref="2234", upi_ref="412345678901", language=Language.HINDI)
    )
    w.customer_says("maine 15000 bheje, UPI ref 412345678901", input_type=InputType.UPI_REF)

    w.pipeline.handle_owner_reply(OWNER, w.only_approval_id(), ApprovalStatus.APPROVED)

    assert w.steps()[-1] == "stale_decision"
    assert w.store.claim_payment_ref(BIZ, "412345678901", "apr_other") is True


class RendezvousStore(SqliteStore):
    """Holds each worker thread's first get_invoice until both have read it, so both re-checks pass before either
    applies."""

    def __init__(self, path: str):
        super().__init__(path)
        self.both_read = threading.Barrier(2, timeout=5)
        self.waited = threading.local()

    def get_invoice(self, business_id, invoice_id):
        invoice = super().get_invoice(business_id, invoice_id)
        worker = threading.current_thread() is not threading.main_thread()
        if worker and not getattr(self.waited, "done", False):
            self.waited.done = True
            self.both_read.wait()
        return invoice


def test_two_approvals_for_one_invoice_approved_from_two_threads_pay_it_once(tmp_path):
    w = sqlite_world(tmp_path)
    customer_pays(w, 15000, upi_ref="412345678901")
    customer_pays(w, 15000, upi_ref="499999999999")
    approval_ids = pending_ids(w)
    w.store = w.pipeline.store = RendezvousStore(str(tmp_path / "wb.db"))

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = [pool.submit(w.pipeline.handle_owner_reply, OWNER, a, ApprovalStatus.APPROVED) for a in approval_ids]
        for reply in replies:
            reply.result()

    assert w.invoice().amount_paid == 15000
    assert w.invoice().status == InvoiceStatus.PAID
    assert w.steps().count("payment_applied") == 1
    assert w.steps().count("stale_decision") == 1
    [notice] = w.texts_to(OWNER)
    assert "₹0" in notice


# --- an exact invoice ref beats the sender filter; a message with no payment details is not a payment (WB-43) -------


def gupta_world(payment: ExtractedPayment) -> tuple[World, RecordingMatcher]:
    """The sender is on file for INV-2234 only; INV-2241 belongs to another customer."""
    w = World(MARK_PAID.model_copy(update={"invoice_id": "INV-2241", "amount": 8500}), payment=payment)
    add_invoice(w, "INV-2241", "Gupta Kirana Store", OTHER_CUSTOMER, amount=8500)
    w.pipeline.matcher = matcher = RecordingMatcher({"INV-2241": 1.0}, confident=True)
    return w, matcher


@pytest.mark.parametrize("ref", ["INV-2241", " inv-2241 "])
def test_exact_ref_to_another_customers_invoice_matches_against_all_open_invoices(ref):
    w, matcher = gupta_world(ExtractedPayment(amount=8500, invoice_ref=ref, language=Language.HINDI))

    w.customer_says("8500 bheje INV-2241 ke liye")

    assert matcher.seen == [["INV-2234", "INV-2235", "INV-2241"]]
    assert logged_filter(w) == "invoice_ref"
    # The owner still approves before any money moves.
    approval = w.store.get_approval(w.only_approval_id())
    assert approval.decision.invoice_id == "INV-2241"
    assert w.invoice("INV-2241").amount_paid == 0


@pytest.mark.parametrize("ref", ["2241", "INV-9999", None])
def test_ref_that_is_not_an_open_invoice_id_keeps_the_sender_filter(ref):
    w, matcher = gupta_world(ExtractedPayment(amount=8500, invoice_ref=ref, language=Language.HINDI))

    w.customer_says("8500 bheje")

    assert matcher.seen == [["INV-2234"]]
    assert logged_filter(w) == "sender_customer"


def test_ref_to_a_paid_invoice_keeps_the_sender_filter():
    w, matcher = gupta_world(ExtractedPayment(amount=8500, invoice_ref="INV-2241", language=Language.HINDI))
    w.store.apply_payment(BIZ, "INV-2241", 8500)

    w.customer_says("8500 bheje INV-2241 ke liye")

    assert matcher.seen == [["INV-2234"]]
    assert logged_filter(w) == "sender_customer"


def test_reply_after_a_match_on_another_customers_invoice_does_not_name_them(tmp_path):
    w = sqlite_world(tmp_path)
    add_invoice(w, "INV-2241", "Gupta Kirana Store", OTHER_CUSTOMER, amount=8500)
    w.extractor.result = ExtractedPayment(amount=8500, invoice_ref="INV-2241", language=Language.HINDI)

    w.customer_says("8500 bheje INV-2241 ke liye")

    approval = w.store.get_approval(w.only_approval_id())
    assert (approval.decision.invoice_id, approval.decision.rule_applied) == ("INV-2241", "exact_match_close")
    [reply] = w.texts_to(CUSTOMER)
    assert "Gupta" not in reply
    assert reply == w.pipeline.replies.pending_acknowledgement(Language.HINDI, None)
    assert "Gupta Kirana Store" in w.approval_requests()[0]["body"]  # the owner still sees whose invoice it is


@pytest.mark.parametrize(
    "empty",
    [
        ExtractedPayment(language=Language.ENGLISH),
        ExtractedPayment(amount=0, invoice_ref="", upi_ref="", payer_name="", language=Language.ENGLISH),
    ],
)
def test_message_with_no_payment_details_is_acknowledged_without_matching(empty):
    w = World(MARK_PAID, payment=empty)
    w.pipeline.matcher = matcher = RecordingMatcher({"INV-2234": 0.93}, confident=True)
    w.pipeline.decider = decider = RecordingDecider(MARK_PAID)
    w.pipeline.replies = replies = RecordingReplies()

    w.customer_says("hi")

    assert matcher.seen == []
    assert decider.payments == []
    [(decision, invoice, candidates)] = replies.calls
    assert (decision.action, decision.rule_applied, decision.invoice_id) == (
        Action.ACKNOWLEDGE,
        "no_payment_details",
        None,
    )
    assert invoice is None and not candidates
    assert w.texts_to(CUSTOMER) == ["[en] acknowledge"]
    assert w.approval_requests() == []
    assert w.store.pending_approvals(BIZ) == []
    assert w.steps() == ["extract", "decide", "customer_reply"]
    decide = next(r for r in w.store.logs(BIZ) if r.step == "decide")
    assert (decide.rule_applied, decide.decision, decide.match_candidate) == (
        "no_payment_details",
        Action.ACKNOWLEDGE,
        None,
    )
    assert_untouched(w)


@pytest.mark.parametrize(
    "payment",
    [
        ExtractedPayment(amount=500),
        ExtractedPayment(invoice_ref="INV-2234"),
        ExtractedPayment(upi_ref="412345678901"),
        ExtractedPayment(payer_name="Rajesh"),
    ],
)
def test_any_one_payment_detail_makes_the_message_a_payment(payment):
    w = World(MARK_PAID, payment=payment)
    w.pipeline.matcher = matcher = RecordingMatcher({"INV-2234": 0.93}, confident=True)

    w.customer_says("paid")

    assert len(matcher.seen) == 1
    assert "no_payment_details" not in {r.rule_applied for r in w.store.logs(BIZ)}
