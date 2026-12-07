"""Orchestrates customer messages and statement rows through extract, match, decide and owner approval."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta

from app.domain import (
    Action,
    ApprovalRecord,
    ApprovalStatus,
    BalanceChangedError,
    BusinessRules,
    Decision,
    ExtractedPayment,
    InboundMessage,
    InputType,
    Invoice,
    InvoiceStatus,
    Language,
    LogRecord,
    MatchResult,
    PendingApproval,
)
from app.phones import normalise_phone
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
    rule_reason: str | None = None
    decision: Action | None = None

    @classmethod
    def from_approval(cls, approval: ApprovalRecord) -> _Trace:
        return cls(
            business_id=approval.business_id,
            customer_id=approval.customer_phone,
            input_type=approval.input_type,
            input_language=approval.language,
            extracted_fields=approval.extracted_fields,
            match_candidate=approval.decision.invoice_id,
            match_confidence=approval.match_confidence,
            rule_applied=approval.decision.rule_applied,
            rule_reason=approval.decision.reason,
            decision=approval.decision.action,
        )


class Pipeline:
    """Stateless between calls: everything an approval needs later lives in the Store, so restarts are safe."""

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

    def handle_customer_message(self, msg: InboundMessage) -> None:
        rules = self._rules(msg.business_id)
        trace = _Trace(msg.business_id, msg.sender_phone, msg.input_type)
        text = msg.text or ""
        if msg.input_type == InputType.VOICE:
            audio = self.messenger.download_media(msg.media_url or "")
            text = self.transcriber.transcribe(audio, msg.media_content_type or "")
            trace.extracted_fields = {"transcript": text}
            self._log(trace, "transcribe")

        payment, statement_fields = self._verify_against_statement(msg.business_id, self.extractor.extract(text))
        if not _has_payment_details(payment):
            self._acknowledge_non_payment(msg, payment, trace)
            return
        decision, match, invoice = self._decide(payment, rules, trace, statement_fields)
        # The reply greets by name only the customer the sender is on file as; an invoice named by its exact ref
        # may belong to someone else.
        invoice_to_greet = invoice if invoice and invoice.customer_phone == _phone(msg.sender_phone) else None
        if decision.action == Action.ASK_CLARIFICATION:
            # The rule engine may carry its guess in decision.invoice_id; never act on it here.
            candidates = self._senders_candidates(msg, match)
            body = self.replies.customer_reply(_untoned(decision), payment.language, None, candidates=candidates)
            status = ApprovalStatus.NOT_REQUIRED
        elif _needs_approval(decision):
            self._request_approval(rules, decision, payment, invoice, msg.sender_phone, trace)
            body = self.replies.pending_acknowledgement(payment.language, invoice_to_greet)
            status = ApprovalStatus.PENDING
        else:
            body = self.replies.customer_reply(_untoned(decision), payment.language, invoice_to_greet)
            status = ApprovalStatus.NOT_REQUIRED
        self.messenger.send_text(msg.sender_phone, body)
        self._log(trace, "customer_reply", status, message=body)

    def _acknowledge_non_payment(self, msg: InboundMessage, payment: ExtractedPayment, trace: _Trace) -> None:
        """A greeting or question carries nothing to match: no SIE call, no rule engine, just an acknowledgement."""
        decision = Decision(
            action=Action.ACKNOWLEDGE,
            invoice_id=None,
            amount=None,
            requires_approval=False,
            rule_applied="no_payment_details",
            reason="No amount, invoice ref, UPI ref or payer name in the message.",
        )
        trace.input_language = payment.language
        trace.extracted_fields = payment.model_dump(mode="json")
        self._log(trace, "extract")
        trace.rule_applied, trace.rule_reason, trace.decision = decision.rule_applied, decision.reason, decision.action
        self._log(trace, "decide")
        body = self.replies.customer_reply(decision, payment.language, None)
        self.messenger.send_text(msg.sender_phone, body)
        self._log(trace, "customer_reply", message=body)

    def handle_statement(self, business_id: str, payments: list[ExtractedPayment]) -> None:
        rules = self._rules(business_id)
        self.store.save_statement_credits(business_id, payments)
        for row in payments:
            trace = _Trace(business_id, None, InputType.STATEMENT_ROW)
            payment = self._stored_credit(business_id, row, trace)
            if payment is None:
                continue
            decision, _, invoice = self._decide(payment, rules, trace)
            # A row that matches no invoice still carries the bank amount for a pending approval on its ref.
            pending_for_row = self._pending_for_ref(business_id, payment.upi_ref) is not None
            if pending_for_row or (decision.action != Action.ASK_CLARIFICATION and _needs_approval(decision)):
                self._request_approval(rules, decision, payment, invoice, None, trace)

    def handle_owner_reply(self, sender: str, approval_id: str, choice: ApprovalStatus) -> None:
        if choice not in OWNER_CHOICES:
            raise ValueError(f"not an owner choice: {choice}")
        approval = self.store.get_approval(approval_id)
        if approval is None:
            return
        business_id = approval.business_id
        rules = self._rules(business_id)
        trace = _Trace.from_approval(approval)
        if sender != rules.owner_phone:
            self._log(trace, "owner_reply_refused", approval.status, approver=sender)
            return
        self.expire_approvals(business_id)

        # resolve_approval is the only gate: it fails for double, late or concurrent replies.
        if not self.store.resolve_approval(approval_id, choice, sender):
            current = self.store.get_approval(approval_id)
            self._log(trace, "approval_not_pending", current.status if current else choice, approver=sender)
            return
        if choice != ApprovalStatus.APPROVED:
            self._log(trace, "approval_held", choice, approver=sender)
            return

        decision = approval.decision
        invoice = self.store.get_invoice(business_id, decision.invoice_id) if decision.invoice_id else None
        applied = decision.action in MONEY_ACTIONS
        if applied and not self._still_fits(approval, invoice, trace, sender):
            return
        if applied and not self._within_bank_credit(approval, trace, sender):
            return
        # Claim only after our Approve won resolve_approval, so a lost race never strands the bank credit.
        if applied and not self._claim(approval, trace, sender):
            return
        if applied:
            try:
                invoice = self.store.apply_payment(
                    business_id, invoice.invoice_id, decision.amount, expected_balance=invoice.balance
                )
            except BalanceChangedError:
                self._refuse_stale(approval, self.store.get_invoice(business_id, invoice.invoice_id), trace, sender)
                return
        self._log(trace, "payment_applied" if applied else "approved", ApprovalStatus.APPROVED, approver=sender)

        if approval.customer_phone:
            body = self.replies.customer_reply(_untoned(decision), approval.language, invoice)
            self.messenger.send_text(approval.customer_phone, body)
            self._log(trace, "customer_reply", ApprovalStatus.APPROVED, approver=sender, message=body)

    def expire_approvals(self, business_id: str) -> None:
        rules = self.store.get_rules(business_id)
        if rules is None:
            return
        deadline = self.clock() - timedelta(minutes=rules.approval_timeout_minutes)
        for approval in self.store.pending_approvals(business_id):
            if approval.requested_at > deadline:
                continue
            if self.store.resolve_approval(approval.approval_id, ApprovalStatus.TIMED_OUT, "system"):
                self._log(_Trace.from_approval(approval), "approval_held", ApprovalStatus.TIMED_OUT)

    def _stored_credit(self, business_id: str, row: ExtractedPayment, trace: _Trace) -> ExtractedPayment | None:
        """The first stored bank record for the row's ref; None when the row contradicts it (logged, not acted on)."""
        credit = self.store.find_statement_credit(business_id, row.upi_ref) if row.upi_ref else None
        if credit is None:
            return row
        if _money(credit.amount) == _money(row.amount):
            return credit
        numbers = {"stored_amount": credit.amount, "uploaded_amount": row.amount, "row": row.model_dump(mode="json")}
        self._log(replace(trace, extracted_fields=numbers), "statement_credit_conflict")
        return None

    def _verify_against_statement(self, business_id: str, payment: ExtractedPayment) -> tuple[ExtractedPayment, dict]:
        """Attach the bank amount as statement_amount; the rule engine decides on a conflict. Approval still gates."""
        if not payment.upi_ref:
            return payment, {}
        credit = self.store.find_statement_credit(business_id, payment.upi_ref)
        if credit is None:
            return payment, {"statement_credit": None}
        fields = {"statement_credit": {"row": credit.model_dump(mode="json"), "amount": credit.amount}}
        if (
            payment.amount is not None
            and credit.amount is not None
            and round(payment.amount, 2) != round(credit.amount, 2)
        ):
            fields["statement_mismatch"] = (
                f"Customer said {payment.amount:.2f}; bank credit {payment.upi_ref} shows {credit.amount:.2f}."
            )
        verified = payment.model_copy(
            update={
                "amount": payment.amount if payment.amount is not None else credit.amount,
                "statement_amount": credit.amount,
                "payer_name": payment.payer_name or credit.payer_name,
            }
        )
        return verified, fields

    def _decide(
        self, payment: ExtractedPayment, rules: BusinessRules, trace: _Trace, extra_fields: dict | None = None
    ) -> tuple[Decision, MatchResult, Invoice | None]:
        open_invoices = self.store.open_invoices(rules.business_id)
        if trace.customer_id is not None and _invoice_by_ref(open_invoices, payment.invoice_ref):
            # An exact open invoice id outranks who the phone is on file as; the owner approval still gates money.
            extra_fields = (extra_fields or {}) | {"invoice_filter": "invoice_ref"}
        elif trace.customer_id is not None:
            open_invoices, invoice_filter = _senders_invoices(open_invoices, trace.customer_id)
            extra_fields = (extra_fields or {}) | {"invoice_filter": invoice_filter}
        trace.input_language = payment.language
        trace.extracted_fields = payment.model_dump(mode="json") | (extra_fields or {})
        self._log(trace, "extract")

        match = self.matcher.match(payment, open_invoices, rules)
        if match.best:
            trace.match_candidate, trace.match_confidence = match.best.invoice_id, match.best.score
        self._log(trace, "match")

        invoice = self.store.get_invoice(rules.business_id, match.best.invoice_id) if match.best else None
        decision = self.decider.decide(payment, match, invoice, rules, self.clock().date())
        trace.rule_applied, trace.rule_reason, trace.decision = decision.rule_applied, decision.reason, decision.action
        gated = decision.action != Action.ASK_CLARIFICATION and _needs_approval(decision)
        self._log(trace, "decide", ApprovalStatus.PENDING if gated else ApprovalStatus.NOT_REQUIRED)
        return decision, match, invoice

    def _request_approval(
        self,
        rules: BusinessRules,
        decision: Decision,
        payment: ExtractedPayment,
        invoice: Invoice | None,
        customer_phone: str | None,
        trace: _Trace,
    ) -> None:
        existing = self._pending_for_ref(rules.business_id, payment.upi_ref)
        same_request = (
            None if payment.upi_ref else self._pending_same_request(rules.business_id, decision, customer_phone)
        )
        if existing and not self._supersede(rules, existing, payment, customer_phone, trace):
            self._log_duplicate(trace, "duplicate_payment_ref", existing)
        elif same_request:
            self._log_duplicate(trace, "duplicate_request", same_request)
        elif not existing:
            self._create_approval(rules, decision, payment, invoice, customer_phone, trace)

    def _log_duplicate(self, trace: _Trace, step: str, existing: ApprovalRecord) -> None:
        duplicate = replace(
            trace, extracted_fields=trace.extracted_fields | {"existing_approval_id": existing.approval_id}
        )
        self._log(duplicate, step, ApprovalStatus.PENDING)

    def _create_approval(
        self,
        rules: BusinessRules,
        decision: Decision,
        payment: ExtractedPayment,
        invoice: Invoice | None,
        customer_phone: str | None,
        trace: _Trace,
    ) -> str | None:
        """Returns the new approval id, or None when the owner prompt could not be sent and the approval was closed."""
        prompt = self.replies.owner_approval_prompt(decision, payment, invoice)
        pending = PendingApproval(
            decision=decision,
            customer_phone=customer_phone,
            language=payment.language,
            input_type=trace.input_type,
            extracted_fields=trace.extracted_fields,
            match_confidence=trace.match_confidence,
            requested_at=self.clock(),
            payment_ref=payment.upi_ref,
        )
        approval_id = self.store.create_approval(rules.business_id, pending)
        try:
            self.messenger.send_approval_request(rules.owner_phone, approval_id, prompt)
        except Exception as exc:
            # Nobody may approve a prompt the owner never saw, including the bare "1" reply to the only pending one.
            self.store.resolve_approval(approval_id, ApprovalStatus.REJECTED, "system")
            error = {"approval_id": approval_id, "error": f"{type(exc).__name__}: {exc}"}
            failed = replace(trace, extracted_fields=trace.extracted_fields | error)
            self._log(failed, "approval_prompt_failed", ApprovalStatus.REJECTED, approver="system")
            return None
        self._log(trace, "approval_requested", ApprovalStatus.PENDING)
        return approval_id

    def _supersede(
        self,
        rules: BusinessRules,
        old: ApprovalRecord,
        payment: ExtractedPayment,
        customer_phone: str | None,
        trace: _Trace,
    ) -> bool:
        """Replace a pending approval for the same credit when the new input brings a different amount, the bank
        amount, or the customer behind a statement-row approval. Returns False (plain duplicate) otherwise."""
        old_payment = ExtractedPayment.model_validate(old.extracted_fields)
        old_customer, old_bank = _evidence(old_payment, old.input_type)
        new_customer, new_bank = _evidence(payment, trace.input_type)
        different_amount = _money(payment.amount) != _money(old_payment.amount)
        brings_bank = new_bank is not None and old_bank is None
        customer = new_customer if new_customer is not None else old_customer
        bank = new_bank if new_bank is not None else old_bank
        adds_evidence = (_money(customer), _money(bank)) != (_money(old_customer), _money(old_bank))
        new_amounts = (different_amount or brings_bank) and adds_evidence
        identifies_customer = customer_phone is not None and old.customer_phone is None
        if not (new_amounts or identifies_customer):
            return False

        # The customer's message carries language, invoice ref and raw text; a statement row only fills gaps.
        new_is_customer = trace.input_type != InputType.STATEMENT_ROW
        base = payment if new_is_customer or old.input_type == InputType.STATEMENT_ROW else old_payment
        other = old_payment if base is payment else payment
        merged = base.model_copy(
            update={
                "amount": customer if customer is not None else bank,
                "statement_amount": bank,
                "payer_name": base.payer_name or other.payer_name,
                "invoice_ref": base.invoice_ref or other.invoice_ref,
            }
        )
        merged_trace = _Trace(
            rules.business_id,
            customer_phone or old.customer_phone,
            trace.input_type if new_is_customer else old.input_type,
        )
        decision, _, invoice = self._decide(merged, rules, merged_trace, {"superseded_approval_id": old.approval_id})
        if decision.action == Action.ASK_CLARIFICATION or not _needs_approval(decision):
            return False  # keep the pending approval rather than drop the request with nothing to replace it
        if not self.store.resolve_approval(old.approval_id, ApprovalStatus.REJECTED, "system"):
            return False  # the owner answered it meanwhile; the claim guards money if both get approved

        new_id = self._create_approval(rules, decision, merged, invoice, merged_trace.customer_id, merged_trace)
        reason = "amount_evidence" if new_amounts else "customer_identified"
        ids = {"superseded_approval_id": old.approval_id, "approval_id": new_id, "reason": reason}
        superseded = replace(merged_trace, extracted_fields=merged_trace.extracted_fields | ids)
        self._log(superseded, "approval_superseded", ApprovalStatus.REJECTED, approver="system")
        if not new_amounts or new_id is None:
            return True  # same money with the customer to confirm to, or no new prompt reached the owner
        why = (
            f"customer said {_inr(customer)}, bank statement shows {_inr(bank)}"
            if customer is not None and bank is not None and _money(customer) != _money(bank)
            else f"new amount {_inr(merged.amount)}" + (f", bank statement shows {_inr(bank)}" if bank else "")
        )
        self.messenger.send_text(
            rules.owner_phone,
            f"Approval {old.approval_id} was replaced by {new_id} for UPI ref {payment.upi_ref}: {why}.",
        )
        return True

    def _senders_candidates(self, msg: InboundMessage, match: MatchResult) -> list[str]:
        """Only the sender's own invoices are named to them; anyone else's stay private."""
        sender = _phone(msg.sender_phone)
        if sender is None:
            return []
        invoices = (self.store.get_invoice(msg.business_id, c.invoice_id) for c in match.candidates)
        return [i.invoice_id for i in invoices if i is not None and i.customer_phone == sender]

    def _pending_for_ref(self, business_id: str, payment_ref: str | None) -> ApprovalRecord | None:
        if not payment_ref:
            return None
        return next((a for a in self.store.pending_approvals(business_id) if a.payment_ref == payment_ref), None)

    def _pending_same_request(
        self, business_id: str, decision: Decision, customer_phone: str | None
    ) -> ApprovalRecord | None:
        """A pending approval for the same invoice, amount and customer: the same claim sent again."""
        return next(
            (
                a
                for a in self.store.pending_approvals(business_id)
                if a.decision.invoice_id == decision.invoice_id
                and _money(a.decision.amount) == _money(decision.amount)
                and a.customer_phone == customer_phone
            ),
            None,
        )

    def _still_fits(self, approval: ApprovalRecord, invoice: Invoice | None, trace: _Trace, approver: str) -> bool:
        """The owner approved numbers from request time; apply them only if the invoice still says the same."""
        decision = approval.decision
        amount, balance = _money(decision.amount), invoice.balance if invoice else None
        is_open = invoice is not None and invoice.status != InvoiceStatus.PAID
        if is_open and amount is not None and balance is not None:
            if decision.action == Action.MARK_PAID and amount == balance:
                return True
            if decision.action == Action.MARK_PARTIAL and 0 < amount < balance:
                return True
        self._refuse_stale(approval, invoice, trace, approver)
        return False

    def _refuse_stale(self, approval: ApprovalRecord, invoice: Invoice | None, trace: _Trace, approver: str) -> None:
        decision = approval.decision
        balance = invoice.balance if invoice else None
        numbers = {
            "applied": False,
            "decision_action": decision.action,
            "decision_amount": decision.amount,
            "invoice_balance": balance,
            "invoice_status": invoice.status if invoice else None,
        }
        refused = replace(trace, extracted_fields=trace.extracted_fields | numbers)
        self._log(refused, "stale_decision", ApprovalStatus.APPROVED, approver=approver)
        now = f"its balance is now {_inr(balance)} ({invoice.status})" if invoice else "the invoice no longer exists"
        self.messenger.send_text(
            self._rules(approval.business_id).owner_phone,
            f"Not applied: {approval.approval_id} was for {_inr(decision.amount)} on {decision.invoice_id} but "
            f"{now}, so no payment was recorded.",
        )

    def _within_bank_credit(self, approval: ApprovalRecord, trace: _Trace, approver: str) -> bool:
        """Never apply more than the bank credited for this ref, whatever the decision says."""
        if not approval.payment_ref:
            return True
        credit = self.store.find_statement_credit(approval.business_id, approval.payment_ref)
        amount = approval.decision.amount
        if credit is None or credit.amount is None or _money(amount) <= _money(credit.amount):
            return True
        numbers = {"applied": False, "decision_amount": amount, "bank_credit_amount": credit.amount}
        refused = replace(trace, extracted_fields=trace.extracted_fields | numbers)
        self._log(refused, "amount_exceeds_bank_credit", ApprovalStatus.APPROVED, approver=approver)
        self.messenger.send_text(
            self._rules(approval.business_id).owner_phone,
            f"Not applied: {approval.approval_id} is for {_inr(amount)} but the bank credit for UPI ref "
            f"{approval.payment_ref} is {_inr(credit.amount)}, so no payment was recorded.",
        )
        return False

    def _claim(self, approval: ApprovalRecord, trace: _Trace, approver: str) -> bool:
        """Bind the bank credit to this APPROVED approval before money moves. A credit applied elsewhere is refused."""
        if not approval.payment_ref:
            return True
        if self.store.claim_payment_ref(approval.business_id, approval.payment_ref, approval.approval_id):
            return True
        # The approval stays APPROVED (the owner did approve), but no money moved; the log says so.
        refused = replace(trace, extracted_fields=trace.extracted_fields | {"applied": False})
        self._log(refused, "payment_ref_already_applied", ApprovalStatus.APPROVED, approver=approver)
        self.messenger.send_text(
            self._rules(approval.business_id).owner_phone,
            f"Not applied: UPI ref {approval.payment_ref} is already applied to another approval, "
            f"so {approval.approval_id} recorded no payment.",
        )
        return False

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


def _phone(raw: str) -> str | None:
    try:
        return normalise_phone(raw)
    except ValueError:
        return None


def _senders_invoices(open_invoices: list[Invoice], sender_phone: str) -> tuple[list[Invoice], str]:
    """Narrow matching to the sender's open invoices when their phone identifies exactly one customer."""
    phone = _phone(sender_phone)
    theirs = [i for i in open_invoices if phone and i.customer_phone == phone]
    if not theirs:
        return open_invoices, "sender_unknown"
    if len({i.customer_name for i in theirs}) > 1:
        return open_invoices, "sender_several_customers"
    return theirs, "sender_customer"


def _invoice_by_ref(open_invoices: list[Invoice], invoice_ref: str | None) -> Invoice | None:
    """The open invoice whose id is the ref, compared like SieMatcher's exact path."""
    ref = (invoice_ref or "").strip().casefold()
    return next((i for i in open_invoices if ref and i.invoice_id.casefold() == ref), None)


def _has_payment_details(payment: ExtractedPayment) -> bool:
    """Blank strings and a zero amount count as missing."""
    return any((payment.amount, payment.invoice_ref, payment.upi_ref, payment.payer_name))


def _needs_approval(decision: Decision) -> bool:
    return decision.requires_approval or decision.action in MONEY_ACTIONS


def _evidence(payment: ExtractedPayment, input_type: InputType) -> tuple[float | None, float | None]:
    """(customer amount, bank amount). A statement row's own amount is the bank amount."""
    if input_type == InputType.STATEMENT_ROW:
        return None, payment.amount
    return payment.amount, payment.statement_amount


def _money(amount: float | None) -> float | None:
    return round(amount, 2) if amount is not None else None


def _inr(amount: float | None) -> str:
    """Indian grouping, paise only when not whole: 150000 -> ₹1,50,000, 1234.5 -> ₹1,234.50."""
    if amount is None:
        return "no amount"
    rupees, paise = divmod(round(abs(amount) * 100), 100)
    head, tail = str(rupees)[:-3], str(rupees)[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    sign = "-" if amount < 0 else ""
    return f"{sign}₹{','.join([*groups, tail])}" + (f".{paise:02d}" if paise else "")


def _untoned(decision: Decision) -> Decision:
    """Reminder tone belongs to reminders only; replies and confirmations never carry it."""
    return decision.model_copy(update={"reminder_tone": None})
