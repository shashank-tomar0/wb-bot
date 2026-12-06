"""SQLite adapter for ports.Store. Rows hold pydantic JSON so the domain models stay the single schema."""

from __future__ import annotations

import sqlite3
import uuid

from app.domain import ApprovalStatus, BusinessRules, Decision, Invoice, InvoiceStatus, LogRecord

SCHEMA = """
CREATE TABLE IF NOT EXISTS rules (
    business_id TEXT PRIMARY KEY,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS invoices (
    business_id TEXT NOT NULL,
    invoice_id TEXT NOT NULL,
    status TEXT NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (business_id, invoice_id)
);
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    business_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    customer_phone TEXT NOT NULL,
    language TEXT NOT NULL,
    status TEXT NOT NULL,
    approver TEXT
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id TEXT NOT NULL,
    data TEXT NOT NULL
);
"""


class SqliteStore:
    def __init__(self, path: str):
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)

    def get_rules(self, business_id: str) -> BusinessRules | None:
        row = self._conn.execute("SELECT data FROM rules WHERE business_id = ?", (business_id,)).fetchone()
        return BusinessRules.model_validate_json(row["data"]) if row else None

    def save_rules(self, rules: BusinessRules) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO rules (business_id, data) VALUES (?, ?)",
                (rules.business_id, rules.model_dump_json()),
            )

    def upsert_invoices(self, business_id: str, invoices: list[Invoice]) -> None:
        with self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO invoices (business_id, invoice_id, status, data) VALUES (?, ?, ?, ?)",
                [(business_id, inv.invoice_id, inv.status.value, inv.model_dump_json()) for inv in invoices],
            )

    def open_invoices(self, business_id: str) -> list[Invoice]:
        rows = self._conn.execute(
            "SELECT data FROM invoices WHERE business_id = ? AND status != ? ORDER BY rowid",
            (business_id, InvoiceStatus.PAID.value),
        ).fetchall()
        return [Invoice.model_validate_json(r["data"]) for r in rows]

    def get_invoice(self, business_id: str, invoice_id: str) -> Invoice | None:
        row = self._conn.execute(
            "SELECT data FROM invoices WHERE business_id = ? AND invoice_id = ?", (business_id, invoice_id)
        ).fetchone()
        return Invoice.model_validate_json(row["data"]) if row else None

    def apply_payment(self, business_id: str, invoice_id: str, amount: float) -> Invoice:
        with self._conn:
            inv = self.get_invoice(business_id, invoice_id)
            if inv is None:
                raise KeyError((business_id, invoice_id))
            paid = round(inv.amount_paid + amount, 2)
            status = InvoiceStatus.PAID if paid >= inv.amount_due else InvoiceStatus.PARTIAL
            inv = inv.model_copy(update={"amount_paid": paid, "status": status})
            self._conn.execute(
                "UPDATE invoices SET status = ?, data = ? WHERE business_id = ? AND invoice_id = ?",
                (status.value, inv.model_dump_json(), business_id, invoice_id),
            )
        return inv

    def create_approval(self, business_id: str, decision: Decision, customer_phone: str, language: str) -> str:
        approval_id = f"apr_{uuid.uuid4().hex[:12]}"
        with self._conn:
            self._conn.execute(
                "INSERT INTO approvals (approval_id, business_id, decision, customer_phone, language, status)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    approval_id,
                    business_id,
                    decision.model_dump_json(),
                    customer_phone,
                    language,
                    ApprovalStatus.PENDING.value,
                ),
            )
        return approval_id

    def get_approval(self, approval_id: str) -> dict | None:
        row = self._conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        return _approval(row) if row else None

    def set_approval_status(self, approval_id: str, status: ApprovalStatus, approver: str) -> None:
        with self._conn:
            self._conn.execute(
                "UPDATE approvals SET status = ?, approver = ? WHERE approval_id = ?",
                (status.value, approver, approval_id),
            )

    def pending_approvals(self, business_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT * FROM approvals WHERE business_id = ? AND status = ? ORDER BY rowid",
            (business_id, ApprovalStatus.PENDING.value),
        ).fetchall()
        return [_approval(r) for r in rows]

    def append_log(self, record: LogRecord) -> None:
        with self._conn:
            self._conn.execute(
                "INSERT INTO audit_log (business_id, data) VALUES (?, ?)",
                (record.business_id, record.model_dump_json()),
            )

    def logs(self, business_id: str) -> list[LogRecord]:
        rows = self._conn.execute(
            "SELECT data FROM audit_log WHERE business_id = ? ORDER BY id", (business_id,)
        ).fetchall()
        return [LogRecord.model_validate_json(r["data"]) for r in rows]


def _approval(row: sqlite3.Row) -> dict:
    return {
        "approval_id": row["approval_id"],
        "business_id": row["business_id"],
        "decision": Decision.model_validate_json(row["decision"]),
        "customer_phone": row["customer_phone"],
        "language": row["language"],
        "status": ApprovalStatus(row["status"]),
        "approver": row["approver"],
    }
