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
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from app.api.auth import admin_guard
from app.domain import ApprovalRecord, ApprovalStatus, InputType, Invoice, LogRecord
from app.pipeline import Pipeline
from app.replies import format_inr
from app.statement import parse_statement_report
from app.web.ui import badge, empty, esc, notice, page

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30))

CHOICES = {"approve": ApprovalStatus.APPROVED, "reject": ApprovalStatus.REJECTED, "info": ApprovalStatus.NEEDS_INFO}
BUTTONS = (
    ("approve", "Approve", ""),
    ("reject", "Reject", " dh-rim-button--white wb-rim-bad"),
    ("info", "Need more info", " dh-rim-button--white"),
)
MONEY_ACTIONS = ("mark_paid", "mark_partial")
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
# Notice colour per NOTICES key; anything not listed is a warning (nothing or not everything happened).
NOTICE_KINDS = {"payment_applied": "good", "approved": "good", "error": "bad"}
# Steps that get a filter link on /logs, in this order.
COMMON_STEPS = (
    "payment_applied", "approval_requested", "approval_held", "customer_reply", "stale_decision", "error",
)  # fmt: skip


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
    def logs_html(step: str | None = None) -> HTMLResponse:
        return HTMLResponse(_logs_page(newest_first(), step or None))

    @router.get("/approvals")
    def approvals(request: Request, approval: str | None = None, result: str | None = None):
        expire()
        pending = store.pending_approvals(business_id)
        if "text/html" not in request.headers.get("accept", ""):
            return [a.model_dump(mode="json") for a in pending]
        rules = store.get_rules(business_id)
        inbox = [m for m in store.outbound(business_id, rules.owner_phone) if _still_asking(m)] if rules else []
        message = ""
        known = store.get_approval(approval) if approval else None
        if result in NOTICES and known is not None and known.business_id == business_id:
            message = notice(NOTICES[result].format(id=known.approval_id), NOTICE_KINDS.get(result, "warn"))
        invoices = {a.approval_id: _invoice(a) for a in pending}
        return HTMLResponse(_approvals_page(pending, invoices, inbox, message))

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


def _outcome(new_records: list[LogRecord], owner: str) -> str:
    """The NOTICES key for the newest record the owner's reply produced (the customer confirmation is not the outcome).

    Filtering on approver skips approval_held records that expiring other approvals logged in the same call.
    """
    mine = [r for r in new_records if r.approver == owner and r.step != "customer_reply"]
    if not mine:
        return "no_record"
    newest = mine[-1]
    return f"held_{newest.approval_status}" if newest.step == "approval_held" else newest.step


ACTION_LABELS = {
    "mark_paid": ("Mark paid", "green"),
    "mark_partial": ("Mark part paid", "blue"),
    "ask_clarification": ("Ask the customer", ""),
    "flag_mismatch": ("Amount mismatch", "warn"),
    "acknowledge": ("Acknowledge", ""),
}
INPUT_LABELS = {"text": "Text", "voice": "Voice note", "upi_ref": "UPI ref", "statement_row": "Bank statement row"}
LANGUAGE_LABELS = {"hi": "Hindi", "en": "English", "hinglish": "Hinglish"}


# Stopgap page-local styles until the captain moves them into app.css (contract change request in the PR).
def _money(value) -> str:
    return esc(format_inr(value)) if isinstance(value, int | float) else ""


def _ist(ts: datetime) -> str:
    """IST wall time; naive timestamps are taken as already IST (the app clock is IST)."""
    local = ts.astimezone(IST) if ts.tzinfo else ts
    return local.strftime("%Y-%m-%d %H:%M IST")


def _percent(value: float | None) -> str:
    return f"{value:.0%}" if isinstance(value, int | float) else ""


def _input(input_type, language) -> str:
    parts = [INPUT_LABELS.get(str(input_type), str(input_type)) if input_type else ""]
    if language:
        parts.append(LANGUAGE_LABELS.get(str(language), str(language)))
    return " · ".join(p for p in parts if p)


def _sibling_warning(invoice_id: str | None, siblings: list[ApprovalRecord]) -> str:
    if not siblings:
        return ""
    amounts = ", ".join(_money(o.decision.amount) for o in siblings if isinstance(o.decision.amount, int | float))
    n = len(siblings)
    text = (
        f"{n} other pending approval{'s are' if n > 1 else ' is'} for {invoice_id} ({amounts}). "
        "Approving more than one records each amount; check the bank statement first."
    )
    return notice(text, "warn")


def _stat(label: str, value: str) -> str:
    return (
        f'<div class="wb-stat"><span class="wb-stat-label">{esc(label)}</span>'
        f'<span class="wb-stat-value">{value}</span></div>'
    )


def _ist_short(ts) -> str:
    """Same style as the rest of the app: '07 Dec, 19:39 IST'."""
    local = ts.astimezone(IST) if ts.tzinfo else ts
    return local.strftime("%d %b, %H:%M IST")


def _approval_card(a: ApprovalRecord, invoice: Invoice | None, siblings: list[ApprovalRecord] = ()) -> str:
    """`siblings` are the other pending approvals for the same invoice: approving more than one records each of them."""
    d = a.decision
    fields = a.extracted_fields or {}
    from_bank = a.input_type == InputType.STATEMENT_ROW
    said = fields.get("amount")
    bank = said if from_bank else fields.get("statement_amount")
    customer = (invoice.customer_name if invoice else None) or a.customer_phone or "Unknown payer (bank statement row)"
    label, tone = ACTION_LABELS.get(str(d.action), (str(d.action), ""))
    head_sub = " · ".join(x for x in (d.invoice_id, a.customer_phone if invoice else None, a.approval_id) if x)
    amounts = []
    if not from_bank:
        amounts.append(_stat("Customer says", _money(said) if isinstance(said, int | float) else "—"))
    if isinstance(bank, int | float):
        amounts.append(_stat("Bank credit" if from_bank else "Bank statement shows", _money(bank)))
    if str(d.action) in MONEY_ACTIONS and isinstance(d.amount, int | float):
        effect = f"Approving records {_money(d.amount)} on {d.invoice_id}."
    else:
        effect = "Approving records nothing; this is a flag for you to resolve."
    rows = [
        ("Rule", esc(d.rule_applied)),
        ("Why", esc(d.reason)),
        ("Match confidence", esc(_percent(a.match_confidence))),
        ("Came in as", esc(_input(a.input_type, a.language))),
        ("Requested", esc(_ist_short(a.requested_at))),
        ("On approve", esc(effect)),
    ]
    dl = "".join(f"<dt>{name}</dt><dd>{value}</dd>" for name, value in rows if value)
    path = esc(quote(a.approval_id, safe=""))
    buttons = "".join(
        f'<form method="post" action="/approvals/{path}/{choice}">'
        f'<button class="dh-rim-button wb-big{cls}" type="submit">{text}</button></form>'
        for choice, text, cls in BUTTONS
    )
    return (
        f'<article class="wb-card wb-decision" aria-label="Approval {esc(a.approval_id)}">'
        f'<div class="wb-card-head"><div><h2>{esc(customer)}</h2><p class="wb-faint" style="margin:2px 0 0">'
        f"{esc(head_sub)}</p></div>{badge(label, tone)}</div>"
        f'<div class="wb-amounts">{"".join(amounts)}</div>{_sibling_warning(d.invoice_id, siblings)}'
        f'<dl class="wb-kv">{dl}</dl><div class="wb-btn-row">{buttons}</div></article>'
    )


def _approvals_page(
    pending: list[ApprovalRecord], invoices: dict[str, Invoice | None], inbox: list[dict], message: str
) -> str:
    by_invoice: dict[str, list[ApprovalRecord]] = {}
    for a in pending:
        if a.decision.invoice_id:
            by_invoice.setdefault(a.decision.invoice_id, []).append(a)

    def siblings(a: ApprovalRecord) -> list[ApprovalRecord]:
        return [o for o in by_invoice.get(a.decision.invoice_id or "", []) if o.approval_id != a.approval_id]

    cards = "".join(_approval_card(a, invoices.get(a.approval_id), siblings(a)) for a in pending) or empty(
        "Nothing waiting for you",
        "When a payment needs your yes or no (a bank credit, a big amount, a mismatch), it shows up here as a card.",
    )
    items = "".join(
        f'<li><span class="wb-faint">{esc(m.get("kind"))}'
        f"{' · ' + esc(m.get('created_at')) if m.get('created_at') else ''}</span><pre>{esc(m.get('body'))}</pre></li>"
        for m in inbox
    )
    held = (
        f'<ul class="wb-inbox">{items}</ul>' if items else '<p class="wb-faint" style="margin:0">No held messages.</p>'
    )
    inbox_html = (
        '<section class="wb-card"><div class="wb-card-head"><div><h2>Owner inbox</h2>'
        '<p class="wb-faint" style="margin:2px 0 0">Messages held for the owner\'s WhatsApp</p></div></div>'
        f"{held}</section>"
    )
    actions = (
        '<a class="dh-rim-button dh-rim-button--white" href="/approvals">Refresh</a>'
        '<a class="dh-rim-button dh-rim-button--white" href="/logs">Audit log</a>'
    )
    subtitle = f"{len(pending)} waiting for you" if pending else "All caught up"
    body = f'{message}<div class="wb-stack">{cards}</div>{inbox_html}'
    return page("Approvals", body, active="/approvals", subtitle=subtitle, actions=actions, refresh_s=8)


def _step_tone(step: str) -> str:
    if step in ("error", "poll_error") or step.endswith("_failed"):
        return "bad"
    if "stale" in step or "held" in step:
        return "warn"
    if step.startswith("approval_"):
        return "blue"
    return "green" if step == "payment_applied" else ""


# Column headers are the spec 5.8 field names so the audit table and logs.json read the same; rule_reason sits under
# rule_applied, and every row's <details> holds the whole record.
LOG_HEADS = (
    "timestamp", "step", "customer_id", "input_type", "input_language", "decision", "rule_applied",
    "match_confidence", "approval_status", "approver", "final_message_sent", "match_candidate", "extracted_fields",
    "business_id",
)  # fmt: skip


def _fields(fields: dict, limit: int = 60) -> str:
    """Scalar fields, each cut to `limit` characters; nested values and the whole record are in <details>."""

    def short(value) -> str:
        text = str(value)
        return text if len(text) <= limit else text[: limit - 1] + "…"

    flat = [(k, v) for k, v in fields.items() if v is not None and not isinstance(v, dict | list)]
    return " · ".join(f'<span class="wb-faint">{esc(k)}</span> {esc(short(v))}' for k, v in flat)


def _log_row(r: LogRecord) -> str:
    rule = esc(r.rule_applied)
    if r.rule_reason:
        rule += f'<br><span class="wb-faint">{esc(r.rule_reason)}</span>'
    full = json.dumps(r.model_dump(mode="json"), ensure_ascii=False, indent=2)
    cells = [
        esc(_ist(r.timestamp)),
        badge(r.step, _step_tone(r.step)),
        esc(r.customer_id),
        esc(INPUT_LABELS.get(str(r.input_type), r.input_type)),
        esc(LANGUAGE_LABELS.get(str(r.input_language), r.input_language) if r.input_language else ""),
        esc(r.decision),
        rule,
        esc(_percent(r.match_confidence)),
        esc(r.approval_status),
        esc(r.approver),
        esc(r.final_message_sent)
        + f'<details><summary>Full record</summary><pre class="wb-mono">{esc(full)}</pre></details>',
        esc(r.match_candidate),
        _fields(r.extracted_fields or {}),
        esc(r.business_id),
    ]
    wide = {6, 10, 12}  # rule, message (+ details), extracted fields wrap; the short columns stay on one line
    tds = (f'<td class="wb-wide">{c}</td>' if i in wide else f"<td>{c}</td>" for i, c in enumerate(cells))
    return "<tr>" + "".join(tds) + "</tr>"


def _logs_page(records: list[LogRecord], step: str | None) -> str:
    counts = Counter(r.step for r in records)
    steps = list(COMMON_STEPS) + ([step] if step and step not in COMMON_STEPS else [])
    links = [f'<a class="dh-badge{" dh-badge--green" if not step else ""}" href="/logs"'
             f'{" aria-current=\"page\"" if not step else ""}>All {len(records)}</a>']  # fmt: skip
    for s in steps:
        current = s == step
        links.append(
            f'<a class="dh-badge{" dh-badge--green" if current else ""}" href="/logs?{esc(urlencode({"step": s}))}"'
            f"{' aria-current="page"' if current else ''}>{esc(s)} {counts.get(s, 0)}</a>"
        )
    shown = [r for r in records if r.step == step] if step else records
    if shown:
        head = "".join(f"<th>{h}</th>" for h in LOG_HEADS)
        table = (
            f'<div class="wb-table-wrap wb-logs"><table class="wb-table"><thead><tr>{head}</tr></thead>'
            f"<tbody>{''.join(_log_row(r) for r in shown)}</tbody></table></div>"
        )
    elif step:
        table = empty(f"No {step} records", "Pick another step above, or All, to see the rest of the log.")
    else:
        table = empty("No records yet", "Every step the agent takes (a reply, a match, an approval) is logged here.")
    body = f'<nav class="wb-filters" aria-label="Filter by step">{"".join(links)}</nav>{table}'
    subtitle = f"{len(shown)} record{'' if len(shown) == 1 else 's'}, newest first" + (
        f" · step {step}" if step else ""
    )
    return page("Audit log", body, active="/logs", subtitle=subtitle)
