from datetime import date, timedelta

import pytest

from app.domain import (
    Action,
    BusinessRules,
    ExtractedPayment,
    Invoice,
    MatchCandidate,
    MatchResult,
    Tone,
)
from app.rules import RuleEngine

TODAY = date(2025, 3, 31)
RULES = BusinessRules(business_id="b1", owner_phone="+910000000000")


def invoice(amount_due=10000.0, amount_paid=0.0, days_overdue=0, credit_term_days=30) -> Invoice:
    due = TODAY - timedelta(days=days_overdue + credit_term_days)
    return Invoice(
        invoice_id="INV-1",
        customer_name="Sharma Traders",
        amount_due=amount_due,
        amount_paid=amount_paid,
        due_date=due,
        credit_term_days=credit_term_days,
    )


def match(confident=True) -> MatchResult:
    best = MatchCandidate(invoice_id="INV-1", score=0.9 if confident else 0.5)
    return MatchResult(best=best, candidates=[best], confident=confident)


def decide(amount, inv=None, confident=True, rules=RULES):
    inv = invoice() if inv is None else inv
    return RuleEngine().decide(ExtractedPayment(amount=amount), match(confident), inv, rules, TODAY)


@pytest.mark.parametrize(
    ("amount", "inv", "action", "rule"),
    [
        (10000.0, invoice(), Action.MARK_PAID, "exact_match_close"),
        (6000.0, invoice(amount_paid=4000.0), Action.MARK_PAID, "exact_match_close"),
        (0.1 + 0.2, invoice(amount_due=0.3), Action.MARK_PAID, "exact_match_close"),
        (6000.0, invoice(), Action.MARK_PARTIAL, "partial_payment_hold"),
        (0.01, invoice(), Action.MARK_PARTIAL, "partial_payment_hold"),
        (10000.01, invoice(), Action.FLAG_MISMATCH, "overpayment_mismatch"),
        (None, invoice(), Action.FLAG_MISMATCH, "missing_amount_mismatch"),
        (0.0, invoice(), Action.FLAG_MISMATCH, "non_positive_amount_mismatch"),
        (-50.0, invoice(), Action.FLAG_MISMATCH, "non_positive_amount_mismatch"),
    ],
)
def test_confident_match_actions_all_require_approval(amount, inv, action, rule):
    d = decide(amount, inv)
    assert (d.action, d.rule_applied, d.requires_approval) == (action, rule, True)
    assert d.invoice_id == "INV-1"
    assert d.amount == amount


def test_low_confidence_asks_customer_without_approval():
    d = decide(10000.0, confident=False)
    assert (d.action, d.rule_applied, d.requires_approval) == (Action.ASK_CLARIFICATION, "low_confidence_ask", False)
    assert d.invoice_id is None
    assert d.reminder_tone is None


def test_missing_invoice_asks_customer_without_approval():
    d = RuleEngine().decide(ExtractedPayment(amount=500.0), match(), None, RULES, TODAY)
    assert (d.action, d.rule_applied, d.requires_approval) == (Action.ASK_CLARIFICATION, "no_invoice_ask", False)
    assert d.invoice_id is None
    assert d.reminder_tone is None


def test_exact_match_requires_approval_even_when_auto_confirm_enabled():
    rules = RULES.model_copy(update={"auto_confirm_exact_match": True})
    assert decide(10000.0, rules=rules).requires_approval is True


@pytest.mark.parametrize(
    ("amount", "inv", "numbers"),
    [
        (10000.0, invoice(), ["10000.00"]),
        (6000.0, invoice(), ["6000.00", "10000.00", "4000.00"]),
        (12000.0, invoice(), ["12000.00", "10000.00"]),
        (-50.0, invoice(), ["-50.00", "10000.00"]),
    ],
)
def test_reason_names_the_numbers(amount, inv, numbers):
    d = decide(amount, inv)
    for n in numbers:
        assert n in d.reason


def test_mark_paid_has_no_reminder_tone():
    d = decide(10000.0, invoice(days_overdue=45))
    assert d.action == Action.MARK_PAID
    assert d.reminder_tone is None


@pytest.mark.parametrize(
    ("amount", "action"),
    [(6000.0, Action.MARK_PARTIAL), (12000.0, Action.FLAG_MISMATCH), (None, Action.FLAG_MISMATCH)],
)
def test_partial_and_mismatch_keep_reminder_tone(amount, action):
    d = decide(amount, invoice(days_overdue=45))
    assert d.action == action
    assert d.reminder_tone == Tone.FINAL


@pytest.mark.parametrize(
    ("days_overdue", "tone"),
    [
        (-5, Tone.FRIENDLY),
        (0, Tone.FRIENDLY),
        (14, Tone.FRIENDLY),
        (15, Tone.FIRM),
        (29, Tone.FIRM),
        (30, Tone.ESCALATED),
        (44, Tone.ESCALATED),
        (45, Tone.FINAL),
        (200, Tone.FINAL),
    ],
)
def test_reminder_tone_escalates_at_thresholds(days_overdue, tone):
    assert decide(6000.0, invoice(days_overdue=days_overdue)).reminder_tone == tone


def test_reminder_tone_counts_credit_terms_from_due_date():
    inv = invoice(days_overdue=15, credit_term_days=0).model_copy(update={"credit_term_days": 10})
    assert decide(6000.0, inv).reminder_tone == Tone.FRIENDLY


def test_reminder_tone_uses_custom_thresholds():
    rules = RULES.model_copy(update={"escalation_thresholds_days": [20, 7]})
    assert decide(6000.0, invoice(days_overdue=7), rules=rules).reminder_tone == Tone.FIRM
    assert decide(6000.0, invoice(days_overdue=20), rules=rules).reminder_tone == Tone.ESCALATED


def decide_verified(amount, statement_amount, inv=None, confident=True):
    inv = invoice() if inv is None else inv
    payment = ExtractedPayment(amount=amount, statement_amount=statement_amount)
    return RuleEngine().decide(payment, match(confident), inv, RULES, TODAY)


@pytest.mark.parametrize(
    ("amount", "statement_amount"),
    [(10000.0, 6000.0), (6000.0, 10000.0), (10000.0, 9999.99), (12000.0, 10000.0)],
)
def test_statement_amount_conflict_flags_with_bank_amount(amount, statement_amount):
    d = decide_verified(amount, statement_amount)
    assert (d.action, d.rule_applied, d.requires_approval) == (Action.FLAG_MISMATCH, "statement_amount_conflict", True)
    assert d.invoice_id == "INV-1"
    assert d.amount == statement_amount
    assert f"{amount:.2f}" in d.reason
    assert f"{statement_amount:.2f}" in d.reason


@pytest.mark.parametrize(
    ("amount", "statement_amount", "action", "rule"),
    [
        (10000.0, 10000.0, Action.MARK_PAID, "exact_match_close"),
        (0.1 + 0.2 + 5999.7, 6000.0, Action.MARK_PARTIAL, "partial_payment_hold"),
        (12000.0, 12000.0, Action.FLAG_MISMATCH, "overpayment_mismatch"),
    ],
)
def test_statement_amount_agreeing_to_the_paisa_is_no_conflict(amount, statement_amount, action, rule):
    d = decide_verified(amount, statement_amount)
    assert (d.action, d.rule_applied) == (action, rule)


def test_low_confidence_ask_wins_over_statement_conflict():
    d = decide_verified(10000.0, 6000.0, confident=False)
    assert (d.action, d.rule_applied, d.invoice_id) == (Action.ASK_CLARIFICATION, "low_confidence_ask", None)


def test_statement_conflict_keeps_reminder_tone():
    d = decide_verified(10000.0, 6000.0, inv=invoice(days_overdue=45))
    assert d.reminder_tone == Tone.FINAL
