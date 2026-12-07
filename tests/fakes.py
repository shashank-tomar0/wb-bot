"""In-memory fakes for every port in app/ports.py. Lanes test against these, never against each other's code."""

from __future__ import annotations

import itertools

from app.domain import (
    ApprovalRecord,
    ApprovalStatus,
    BalanceChangedError,
    BusinessRules,
    Decision,
    ExtractedPayment,
    Invoice,
    InvoiceStatus,
    Language,
    LogRecord,
    MatchCandidate,
    MatchResult,
    PendingApproval,
)


class FakeExtractor:
    def __init__(self, result: ExtractedPayment):
        self.result = result
        self.calls: list[str] = []

    def extract(self, text: str) -> ExtractedPayment:
        self.calls.append(text)
        return self.result.model_copy(update={"raw_text": text})


class FakeTranscriber:
    def __init__(self, transcript: str):
        self.transcript = transcript

    def transcribe(self, audio: bytes, content_type: str) -> str:
        return self.transcript


class FakeMatcher:
    def __init__(self, scores: dict[str, float], confident: bool):
        self.scores = scores
        self.confident = confident

    def match(self, payment: ExtractedPayment, open_invoices: list[Invoice], rules: BusinessRules) -> MatchResult:
        cands = sorted((MatchCandidate(invoice_id=k, score=v) for k, v in self.scores.items()), key=lambda c: -c.score)
        return MatchResult(best=cands[0] if cands else None, candidates=cands, confident=self.confident)


class FakeMessenger:
    def __init__(self):
        self.sent: list[dict] = []

    def send_text(self, to: str, body: str) -> str:
        self.sent.append({"to": to, "body": body, "kind": "text"})
        return f"SM{len(self.sent)}"

    def send_approval_request(self, to: str, approval_id: str, body: str) -> str:
        self.sent.append({"to": to, "body": body, "kind": "approval", "approval_id": approval_id})
        return f"SM{len(self.sent)}"

    def download_media(self, url: str) -> bytes:
        return b"audio"


class FakeStore:
    def __init__(self):
        self.rules: dict[str, BusinessRules] = {}
        self.invoices: dict[tuple[str, str], Invoice] = {}
        self.approvals: dict[str, dict] = {}
        self.log: list[LogRecord] = []
        self.seen: set[str] = set()
        self.credits: dict[tuple[str, str], ExtractedPayment] = {}
        self.claims: dict[tuple[str, str], str] = {}
        self.outbox: list[dict] = []
        self.chats: list[dict] = []
        self._ids = itertools.count(1)

    def get_rules(self, business_id):
        return self.rules.get(business_id)

    def save_rules(self, rules):
        self.rules[rules.business_id] = rules

    def upsert_invoices(self, business_id, invoices):
        for inv in invoices:
            self.invoices[(business_id, inv.invoice_id)] = inv

    def open_invoices(self, business_id):
        return [i for (b, _), i in self.invoices.items() if b == business_id and i.status != InvoiceStatus.PAID]

    def get_invoice(self, business_id, invoice_id):
        return self.invoices.get((business_id, invoice_id))

    def apply_payment(self, business_id, invoice_id, amount, *, expected_balance=None):
        inv = self.invoices[(business_id, invoice_id)]
        if expected_balance is not None and round(inv.balance, 2) != round(expected_balance, 2):
            raise BalanceChangedError(f"{invoice_id}: balance {inv.balance} != expected {expected_balance}")
        paid = round(inv.amount_paid + amount, 2)
        status = InvoiceStatus.PAID if paid >= round(inv.amount_due, 2) else InvoiceStatus.PARTIAL
        inv = inv.model_copy(update={"amount_paid": paid, "status": status})
        self.invoices[(business_id, invoice_id)] = inv
        return inv

    def create_approval(self, business_id, approval: PendingApproval) -> str:
        aid = f"apr_{next(self._ids)}"
        self.approvals[aid] = ApprovalRecord(approval_id=aid, business_id=business_id, **approval.model_dump())
        return aid

    def get_approval(self, approval_id):
        return self.approvals.get(approval_id)

    def resolve_approval(self, approval_id, status, approver) -> bool:
        rec = self.approvals.get(approval_id)
        if rec is None or rec.status != ApprovalStatus.PENDING:
            return False
        self.approvals[approval_id] = rec.model_copy(update={"status": status, "approver": approver})
        return True

    def pending_approvals(self, business_id):
        return [
            a for a in self.approvals.values() if a.business_id == business_id and a.status == ApprovalStatus.PENDING
        ]

    def mark_inbound_seen(self, message_sid):
        if message_sid in self.seen:
            return False
        self.seen.add(message_sid)
        return True

    def save_statement_credits(self, business_id, credits):
        for c in credits:
            if c.upi_ref:
                self.credits.setdefault((business_id, c.upi_ref), c)

    def find_statement_credit(self, business_id, upi_ref):
        return self.credits.get((business_id, upi_ref))

    def claim_payment_ref(self, business_id, payment_ref, approval_id):
        key = (business_id, payment_ref)
        holder = self.approvals.get(self.claims.get(key, ""))
        dead = (ApprovalStatus.REJECTED, ApprovalStatus.NEEDS_INFO, ApprovalStatus.TIMED_OUT)
        if key not in self.claims or (holder is not None and holder.status in dead):
            self.claims[key] = approval_id
        return self.claims[key] == approval_id

    def enqueue_outbound(self, business_id, to, body, kind, approval_id=None):
        self.outbox.append(
            {
                "business_id": business_id,
                "to": to,
                "body": body,
                "kind": kind,
                "approval_id": approval_id,
                "created_at": None,
            }
        )

    def take_outbound(self, business_id, to):
        mine = [m for m in self.outbox if m["business_id"] == business_id and m["to"] == to]
        self.outbox = [m for m in self.outbox if m not in mine]
        return [m["body"] for m in mine]

    def outbound(self, business_id, to=None):
        return [m for m in self.outbox if m["business_id"] == business_id and (to is None or m["to"] == to)]

    def record_chat(self, business_id, phone, direction, body, kind="text"):
        self.chats.append(
            {
                "business_id": business_id,
                "phone": phone,
                "direction": direction,
                "body": body,
                "kind": kind,
                "created_at": None,
            }
        )

    def chat(self, business_id, phone=None):
        return [
            {k: v for k, v in m.items() if k != "business_id"}
            for m in self.chats
            if m["business_id"] == business_id and (phone is None or m["phone"] == phone)
        ]

    def append_log(self, record):
        self.log.append(record)

    def logs(self, business_id):
        return [r for r in self.log if r.business_id == business_id]


class FakeDecisionEngine:
    def __init__(self, decision: Decision):
        self.decision = decision

    def decide(self, payment, match, invoice, rules, today) -> Decision:
        return self.decision


class FakeReplyWriter:
    def customer_reply(self, decision: Decision, language: Language, invoice, candidates=None) -> str:
        suffix = f" {','.join(candidates)}" if candidates else ""
        return f"[{language}] {decision.action}{suffix}"

    def pending_acknowledgement(self, language: Language, invoice=None) -> str:
        return f"[{language}] checking"

    def voice_unavailable(self, language: Language) -> str:
        return f"[{language}] voice unavailable, please type"

    def owner_approval_prompt(self, decision: Decision, payment, invoice) -> str:
        return f"approve {decision.action} {decision.invoice_id} {decision.amount}?"
