"""Overview and Invoices pages (WB-51). Admin-guarded, read-only: no GET here writes to the Store.

/overview answers "what needs me now": key figures, pending approvals (linking to /approvals, where they are decided),
the last log records as a timeline, and the live poll state in the nav footer. /invoices lists open invoices, most
overdue first, with plain-link filters, and the payments recently applied.

Days are Indian calendar days: timestamps are read in IST (naive ones are taken as IST, like the app clock). An invoice
is overdue once today is past due_date + credit_term_days, the same count app.rules uses for reminder tones.
Collected today sums `payment_applied` records: the pipeline logs that step only after apply_payment, and for the
money actions (mark_paid / mark_partial) the applied amount is the extracted `amount` the record carries.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse

from app.api.auth import admin_guard
from app.domain import ApprovalRecord, Invoice, InvoiceStatus, LogRecord
from app.pipeline import Pipeline
from app.replies import format_inr
from app.web.ui import badge, empty, esc, page

IST = timezone(timedelta(hours=5, minutes=30))
ACTIVITY = 8
RECENTLY_PAID = 10
FILTERS = (("all", "All"), ("overdue", "Overdue"), ("partial", "Partial"))
GOOD_STEPS = {"payment_applied", "approved", "customer_reply"}
WAIT_STEPS = {"approval_requested", "decide", "approval_superseded"}
TICK = '<svg viewBox="0 0 12 12"><path d="M2.75 6.25 5 8.5l4.25-5" /></svg>'

# Page-local stopgap until the shell styles these (reported as a contract change request in the PR):
# the timeline card at full width, segmented-control links (the component only styles <button>), button links.
STYLE = """<style>
.wb-ov .dh-timeline-card { width: 100%; box-shadow: var(--wb-shadow); }
.wb-ov .dh-timeline li > p:not(.dh-timeline-text) {
  display: flex; flex-wrap: wrap; align-items: center; gap: 6px; min-width: 0;
}
.wb-ov .dh-timeline .dh-timeline-text { overflow-wrap: anywhere; }
.wb-ov a.dh-button { text-decoration: none; }
.wb-ov .wb-cols {
  display: grid; gap: 20px; grid-template-columns: minmax(0, 1.2fr) minmax(0, 1fr); align-items: start;
}
@media (max-width: 960px) { .wb-ov .wb-cols { grid-template-columns: 1fr; } }
.wb-ov .wb-list { list-style: none; margin: 0; padding: 0; display: grid; }
.wb-ov .wb-list li + li { border-top: 1px solid var(--dh-edge); }
.wb-ov .wb-list a { display: flex; gap: 12px; align-items: center; padding: 10px 0; text-decoration: none; }
.wb-ov .wb-list .wb-who { display: grid; gap: 2px; min-width: 0; flex: 1; }
.wb-ov .wb-list .wb-who b { font-weight: 550; overflow-wrap: anywhere; }
.wb-ov .wb-amt { font-weight: 600; font-variant-numeric: tabular-nums; white-space: nowrap; }
.wb-ov .dh-seg a {
  display: inline-flex; align-items: center; height: 2em; padding: 0 0.9em; border-radius: 0.52em;
  color: var(--dh-muted); font-weight: 500; text-decoration: none;
}
.wb-ov .dh-seg a[aria-current] {
  color: var(--dh-fg); background: var(--dh-raised);
  box-shadow: 0 0 0 0.5px var(--dh-edge), 0 1px 2px rgb(0 0 0 / 0.12);
}
.wb-ov .wb-table td.wb-r, .wb-ov .wb-table th.wb-r { text-align: right; white-space: nowrap; }
.wb-ov .wb-table td { white-space: nowrap; }
.wb-ov .wb-table td.wb-wrap { white-space: normal; min-width: 10em; }
.wb-ov .wb-figs { grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; }
@media (max-width: 480px) {
  .wb-ov .wb-figs .wb-stat-value { font-size: 1.3rem; }
  .wb-ov .wb-figs .wb-card { padding: 14px; }
}
.wb-ov, .wb-ov > *, .wb-ov .wb-stack > * { min-width: 0; }
.wb-ov .wb-card-head h2 { white-space: nowrap; }
.wb-ov .wb-card-head { flex-wrap: wrap; }
@media (max-width: 640px) {
  .wb-ov .wb-table thead { display: none; }
  .wb-ov .wb-table, .wb-ov .wb-table tbody { display: block; }
  .wb-ov .wb-table tr {
    display: grid; grid-template-columns: 1fr 1fr; gap: 6px 12px; padding: 12px 14px;
    border-bottom: 1px solid var(--dh-edge);
  }
  .wb-ov .wb-table tr:last-child { border-bottom: 0; }
  .wb-ov .wb-table td, .wb-ov .wb-table td.wb-r { display: grid; gap: 1px; padding: 0; border: 0; text-align: left; }
  .wb-ov .wb-table td::before { content: attr(data-label); color: var(--dh-faint); font-size: 11.5px; }
  .wb-ov .wb-table td.wb-wrap { min-width: 0; }
  .wb-ov .wb-table td > .dh-badge { justify-self: start; }
}
.wb-ov .wb-stat-sub { color: var(--dh-faint); font-size: 12.5px; }
</style>"""


def overview_router(
    pipeline: Pipeline,
    *,
    admin_token: str,
    business_id: str,
    secure_cookie: bool = False,
    whatsapp_mode: str = "twilio",
    last_poll: Callable[[], datetime | None] | None = None,
) -> APIRouter:
    """`last_poll` returns the poller's last successful poll (None before the first); pass None when there is no
    poller (other modes, or poll mode without Twilio credentials)."""
    store = pipeline.store
    router = APIRouter(dependencies=[Depends(admin_guard(admin_token, secure_cookie=secure_cookie))])

    def today() -> date:
        return _ist(pipeline.clock()).date()

    def pending() -> list[ApprovalRecord]:
        """Pending approvals that have not passed their timeout, without expiring them (GET stays read-only)."""
        rules = store.get_rules(business_id)
        approvals = store.pending_approvals(business_id)
        if rules is None:
            return approvals
        deadline = pipeline.clock() - timedelta(minutes=rules.approval_timeout_minutes)
        return [a for a in approvals if a.requested_at > deadline]

    def status() -> str:
        return _live_status(whatsapp_mode, last_poll)

    @router.get("/overview", response_class=HTMLResponse)
    def overview() -> HTMLResponse:
        day = today()
        waiting = pending()
        open_invoices = store.open_invoices(business_id)
        logs = store.logs(business_id)
        overdue = [i for i in open_invoices if _overdue_days(i, day) > 0]
        collected = sum(_amount(r) for r in logs if r.step == "payment_applied" and _ist(r.timestamp).date() == day)
        invoices = {i.invoice_id: i for i in open_invoices}
        open_total = _inr(sum(i.balance for i in open_invoices))
        figures = (
            _figure("waiting", "Waiting for you", str(len(waiting)), _plural(len(waiting), "approval"))
            + _figure("collected", "Collected today", _inr(collected), day.strftime("%d %b %Y"))
            + _figure("open", "Open balance", open_total, _plural(len(open_invoices), "invoice"))
            + _figure("overdue", "Overdue", _inr(sum(i.balance for i in overdue)), _plural(len(overdue), "invoice"))
        )
        body = (
            f'{STYLE}<div class="wb-ov wb-stack" style="gap:20px">'
            f'<div class="wb-grid wb-figs">{figures}</div>'
            f'<div class="wb-cols">{_needs_you(waiting, invoices, store, business_id)}'
            f"{_activity(list(reversed(logs))[:ACTIVITY])}</div></div>"
        )
        subtitle = f"{len(waiting)} waiting for you" if waiting else "Nothing waiting for you"
        return HTMLResponse(
            page("Overview", body, active="/overview", subtitle=subtitle, refresh_s=10, status=status())
        )

    @router.get("/invoices", response_class=HTMLResponse)
    def invoices_page(show: str = "all") -> HTMLResponse:
        show = show if show in dict(FILTERS) else "all"
        day = today()
        open_invoices = sorted(
            store.open_invoices(business_id), key=lambda i: (-_overdue_days(i, day), i.due_date, i.invoice_id)
        )
        if show == "overdue":
            shown = [i for i in open_invoices if _overdue_days(i, day) > 0]
        elif show == "partial":
            shown = [i for i in open_invoices if i.status == InvoiceStatus.PARTIAL]
        else:
            shown = open_invoices
        paid = [r for r in reversed(store.logs(business_id)) if r.step == "payment_applied"][:RECENTLY_PAID]
        current = ' aria-current="page"'
        seg = "".join(
            f'<a href="/invoices?show={key}"{current if key == show else ""}>{esc(label)}</a>' for key, label in FILTERS
        )
        total = _inr(sum(i.balance for i in shown))
        table = _invoice_table(shown, day) if shown else _no_invoices(show)
        body = (
            f'{STYLE}<div class="wb-ov wb-stack" style="gap:20px">'
            f'<section class="wb-stack"><div class="wb-row"><nav class="dh-seg" aria-label="Show">{seg}</nav>'
            f'<span class="wb-spacer"></span><span class="wb-muted wb-num">{_plural(len(shown), "invoice")}, '
            f"{esc(total)} open</span></div>{table}</section>"
            f"{_recently_paid(paid, store, business_id)}</div>"
        )
        subtitle = "Open invoices, most overdue first"
        return HTMLResponse(page("Invoices", body, active="/invoices", subtitle=subtitle, status=status()))

    return router


def _ist(moment: datetime) -> datetime:
    return moment.replace(tzinfo=IST) if moment.tzinfo is None else moment.astimezone(IST)


def _overdue_days(invoice: Invoice, today: date) -> int:
    return max(0, (today - (invoice.due_date + timedelta(days=invoice.credit_term_days))).days)


def _amount(record: LogRecord) -> float:
    value = (record.extracted_fields or {}).get("amount")
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0.0


def _inr(amount: float | None) -> str:
    return format_inr(round(amount or 0, 2))


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def _when(moment: datetime) -> str:
    return _ist(moment).strftime("%d %b, %H:%M")


def _figure(key: str, label: str, value: str, sub: str) -> str:
    return (
        f'<section class="wb-card wb-stat" data-figure="{esc(key)}"><span class="wb-stat-label">{esc(label)}</span>'
        f'<span class="wb-stat-value">{esc(value)}</span><span class="wb-stat-sub">{esc(sub)}</span></section>'
    )


def _customer(approval: ApprovalRecord, invoice: Invoice | None) -> str:
    name = invoice.customer_name if invoice else None
    return " · ".join(x for x in (name, approval.customer_phone) if x) or "Bank statement row"


def _needs_you(waiting: list[ApprovalRecord], invoices: dict[str, Invoice], store, business_id: str) -> str:
    head = (
        '<div class="wb-card-head"><h2>Needs you</h2>'
        + ('<a class="dh-button" href="/approvals">Open approvals</a>' if waiting else "")
        + "</div>"
    )
    if not waiting:
        return (
            f'<section class="wb-card" id="needs-you">{head}'
            f"{empty('Nothing needs you', 'Payments that need your approval will appear here.')}</section>"
        )
    items = []
    for a in sorted(waiting, key=lambda a: a.requested_at):
        inv_id = a.decision.invoice_id
        invoice = invoices.get(inv_id) or (store.get_invoice(business_id, inv_id) if inv_id else None)
        what = " · ".join(x for x in (a.approval_id, inv_id, a.decision.action.replace("_", " ")) if x)
        amount = _inr(a.decision.amount) if a.decision.amount is not None else ""
        items.append(
            f'<li><a href="/approvals"><span class="wb-who"><b>{esc(_customer(a, invoice))}</b>'
            f'<span class="wb-faint">{esc(what)} · {esc(_when(a.requested_at))}</span></span>'
            f'<span class="wb-amt">{esc(amount)}</span>{badge("Pending", "warn")}</a></li>'
        )
    return f'<section class="wb-card" id="needs-you">{head}<ul class="wb-list">{"".join(items)}</ul></section>'


def _tone(record: LogRecord) -> str:
    if record.step == "error" or record.step.endswith("_failed") or "error" in (record.extracted_fields or {}):
        return "bad"
    if record.step in GOOD_STEPS:
        return "green"
    if record.step in WAIT_STEPS:
        return "warn"
    return ""


def _activity(records: list[LogRecord]) -> str:
    header = "<header><div><h3>Recent activity</h3><p>Newest first, from the audit log</p></div></header>"
    if not records:
        body = empty(
            "No activity yet", "Customer messages, statement rows and approvals will show here as they happen."
        )
        return f'<section class="dh-timeline-card">{header}<div style="padding:12px">{body}</div></section>'
    items = []
    for r in records:
        who = r.customer_id or ("bank statement" if r.input_type == "statement_row" else "")
        detail = " · ".join(x for x in (who, r.match_candidate, r.rule_applied) if x)
        note = f'<p class="dh-timeline-text">{esc(detail)}</p>' if detail else ""
        items.append(
            f'<li data-state="done"><span class="dh-timeline-mark" aria-hidden="true">{TICK}</span>'
            f"<p>{badge(r.step, _tone(r))}</p>"
            f'<time datetime="{esc(r.timestamp.isoformat())}">{esc(_when(r.timestamp))}</time>{note}</li>'
        )
    return (
        f'<section class="dh-timeline-card">{header}<ol class="dh-timeline">{"".join(items)}</ol>'
        '<p class="wb-faint" style="padding:0 16px 12px"><a href="/logs">Full audit log</a></p></section>'
    )


def _invoice_table(invoices: list[Invoice], today: date) -> str:
    head = (
        "<tr><th>Invoice</th><th>Customer</th><th>Phone</th><th>Due</th><th>Overdue</th>"
        '<th class="wb-r">Amount</th><th class="wb-r">Paid</th><th class="wb-r">Balance</th><th>Status</th></tr>'
    )
    rows = []
    for i in invoices:
        days = _overdue_days(i, today)
        late = (
            badge(_plural(days, "day"), "bad" if days >= 30 else "warn") if days else '<span class="wb-faint">—</span>'
        )
        state = badge("Partial", "blue") if i.status == InvoiceStatus.PARTIAL else badge("Open")
        cells = (
            ("Invoice", "wb-mono", esc(i.invoice_id)),
            ("Customer", "wb-wrap", esc(i.customer_name)),
            ("Phone", "wb-num", esc(i.customer_phone or "")),
            ("Due", "wb-num", esc(i.due_date.isoformat())),
            ("Overdue", "", late),
            ("Amount", "wb-r wb-num", esc(_inr(i.amount_due))),
            ("Paid", "wb-r wb-num", esc(_inr(i.amount_paid))),
            ("Balance", "wb-r wb-num", f"<b>{esc(_inr(i.balance))}</b>"),
            ("Status", "", state),
        )
        tds = "".join(f'<td class="{cls}" data-label="{label}">{value}</td>' for label, cls, value in cells)
        rows.append(f"<tr>{tds}</tr>")
    return (
        f'<div class="wb-table-wrap"><table class="wb-table" id="open-invoices"><thead>{head}</thead>'
        f"<tbody>{''.join(rows)}</tbody></table></div>"
    )


EMPTY_INVOICES = {
    "overdue": ("No overdue invoices", "Every open invoice is still within its credit term."),
    "partial": ("No partly paid invoices", "Invoices with a part payment recorded will show here."),
    "all": ("No open invoices", "Invoices you load at setup show here until they are paid."),
}


def _no_invoices(show: str) -> str:
    return f'<div class="wb-card" id="open-invoices">{empty(*EMPTY_INVOICES[show])}</div>'


def _recently_paid(records: list[LogRecord], store, business_id: str) -> str:
    head = (
        '<div class="wb-card-head"><h2>Recently paid</h2>'
        '<span class="wb-faint">Payments recorded after approval</span></div>'
    )
    if not records:
        body = empty("No payments recorded yet", "Payments appear here once you approve them.")
        return f'<section class="wb-card" id="recently-paid">{head}{body}</section>'
    items = []
    for r in records:
        invoice = store.get_invoice(business_id, r.match_candidate) if r.match_candidate else None
        name = invoice.customer_name if invoice else (r.customer_id or "")
        if invoice is None:
            state = ""
        elif invoice.status == InvoiceStatus.PAID:
            state = badge("Paid", "green")
        else:
            state = badge(f"{_inr(invoice.balance)} left", "blue")
        what = " · ".join(x for x in (r.match_candidate, _when(r.timestamp)) if x)
        items.append(
            f'<li><a href="/logs"><span class="wb-who"><b>{esc(name)}</b>'
            f'<span class="wb-faint">{esc(what)}</span></span>'
            f'<span class="wb-amt">{esc(_inr(_amount(r)))}</span>{state}</a></li>'
        )
    return f'<section class="wb-card" id="recently-paid">{head}<ul class="wb-list">{"".join(items)}</ul></section>'


def _live_status(mode: str, last_poll: Callable[[], datetime | None] | None) -> str:
    if mode != "twilio_poll":
        label = "Twilio trial (replies held)" if mode == "twilio_trial" else "Twilio webhook"
        return f'<span class="dh-status">Receiving by webhook</span><p class="wb-faint">{esc(label)}</p>'
    if last_poll is None:
        return (
            '<span class="dh-status" data-state="off">Not polling</span>'
            '<p class="wb-faint">Twilio credentials are not set</p>'
        )
    last = last_poll()
    if last is None:
        return (
            '<span class="dh-status" data-state="wait">Polling WhatsApp</span>'
            '<p class="wb-faint">Waiting for the first poll</p>'
        )
    return (
        '<span class="dh-status" data-state="live">Polling WhatsApp</span>'
        f'<p class="wb-faint">Last poll {esc(_ist(last).strftime("%H:%M:%S"))} IST</p>'
    )
