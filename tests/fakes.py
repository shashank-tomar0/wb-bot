"""In-memory fakes for every port in app/ports.py. Lanes test against these, never against each other's code."""

from __future__ import annotations

import itertools

from app.domain import (
    ApprovalStatus,
    BusinessRules,
    Decision,
    ExtractedPayment,
    Invoice,
    InvoiceStatus,
    Language,
    LogRecord,
    MatchCandidate,
    MatchResult,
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

    def apply_payment(self, business_id, invoice_id, amount):
        inv = self.invoices[(business_id, invoice_id)]
        paid = inv.amount_paid + amount
        status = InvoiceStatus.PAID if paid >= inv.amount_due else InvoiceStatus.PARTIAL
        inv = inv.model_copy(update={"amount_paid": paid, "status": status})
        self.invoices[(business_id, invoice_id)] = inv
        return inv

    def create_approval(self, business_id, decision: Decision, customer_phone, language):
        aid = f"apr_{next(self._ids)}"
        self.approvals[aid] = {
            "approval_id": aid,
            "business_id": business_id,
            "decision": decision,
            "customer_phone": customer_phone,
            "language": language,
            "status": ApprovalStatus.PENDING,
            "approver": None,
        }
        return aid

    def get_approval(self, approval_id):
        return self.approvals.get(approval_id)

    def set_approval_status(self, approval_id, status, approver):
        self.approvals[approval_id].update(status=status, approver=approver)

    def pending_approvals(self, business_id):
        return [
            a
            for a in self.approvals.values()
            if a["business_id"] == business_id and a["status"] == ApprovalStatus.PENDING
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
    def customer_reply(self, decision: Decision, language: Language, invoice) -> str:
        return f"[{language}] {decision.action}"

    def owner_approval_prompt(self, decision: Decision, payment, invoice) -> str:
        return f"approve {decision.action} {decision.invoice_id} {decision.amount}?"
