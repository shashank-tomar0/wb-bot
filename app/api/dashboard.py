"""Admin endpoints: statement upload, the spec 5.8 log table, and pending approvals. All need the admin token.

A GET with `?token=` sets the admin cookie and redirects to the URL without it (app.api.auth), so a browser can then
open the other admin pages without the token in the URL.

`/approvals` is also the owner's approval page: plain HTML forms (no JS) that POST to
`/approvals/{id}/{approve|reject|info}`, which goes through Pipeline.handle_owner_reply as the owner, so every check a
WhatsApp reply gets (double reply, timeout, stale balance, bank credit, claimed UPI ref) applies here too.
"""

from __future__ import annotations

import json
import logging
from html import escape
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.api.auth import admin_guard
from app.domain import ApprovalRecord, ApprovalStatus, InputType, Invoice, LogRecord
from app.pipeline import Pipeline
from app.replies import format_inr
from app.statement import parse_statement_report

logger = logging.getLogger(__name__)

LOG_COLUMNS = list(LogRecord.model_fields)

CHOICES = {"approve": ApprovalStatus.APPROVED, "reject": ApprovalStatus.REJECTED, "info": ApprovalStatus.NEEDS_INFO}
BUTTONS = (("approve", "Approve"), ("reject", "Reject"), ("info", "Need more info"))
# What the newest owner-reply log record for an approval means, keyed by step (approval_held by its status).
NOTICES = {
    "payment_applied": "Approved {id}: payment recorded.",
    "approved": "Approved {id}.",
    "held_rejected": "Rejected {id}: nothing recorded.",
    "held_needs_info": "{id} marked as needing more info: nothing recorded.",
    "approval_not_pending": "{id} is no longer pending (already answered or timed out): nothing changed.",
    "stale_decision": "Not applied: {id} no longer matches the invoice balance, so no payment was recorded.",
    "amount_exceeds_bank_credit": "Not applied: {id} is for more than the bank credited, so no payment was recorded.",
    "payment_ref_already_applied": "Not applied: the UPI ref of {id} is already applied to another approval.",
    "owner_reply_refused": "Refused: {id} was not answered by the owner's number.",
    "no_record": "Nothing happened for {id}.",
    "customer_notify_failed": "{id}: Payment recorded; the customer could not be notified.",
    "error": "Something went wrong with {id}; check the audit log before trying again.",
}


def admin_router(pipeline: Pipeline, *, admin_token: str, business_id: str, secure_cookie: bool = False) -> APIRouter:
    store = pipeline.store
    router = APIRouter(dependencies=[Depends(admin_guard(admin_token, secure_cookie=secure_cookie))])

    def expire() -> None:
        # Approvals only exist once rules do; before onboarding there is nothing to expire.
        if store.get_rules(business_id) is not None:
            pipeline.expire_approvals(business_id)

    def newest_first() -> list[LogRecord]:
        expire()
        return list(reversed(store.logs(business_id)))

    @router.post("/statements")
    def upload_statement(file: UploadFile) -> JSONResponse:
        try:
            payments, skipped = parse_statement_report(file.file.read())
        except ValueError as exc:  # unknown headers, or not UTF-8
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        before = {a.approval_id for a in store.pending_approvals(business_id)}
        error = None
        try:
            pipeline.handle_statement(business_id, payments)
        except Exception as exc:  # SIE down mid-file: report what was created so far
            logger.exception("statement upload failed")
            error = f"{type(exc).__name__}: {exc}"
            store.append_log(
                LogRecord(
                    timestamp=pipeline.clock(),
                    business_id=business_id,
                    customer_id=None,
                    input_type=InputType.STATEMENT_ROW,
                    input_language=None,
                    extracted_fields={"error": error},
                    match_candidate=None,
                    match_confidence=None,
                    rule_applied=None,
                    decision=None,
                    approval_status=ApprovalStatus.NOT_REQUIRED,
                    approver=None,
                    final_message_sent=None,
                    step="error",
                )
            )
        created = [a for a in store.pending_approvals(business_id) if a.approval_id not in before]
        body = {
            "payments": [p.model_dump(mode="json") for p in payments],
            "skipped": skipped,
            "approvals": [a.model_dump(mode="json") for a in created],
        }
        if error:
            return JSONResponse({**body, "detail": error}, status_code=502)
        return JSONResponse(body)

    @router.get("/logs.json")
    def logs_json() -> list[dict]:
        return [r.model_dump(mode="json") for r in newest_first()]

    @router.get("/logs", response_class=HTMLResponse)
    def logs_html() -> HTMLResponse:
        return HTMLResponse(_logs_page([r.model_dump(mode="json") for r in newest_first()]))

    @router.get("/approvals")
    def approvals(request: Request, approval: str | None = None, result: str | None = None):
        expire()
        pending = store.pending_approvals(business_id)
        if "text/html" not in request.headers.get("accept", ""):
            return [a.model_dump(mode="json") for a in pending]
        rules = store.get_rules(business_id)
        inbox = [m for m in store.outbound(business_id, rules.owner_phone) if _still_asking(m)] if rules else []
        notice = None
        known = store.get_approval(approval) if approval else None
        if result in NOTICES and known is not None and known.business_id == business_id:
            notice = NOTICES[result].format(id=known.approval_id)
        invoices = {a.approval_id: _invoice(a) for a in pending}
        return HTMLResponse(_approvals_page(pending, invoices, inbox, notice))

    def _still_asking(message: dict) -> bool:
        """Approval prompts for answered or timed-out approvals are hidden; prompts for unknown ids stay visible."""
        if message.get("kind") != "approval" or not message.get("approval_id"):
            return True
        approval = store.get_approval(message["approval_id"])
        return approval is None or approval.status == ApprovalStatus.PENDING

    def _invoice(approval: ApprovalRecord) -> Invoice | None:
        invoice_id = approval.decision.invoice_id
        return store.get_invoice(business_id, invoice_id) if invoice_id else None

    @router.post("/approvals/{approval_id}/{choice}")
    def choose(approval_id: str, choice: str) -> RedirectResponse:
        status = CHOICES.get(choice)
        approval = store.get_approval(approval_id)
        if status is None or approval is None or approval.business_id != business_id:
            raise HTTPException(status_code=404, detail="no such approval or choice")
        rules = store.get_rules(business_id)
        if rules is None:
            raise HTTPException(status_code=409, detail="business is not onboarded")
        before = len(store.logs(business_id))
        try:
            pipeline.handle_owner_reply(rules.owner_phone, approval_id, status)
            result = _outcome(store.logs(business_id)[before:], rules.owner_phone)
        except Exception as exc:
            result = failed(approval, rules.owner_phone, exc)
        query = urlencode({"approval": approval_id, "result": result})
        return RedirectResponse(f"/approvals?{query}", status_code=303)

    def failed(approval: ApprovalRecord, owner: str, exc: Exception) -> str:
        """Log a handle_owner_reply failure the way the webhook does and return the NOTICES key; never a 500."""
        error = f"{type(exc).__name__}: {exc}"
        after = store.get_approval(approval.approval_id)
        was_pending = approval.status == ApprovalStatus.PENDING
        if was_pending and after and after.status == ApprovalStatus.APPROVED and approval.customer_phone:
            logger.exception("customer confirmation after approval failed")
            store.append_log(
                LogRecord(
                    timestamp=pipeline.clock(),
                    business_id=business_id,
                    customer_id=approval.customer_phone,
                    input_type=approval.input_type,
                    input_language=approval.language,
                    extracted_fields={**approval.extracted_fields, "error": error},
                    match_candidate=approval.decision.invoice_id,
                    match_confidence=approval.match_confidence,
                    rule_applied=approval.decision.rule_applied,
                    rule_reason=approval.decision.reason,
                    decision=approval.decision.action,
                    approval_status=ApprovalStatus.APPROVED,
                    approver=owner,
                    final_message_sent=None,
                    step="customer_notify_failed",
                )
            )
            return "customer_notify_failed"
        logger.exception("dashboard approval failed")
        store.append_log(
            LogRecord(
                timestamp=pipeline.clock(),
                business_id=business_id,
                customer_id=approval.customer_phone,
                input_type=approval.input_type,
                input_language=approval.language,
                extracted_fields={"error": error, "approval_id": approval.approval_id},
                match_candidate=None,
                match_confidence=None,
                rule_applied=None,
                decision=None,
                approval_status=after.status if after else approval.status,
                approver=owner,
                final_message_sent=None,
                step="error",
            )
        )
        return "error"

    return router


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, dict | list):
        value = json.dumps(value, ensure_ascii=False)
    return escape(str(value))


def _outcome(new_records: list[LogRecord], owner: str) -> str:
    """The NOTICES key for the newest record the owner's reply produced (the customer confirmation is not the outcome).

    Filtering on approver skips approval_held records that expiring other approvals logged in the same call.
    """
    mine = [r for r in new_records if r.approver == owner and r.step != "customer_reply"]
    if not mine:
        return "no_record"
    newest = mine[-1]
    return f"held_{newest.approval_status}" if newest.step == "approval_held" else newest.step


def _money(value) -> str:
    return escape(format_inr(value)) if isinstance(value, int | float) else ""


def _approval_card(a: ApprovalRecord, invoice: Invoice | None) -> str:
    d = a.decision
    fields = a.extracted_fields or {}
    bank = fields.get("amount") if a.input_type == InputType.STATEMENT_ROW else fields.get("statement_amount")
    customer = " ".join(x for x in (invoice.customer_name if invoice else None, a.customer_phone) if x)
    rows = [
        ("Customer", _cell(customer or "unknown (bank statement row)")),
        ("Invoice", _cell(d.invoice_id)),
        ("Amount", _money(d.amount)),
        ("Statement amount", _money(bank)),
        ("Action", _cell(d.action)),
        ("Rule", _cell(d.rule_applied)),
        ("Why", _cell(d.reason)),
        ("Requested", _cell(a.requested_at.isoformat(sep=" ", timespec="minutes"))),
    ]
    dl = "".join(f"<dt>{label}</dt><dd>{value}</dd>" for label, value in rows if value)
    path = escape(quote(a.approval_id, safe=""))
    buttons = "".join(
        f'<form method="post" action="/approvals/{path}/{choice}"><button class="{choice}">{label}</button></form>'
        for choice, label in BUTTONS
    )
    title = f"<h2>{_cell(a.approval_id)}</h2>"
    return f'<section class="card">{title}<dl>{dl}</dl><div class="buttons">{buttons}</div></section>'


def _approvals_page(
    pending: list[ApprovalRecord], invoices: dict[str, Invoice | None], inbox: list[dict], notice: str | None
) -> str:
    cards = "".join(_approval_card(a, invoices.get(a.approval_id)) for a in pending) or "<p>Nothing to approve.</p>"
    messages = "".join(
        f"<li><small>{_cell(m.get('created_at'))} {_cell(m.get('kind'))}</small><pre>{_cell(m.get('body'))}</pre></li>"
        for m in inbox
    )
    notice_html = f'<p class="notice" role="status">{escape(notice)}</p>' if notice else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Approvals</title>
<style>body{{font:17px/1.4 sans-serif;margin:0 auto;max-width:40em;padding:12px}}
.card{{border:1px solid #bbb;border-radius:8px;padding:12px;margin:12px 0}}h2{{font-size:1em;margin:0 0 8px}}
dl{{margin:0}}dt{{font-weight:bold;color:#555;font-size:.85em}}dd{{margin:0 0 6px;overflow-wrap:anywhere}}
.buttons{{display:flex;flex-direction:column;gap:8px;margin-top:10px}}form{{margin:0}}
button{{width:100%;min-height:52px;font-size:1.1em;border:0;border-radius:8px;color:#fff}}
.approve{{background:#1a7f37}}.reject{{background:#b42318}}.info{{background:#555}}
.notice{{background:#fff4c2;border:1px solid #e0c200;border-radius:8px;padding:10px}}
pre{{white-space:pre-wrap;overflow-wrap:anywhere;margin:4px 0;font:inherit}}ul{{padding-left:1.2em}}</style></head>
<body>
<h1>Approvals ({len(pending)} pending)</h1>
{notice_html}{cards}
<h1>Owner inbox</h1>
<p><small>Messages held for the owner's WhatsApp.</small></p>
{f"<ul>{messages}</ul>" if messages else "<p>No held messages.</p>"}
<p><a href="/approvals">Refresh</a> · <a href="/logs">Audit log</a></p>
</body></html>
"""


def _logs_page(rows: list[dict]) -> str:
    head = "".join(f"<th>{escape(c)}</th>" for c in LOG_COLUMNS)
    body = "".join("<tr>" + "".join(f"<td>{_cell(r.get(c))}</td>" for c in LOG_COLUMNS) + "</tr>" for r in rows)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Audit log</title>
<style>table{{border-collapse:collapse;font:13px sans-serif}}td,th{{border:1px solid #ccc;padding:4px;
vertical-align:top}}td{{max-width:28em;overflow-wrap:anywhere}}</style></head>
<body>
<h1>Audit log ({len(rows)} records, newest first)</h1>
<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>
</body></html>
"""
