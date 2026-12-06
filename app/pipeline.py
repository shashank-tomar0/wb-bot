"""Orchestrates customer messages and statement rows through extract, match, decide and owner approval."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta

from app.domain import (
    Action,
    ApprovalStatus,
    BusinessRules,
    Decision,
    ExtractedPayment,
    InboundMessage,
    InputType,
    Invoice,
    Language,
    LogRecord,
)
from app.ports import DecisionEngine, InvoiceMatcher, Messenger, PaymentExtractor, ReplyWriter, Store, Transcriber

MONEY_ACTIONS = {Action.MARK_PAID, Action.MARK_PARTIAL}
OWNER_CHOICES = {ApprovalStatus.APPROVED, ApprovalStatus.REJECTED, ApprovalStatus.NEEDS_INFO}


@dataclass
class _Trace:
    """The spec 5.8 fields known so far for one input, copied into every LogRecord it produces."""

    business_id: str
    customer_id: str | None
    input_type: InputType
    input_language: Language | None = None
    extracted_fields: dict = field(default_factory=dict)
    match_candidate: str | None = None
    match_confidence: float | None = None
    rule_applied: str | None = None
    decision: Action | None = None


@dataclass
class _Pending:
    requested_at: datetime
    trace: _Trace


class Pipeline:
    def __init__(
        self,
        store: Store,
        extractor: PaymentExtractor,
        transcriber: Transcriber,
        matcher: InvoiceMatcher,
        decider: DecisionEngine,
        replies: ReplyWriter,
        messenger: Messenger,
        clock: Callable[[], datetime],
    ):
        self.store = store
        self.extractor = extractor
        self.transcriber = transcriber
        self.matcher = matcher
        self.decider = decider
        self.replies = replies
        self.messenger = messenger
        self.clock = clock
        self._pending: dict[str, _Pending] = {}

    def handle_customer_message(self, msg: InboundMessage) -> None:
        rules = self._rules(msg.business_id)
        trace = _Trace(msg.business_id, msg.sender_phone, msg.input_type)
        text = msg.text or ""
        if msg.input_type == InputType.VOICE:
            audio = self.messenger.download_media(msg.media_url or "")
            text = self.transcriber.transcribe(audio, msg.media_content_type or "")
            trace.extracted_fields = {"transcript": text}
            self._log(trace, "transcribe")

        payment = self.extractor.extract(text)
        decision, invoice = self._decide(payment, rules, trace)
        if _needs_approval(decision):
            self._request_approval(rules, decision, payment, invoice, msg.sender_phone, trace)
            reply, status = decision.model_copy(update={"action": Action.ACKNOWLEDGE}), ApprovalStatus.PENDING
        else:
            reply, status = decision, ApprovalStatus.NOT_REQUIRED
        body = self.replies.customer_reply(reply, payment.language, invoice)
        self.messenger.send_text(msg.sender_phone, body)
        self._log(trace, "customer_reply", status, message=body)

    def handle_statement(self, business_id: str, payments: list[ExtractedPayment]) -> None:
        rules = self._rules(business_id)
        for payment in payments:
            trace = _Trace(business_id, None, InputType.STATEMENT_ROW)
            decision, invoice = self._decide(payment, rules, trace)
            if _needs_approval(decision):
                self._request_approval(rules, decision, payment, invoice, "", trace)

    def handle_owner_reply(self, sender: str, approval_id: str, choice: ApprovalStatus) -> None:
        if choice not in OWNER_CHOICES:
            raise ValueError(f"not an owner choice: {choice}")
        approval = self.store.get_approval(approval_id)
        if approval is None:
            return
        business_id = approval["business_id"]
        rules = self._rules(business_id)
        self.expire_approvals(business_id)
        approval = self.store.get_approval(approval_id)
        trace = self._trace_for(approval)
        if sender != rules.owner_phone:
            self._log(trace, "owner_reply_refused", approval["status"], approver=sender)
            return
        if approval["status"] != ApprovalStatus.PENDING:
            return

        self.store.set_approval_status(approval_id, choice, sender)
        self._pending.pop(approval_id, None)
        if choice != ApprovalStatus.APPROVED:
            self._log(trace, "approval_held", choice, approver=sender)
            return

        decision = Decision.model_validate(approval["decision"])
        invoice = self.store.get_invoice(business_id, decision.invoice_id) if decision.invoice_id else None
        applied = decision.action in MONEY_ACTIONS and invoice is not None and bool(decision.amount)
        if applied:
            invoice = self.store.apply_payment(business_id, invoice.invoice_id, decision.amount)
        self._log(trace, "payment_applied" if applied else "approved", ApprovalStatus.APPROVED, approver=sender)

        if approval["customer_phone"]:
            body = self.replies.customer_reply(decision, Language(approval["language"]), invoice)
            self.messenger.send_text(approval["customer_phone"], body)
            self._log(trace, "customer_reply", ApprovalStatus.APPROVED, approver=sender, message=body)

    def expire_approvals(self, business_id: str) -> None:
        rules = self._rules(business_id)
        deadline = self.clock() - timedelta(minutes=rules.approval_timeout_minutes)
        for approval in self.store.pending_approvals(business_id):
            approval_id = approval["approval_id"]
            pending = self._pending.get(approval_id)
            if pending and pending.requested_at <= deadline:
                self.store.set_approval_status(approval_id, ApprovalStatus.TIMED_OUT, "system")
                del self._pending[approval_id]
                self._log(pending.trace, "approval_held", ApprovalStatus.TIMED_OUT)

    def _decide(
        self, payment: ExtractedPayment, rules: BusinessRules, trace: _Trace
    ) -> tuple[Decision, Invoice | None]:
        trace.input_language = payment.language
        trace.extracted_fields = payment.model_dump(mode="json")
        self._log(trace, "extract")

        match = self.matcher.match(payment, self.store.open_invoices(rules.business_id), rules)
        if match.best:
            trace.match_candidate, trace.match_confidence = match.best.invoice_id, match.best.score
        self._log(trace, "match")

        invoice = self.store.get_invoice(rules.business_id, match.best.invoice_id) if match.best else None
        decision = self.decider.decide(payment, match, invoice, rules, self.clock().date())
        trace.rule_applied, trace.decision = decision.rule_applied, decision.action
        status = ApprovalStatus.PENDING if _needs_approval(decision) else ApprovalStatus.NOT_REQUIRED
        self._log(trace, "decide", status)
        return decision, invoice

    def _request_approval(
        self,
        rules: BusinessRules,
        decision: Decision,
        payment: ExtractedPayment,
        invoice: Invoice | None,
        customer_phone: str,
        trace: _Trace,
    ) -> None:
        approval_id = self.store.create_approval(rules.business_id, decision, customer_phone, payment.language)
        self._pending[approval_id] = _Pending(self.clock(), trace)
        prompt = self.replies.owner_approval_prompt(decision, payment, invoice)
        self.messenger.send_approval_request(rules.owner_phone, approval_id, prompt)
        self._log(trace, "approval_requested", ApprovalStatus.PENDING)

    def _trace_for(self, approval: dict) -> _Trace:
        pending = self._pending.get(approval["approval_id"])
        if pending:
            return pending.trace
        decision = Decision.model_validate(approval["decision"])
        return _Trace(
            business_id=approval["business_id"],
            customer_id=approval["customer_phone"] or None,
            input_type=InputType.TEXT,
            input_language=Language(approval["language"]),
            extracted_fields={"approval_id": approval["approval_id"]},
            match_candidate=decision.invoice_id,
            rule_applied=decision.rule_applied,
            decision=decision.action,
        )

    def _rules(self, business_id: str) -> BusinessRules:
        rules = self.store.get_rules(business_id)
        if rules is None:
            raise LookupError(f"no rules for business {business_id}")
        return rules

    def _log(
        self,
        trace: _Trace,
        step: str,
        status: ApprovalStatus = ApprovalStatus.NOT_REQUIRED,
        approver: str | None = None,
        message: str | None = None,
    ) -> None:
        self.store.append_log(
            LogRecord(
                timestamp=self.clock(),
                **asdict(trace),
                approval_status=status,
                approver=approver,
                final_message_sent=message,
                step=step,
            )
        )


def _needs_approval(decision: Decision) -> bool:
    return decision.requires_approval or decision.action in MONEY_ACTIONS
