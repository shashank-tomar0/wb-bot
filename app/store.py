"""SQLite adapter for ports.Store. Rows hold pydantic JSON so the domain models stay the single schema."""

from __future__ import annotations

import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from app.domain import (
    ApprovalRecord,
    ApprovalStatus,
    BalanceChangedError,
    BusinessRules,
    ExtractedPayment,
    Invoice,
    InvoiceStatus,
    LogRecord,
    PendingApproval,
)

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
    status TEXT NOT NULL,
    approver TEXT,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS approvals_business_status ON approvals (business_id, status);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inbound_seen (
    message_sid TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS statement_credits (
    business_id TEXT NOT NULL,
    upi_ref TEXT NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (business_id, upi_ref)
);
CREATE TABLE IF NOT EXISTS payment_claims (
    business_id TEXT NOT NULL,
    payment_ref TEXT NOT NULL,
    approval_id TEXT NOT NULL,
    PRIMARY KEY (business_id, payment_ref)
);
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id TEXT NOT NULL,
    to_phone TEXT NOT NULL,
    body TEXT NOT NULL,
    kind TEXT NOT NULL,
    approval_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS outbox_business_phone ON outbox (business_id, to_phone, id);
CREATE TABLE IF NOT EXISTS chat (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id TEXT NOT NULL,
    phone TEXT NOT NULL,
    direction TEXT NOT NULL,
    body TEXT NOT NULL,
    kind TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chat_business_phone ON chat (business_id, phone, id);
"""

# Holders that ended without applying money; their claim on a bank credit can be taken over.
DEAD_APPROVALS = (ApprovalStatus.REJECTED.value, ApprovalStatus.NEEDS_INFO.value, ApprovalStatus.TIMED_OUT.value)


class SqliteStore:
    """One connection shared across threads. Every statement runs under a lock; writes run in BEGIN IMMEDIATE
    so other connections to the same file are serialised too."""

    def __init__(self, path: str):
        if path != ":memory:" and not path.startswith("file:"):
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def _read(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def get_rules(self, business_id: str) -> BusinessRules | None:
        rows = self._read("SELECT data FROM rules WHERE business_id = ?", (business_id,))
        return BusinessRules.model_validate_json(rows[0]["data"]) if rows else None

    def save_rules(self, rules: BusinessRules) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO rules (business_id, data) VALUES (?, ?)",
                (rules.business_id, rules.model_dump_json()),
            )

    def upsert_invoices(self, business_id: str, invoices: list[Invoice]) -> None:
        with self._write() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO invoices (business_id, invoice_id, status, data) VALUES (?, ?, ?, ?)",
                [(business_id, inv.invoice_id, inv.status.value, inv.model_dump_json()) for inv in invoices],
            )

    def open_invoices(self, business_id: str) -> list[Invoice]:
        rows = self._read(
            "SELECT data FROM invoices WHERE business_id = ? AND status != ? ORDER BY rowid",
            (business_id, InvoiceStatus.PAID.value),
        )
        return [Invoice.model_validate_json(r["data"]) for r in rows]

    def get_invoice(self, business_id: str, invoice_id: str) -> Invoice | None:
        rows = self._read(
            "SELECT data FROM invoices WHERE business_id = ? AND invoice_id = ?", (business_id, invoice_id)
        )
        return Invoice.model_validate_json(rows[0]["data"]) if rows else None

    def apply_payment(
        self, business_id: str, invoice_id: str, amount: float, *, expected_balance: float | None = None
    ) -> Invoice:
        # Read-check-compute-write inside one BEGIN IMMEDIATE transaction under the connection lock: no lost updates
        # and no stale balance check between threads on this connection or between connections to the same file.
        with self._write() as conn:
            row = conn.execute(
                "SELECT data FROM invoices WHERE business_id = ? AND invoice_id = ?", (business_id, invoice_id)
            ).fetchone()
            if row is None:
                raise KeyError((business_id, invoice_id))
            inv = Invoice.model_validate_json(row["data"])
            if expected_balance is not None and round(inv.balance, 2) != round(expected_balance, 2):
                raise BalanceChangedError(f"{invoice_id}: balance {inv.balance} != expected {expected_balance}")
            paid = round(inv.amount_paid + amount, 2)
            status = InvoiceStatus.PAID if paid >= round(inv.amount_due, 2) else InvoiceStatus.PARTIAL
            inv = inv.model_copy(update={"amount_paid": paid, "status": status})
            conn.execute(
                "UPDATE invoices SET status = ?, data = ? WHERE business_id = ? AND invoice_id = ?",
                (status.value, inv.model_dump_json(), business_id, invoice_id),
            )
        return inv

    def create_approval(self, business_id: str, approval: PendingApproval) -> str:
        approval_id = f"apr_{uuid.uuid4().hex[:12]}"
        with self._write() as conn:
            conn.execute(
                "INSERT INTO approvals (approval_id, business_id, status, data) VALUES (?, ?, ?, ?)",
                (approval_id, business_id, ApprovalStatus.PENDING.value, approval.model_dump_json()),
            )
        return approval_id

    def get_approval(self, approval_id: str) -> ApprovalRecord | None:
        rows = self._read("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,))
        return _approval(rows[0]) if rows else None

    def resolve_approval(self, approval_id: str, status: ApprovalStatus, approver: str) -> bool:
        with self._write() as conn:
            cur = conn.execute(
                "UPDATE approvals SET status = ?, approver = ? WHERE approval_id = ? AND status = ?",
                (status.value, approver, approval_id, ApprovalStatus.PENDING.value),
            )
            return cur.rowcount == 1

    def pending_approvals(self, business_id: str) -> list[ApprovalRecord]:
        rows = self._read(
            "SELECT * FROM approvals WHERE business_id = ? AND status = ? ORDER BY rowid",
            (business_id, ApprovalStatus.PENDING.value),
        )
        return [_approval(r) for r in rows]

    def mark_inbound_seen(self, message_sid: str) -> bool:
        with self._write() as conn:
            cur = conn.execute("INSERT OR IGNORE INTO inbound_seen (message_sid) VALUES (?)", (message_sid,))
            return cur.rowcount == 1

    def save_statement_credits(self, business_id: str, credits: list[ExtractedPayment]) -> None:
        # Bank credits are evidence: the first row stored for a ref wins, so a re-upload cannot rewrite an amount.
        with self._write() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO statement_credits (business_id, upi_ref, data) VALUES (?, ?, ?)",
                [(business_id, c.upi_ref, c.model_dump_json()) for c in credits if c.upi_ref],
            )

    def find_statement_credit(self, business_id: str, upi_ref: str) -> ExtractedPayment | None:
        rows = self._read(
            "SELECT data FROM statement_credits WHERE business_id = ? AND upi_ref = ?", (business_id, upi_ref)
        )
        return ExtractedPayment.model_validate_json(rows[0]["data"]) if rows else None

    def claim_payment_ref(self, business_id: str, payment_ref: str, approval_id: str) -> bool:
        with self._write() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO payment_claims (business_id, payment_ref, approval_id) VALUES (?, ?, ?)",
                (business_id, payment_ref, approval_id),
            )
            conn.execute(
                f"""UPDATE payment_claims SET approval_id = ?
                WHERE business_id = ? AND payment_ref = ? AND approval_id IN (
                    SELECT approval_id FROM approvals WHERE status IN ({",".join("?" * len(DEAD_APPROVALS))})
                )""",
                (approval_id, business_id, payment_ref, *DEAD_APPROVALS),
            )
            owner = conn.execute(
                "SELECT approval_id FROM payment_claims WHERE business_id = ? AND payment_ref = ?",
                (business_id, payment_ref),
            ).fetchone()
        return owner["approval_id"] == approval_id

    def enqueue_outbound(self, business_id: str, to: str, body: str, kind: str, approval_id: str | None = None) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO outbox (business_id, to_phone, body, kind, approval_id, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (business_id, to, body, kind, approval_id, datetime.now(UTC).isoformat()),
            )

    def take_outbound(self, business_id: str, to: str) -> list[str]:
        # Select and delete in one BEGIN IMMEDIATE transaction: two takers never both get the same message.
        with self._write() as conn:
            rows = conn.execute(
                "SELECT id, body FROM outbox WHERE business_id = ? AND to_phone = ? ORDER BY id", (business_id, to)
            ).fetchall()
            conn.executemany("DELETE FROM outbox WHERE id = ?", [(r["id"],) for r in rows])
        return [r["body"] for r in rows]

    def outbound(self, business_id: str, to: str | None = None) -> list[dict]:
        sql = "SELECT to_phone, body, kind, approval_id, created_at FROM outbox WHERE business_id = ?"
        params: tuple = (business_id,)
        if to is not None:
            sql += " AND to_phone = ?"
            params += (to,)
        rows = self._read(sql + " ORDER BY id", params)
        return [
            {
                "to": r["to_phone"],
                "body": r["body"],
                "kind": r["kind"],
                "approval_id": r["approval_id"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    def record_chat(self, business_id: str, phone: str, direction: str, body: str, kind: str = "text") -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO chat (business_id, phone, direction, body, kind, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (business_id, phone, direction, body, kind, datetime.now(UTC).isoformat()),
            )

    def chat(self, business_id: str, phone: str | None = None) -> list[dict]:
        sql = "SELECT phone, direction, body, kind, created_at FROM chat WHERE business_id = ?"
        params: tuple = (business_id,)
        if phone is not None:
            sql += " AND phone = ?"
            params += (phone,)
        return [dict(r) for r in self._read(sql + " ORDER BY id", params)]

    def append_log(self, record: LogRecord) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO audit_log (business_id, data) VALUES (?, ?)",
                (record.business_id, record.model_dump_json()),
            )

    def logs(self, business_id: str) -> list[LogRecord]:
        rows = self._read("SELECT data FROM audit_log WHERE business_id = ? ORDER BY id", (business_id,))
        return [LogRecord.model_validate_json(r["data"]) for r in rows]


def _approval(row: sqlite3.Row) -> ApprovalRecord:
    pending = PendingApproval.model_validate_json(row["data"])
    return ApprovalRecord(
        approval_id=row["approval_id"],
        business_id=row["business_id"],
        status=ApprovalStatus(row["status"]),
        approver=row["approver"],
        **pending.model_dump(),
    )
