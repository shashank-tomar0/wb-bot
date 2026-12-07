"""Deterministic payment decisions over the stored business rules. Pure: no I/O, no models."""

from __future__ import annotations

from datetime import date, timedelta

from app.domain import Action, BusinessRules, Decision, ExtractedPayment, Invoice, MatchResult, Tone

_TONES = [Tone.FRIENDLY, Tone.FIRM, Tone.ESCALATED, Tone.FINAL]


def reminder_tone(invoice: Invoice, thresholds: list[int], today: date) -> Tone:
    days_overdue = (today - (invoice.due_date + timedelta(days=invoice.credit_term_days))).days
    reached = sum(1 for t in thresholds if days_overdue >= t)
    return _TONES[min(reached, len(_TONES) - 1)]


class RuleEngine:
    def decide(
        self,
        payment: ExtractedPayment,
        match: MatchResult,
        invoice: Invoice | None,
        rules: BusinessRules,
        today: date,
    ) -> Decision:
        amount = payment.amount
        if invoice is None:
            return Decision(
                action=Action.ASK_CLARIFICATION,
                invoice_id=None,
                amount=amount,
                requires_approval=False,
                rule_applied="no_invoice_ask",
                reason="No open invoice found for this payment.",
            )
        if not match.confident:
            score = f"{match.best.score:.2f}" if match.best else "none"
            return Decision(
                action=Action.ASK_CLARIFICATION,
                invoice_id=None,  # never hand a guessed invoice downstream
                amount=amount,
                requires_approval=False,
                rule_applied="low_confidence_ask",
                reason=f"Match score {score} is below {rules.match_confidence_threshold:.2f} or not clearly ahead.",
            )

        balance = invoice.balance
        paid = round(amount, 2) if amount is not None else None
        bank = round(payment.statement_amount, 2) if payment.statement_amount is not None else None
        if bank is not None and paid is not None and bank != paid:
            action, rule = Action.FLAG_MISMATCH, "statement_amount_conflict"
            reason = (
                f"Customer said {paid:.2f} but the bank statement shows {bank:.2f} "
                f"for {invoice.invoice_id} (balance {balance:.2f})."
            )
            amount = payment.statement_amount
        elif paid is None:
            action, rule = Action.FLAG_MISMATCH, "missing_amount_mismatch"
            reason = f"No payment amount found for {invoice.invoice_id} (balance {balance:.2f})."
        elif paid <= 0:
            action, rule = Action.FLAG_MISMATCH, "non_positive_amount_mismatch"
            reason = f"Paid amount {paid:.2f} is not positive for {invoice.invoice_id} (balance {balance:.2f})."
        elif paid == balance:
            action, rule = Action.MARK_PAID, "exact_match_close"
            reason = f"Paid {paid:.2f} equals balance {balance:.2f} on {invoice.invoice_id}."
        elif paid < balance:
            action, rule = Action.MARK_PARTIAL, "partial_payment_hold"
            reason = (
                f"Paid {paid:.2f} of balance {balance:.2f} on {invoice.invoice_id}; "
                f"{balance - paid:.2f} remains, holding for approval."
            )
        else:
            action, rule = Action.FLAG_MISMATCH, "overpayment_mismatch"
            reason = f"Paid {paid:.2f} exceeds balance {balance:.2f} on {invoice.invoice_id} by {paid - balance:.2f}."

        return Decision(
            action=action,
            invoice_id=invoice.invoice_id,
            amount=amount,
            requires_approval=True,
            rule_applied=rule,
            reason=reason,
            # A closed invoice has nothing left to chase.
            reminder_tone=None
            if action == Action.MARK_PAID
            else reminder_tone(invoice, rules.escalation_thresholds_days, today),
        )
