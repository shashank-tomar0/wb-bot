from datetime import UTC, datetime

from app.domain import Action, ApprovalStatus, Decision, InputType, Language, PendingApproval
from tests.fakes import FakeStore


def approval(store: FakeStore) -> str:
    decision = Decision(
        action=Action.MARK_PAID, invoice_id="INV-1", amount=1.0, requires_approval=True, rule_applied="r", reason="r"
    )
    return store.create_approval(
        "b",
        PendingApproval(
            decision=decision,
            customer_phone=None,
            language=Language.ENGLISH,
            input_type=InputType.TEXT,
            extracted_fields={},
            match_confidence=1.0,
            requested_at=datetime.now(UTC),
            payment_ref="r1",
        ),
    )


def test_claim_taken_over_only_from_dead_approvals():
    store = FakeStore()
    first, second, third = approval(store), approval(store), approval(store)
    assert store.claim_payment_ref("b", "r1", first)
    assert not store.claim_payment_ref("b", "r1", second)
    store.resolve_approval(first, ApprovalStatus.REJECTED, "owner")
    assert store.claim_payment_ref("b", "r1", second)
    store.resolve_approval(second, ApprovalStatus.APPROVED, "owner")
    assert not store.claim_payment_ref("b", "r1", third)
