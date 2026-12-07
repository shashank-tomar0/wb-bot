"""Seams between slices. Each Protocol has exactly one production adapter (one lane) and a fake in tests/fakes.py."""

from __future__ import annotations

from datetime import date
from typing import Protocol

from app.domain import (
    ApprovalRecord,
    ApprovalStatus,
    BusinessRules,
    Decision,
    ExtractedPayment,
    Invoice,
    Language,
    LogRecord,
    MatchResult,
    PendingApproval,
)


class PaymentExtractor(Protocol):
    """SIE `extract`: amount, invoice ref, UPI ref, payer, date, language from free text."""

    def extract(self, text: str) -> ExtractedPayment: ...


class Transcriber(Protocol):
    """SIE speech-to-text for voice notes."""

    def transcribe(self, audio: bytes, content_type: str) -> str: ...


class InvoiceMatcher(Protocol):
    """SIE `encode` + `score`: rank open invoices for an extracted payment."""

    def match(self, payment: ExtractedPayment, open_invoices: list[Invoice], rules: BusinessRules) -> MatchResult: ...


class Messenger(Protocol):
    def send_text(self, to: str, body: str) -> str: ...

    def send_approval_request(self, to: str, approval_id: str, body: str) -> str:
        """Send Approve / Reject / Needs info quick-reply buttons. Returns provider message id."""
        ...

    def download_media(self, url: str) -> bytes: ...


class Store(Protocol):
    def get_rules(self, business_id: str) -> BusinessRules | None: ...
    def save_rules(self, rules: BusinessRules) -> None: ...
    def upsert_invoices(self, business_id: str, invoices: list[Invoice]) -> None: ...
    def open_invoices(self, business_id: str) -> list[Invoice]: ...
    def get_invoice(self, business_id: str, invoice_id: str) -> Invoice | None: ...
    def apply_payment(
        self, business_id: str, invoice_id: str, amount: float, *, expected_balance: float | None = None
    ) -> Invoice:
        """Atomic increment of amount_paid, rounded to 2 decimals; PAID when balance reaches 0. KeyError if unknown.

        With `expected_balance`, the check and the increment happen in one transaction: if the current balance differs
        (2 decimals), nothing changes and BalanceChangedError is raised.
        """
        ...

    def create_approval(self, business_id: str, approval: PendingApproval) -> str: ...
    def get_approval(self, approval_id: str) -> ApprovalRecord | None: ...
    def resolve_approval(self, approval_id: str, status: ApprovalStatus, approver: str) -> bool:
        """Atomically move a PENDING approval to `status`. Returns False if it was not pending (or unknown)."""
        ...

    def pending_approvals(self, business_id: str) -> list[ApprovalRecord]: ...
    def mark_inbound_seen(self, message_sid: str) -> bool:
        """Record a provider message id. True the first time, False for a retry/duplicate. Survives restarts."""
        ...

    def save_statement_credits(self, business_id: str, credits: list[ExtractedPayment]) -> None:
        """Keep statement credit rows so a customer's UPI ref can be checked against the bank record.

        An existing credit for the same business + ref is never replaced: the first bank record is the evidence.
        """
        ...

    def find_statement_credit(self, business_id: str, upi_ref: str) -> ExtractedPayment | None: ...

    def claim_payment_ref(self, business_id: str, payment_ref: str, approval_id: str) -> bool:
        """Atomically bind a bank credit to one approval.

        True if newly claimed, already claimed by this approval, or the current holder ended without applying money
        (REJECTED, NEEDS_INFO, TIMED_OUT), in which case it is taken over.
        """
        ...

    def enqueue_outbound(self, business_id: str, to: str, body: str, kind: str, approval_id: str | None = None) -> None:
        """Hold a message for a channel that cannot push (Twilio trial). `kind` is "text" or "approval"."""
        ...

    def take_outbound(self, business_id: str, to: str) -> list[str]:
        """Atomically remove and return every held message for `to`, oldest first (delivered as a TwiML reply)."""
        ...

    def outbound(self, business_id: str, to: str | None = None) -> list[dict]:
        """Held messages, oldest first: {to, body, kind, approval_id, created_at}. Read-only, for the dashboard."""
        ...

    def record_chat(self, business_id: str, phone: str, direction: str, body: str, kind: str = "text") -> None:
        """One line of a conversation for the web chat view.

        direction is "in" (customer/owner -> bot) or "out" (bot -> them); kind is "text", "voice" or "approval";
        `phone` is E.164 without the whatsapp: prefix.
        """
        ...

    def chat(self, business_id: str, phone: str | None = None) -> list[dict]:
        """Conversation lines, oldest first: {phone, direction, body, kind, created_at}. All phones if phone is None."""
        ...

    def append_log(self, record: LogRecord) -> None: ...
    def logs(self, business_id: str) -> list[LogRecord]: ...


class DecisionEngine(Protocol):
    """Pure rule evaluation over the stored rules JSON. Production impl: app.rules.RuleEngine."""

    def decide(
        self,
        payment: ExtractedPayment,
        match: MatchResult,
        invoice: Invoice | None,
        rules: BusinessRules,
        today: date,
    ) -> Decision: ...


class ReplyWriter(Protocol):
    """Customer and owner message text in the customer's language. Production impl: app.replies.Replies."""

    def customer_reply(
        self, decision: Decision, language: Language, invoice: Invoice | None, candidates: list[str] | None = None
    ) -> str: ...

    def pending_acknowledgement(self, language: Language, invoice: Invoice | None = None) -> str: ...

    def voice_unavailable(self, language: Language) -> str: ...

    def owner_approval_prompt(self, decision: Decision, payment: ExtractedPayment, invoice: Invoice | None) -> str: ...
