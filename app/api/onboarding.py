"""Spec 5.1 onboarding, the Setup page on the shared shell: a form for business rules and an invoice CSV upload.

Rules come from fixed form fields only (no free-text NLU, spec 4). Invoice close and write-off approval are not form
fields: BusinessRules hardcodes them to True, and the form only states that. `auto_confirm_exact_match` is not read by
the pipeline, so the form omits it and saving rules keeps the stored value.
"""

from __future__ import annotations

import csv
import io
import math
import re
from datetime import date, datetime

from fastapi import APIRouter, Depends, Request, UploadFile
from fastapi.responses import HTMLResponse

from app.api.auth import admin_guard
from app.config import get_settings
from app.domain import BusinessRules, Invoice, InvoiceStatus
from app.phones import normalise_phone
from app.ports import Store
from app.web.ui import esc, page
from app.web.ui import notice as ui_notice

REQUIRED_COLUMNS = ["invoice_id", "customer_name", "amount_due", "due_date", "credit_term_days"]
OPTIONAL_COLUMNS = ["customer_phone"]

_DIGITS = re.compile(r"[0-9]+")
# Plain digits, Indian grouping (1,50,000 / 12,34,567) or western grouping (150,000), optional paise.
_AMOUNT = re.compile(r"([0-9]+|[0-9]{1,2}(,[0-9]{2})*,[0-9]{3}|[0-9]{1,3}(,[0-9]{3})+)(\.[0-9]{1,2})?")
_DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y")
_DATE_SHAPES = (re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}"), re.compile(r"[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}"))


class _Invalid(ValueError):
    pass


def onboarding_router(
    store: Store, *, admin_token: str, business_id: str | None = None, secure_cookie: bool = False
) -> APIRouter:
    """Every route needs `admin_token` (WB-11 admin endpoints) as header `X-Admin-Token`, the admin cookie or `?token=`.

    GET /onboarding?token= sets the admin cookie (Secure when `secure_cookie`) and redirects to /onboarding, so the
    forms post without the token in their URLs.
    An empty `admin_token` refuses every route with 503. The app passes `settings.admin_token.get_secret_value()`.
    `business_id` defaults to Settings.business_id (single business per deployment).
    """
    biz = business_id or get_settings().business_id
    router = APIRouter(dependencies=[Depends(admin_guard(admin_token, secure_cookie=secure_cookie))])

    def progress() -> dict[str, bool]:
        return {"rules_done": store.get_rules(biz) is not None, "invoices_done": bool(store.open_invoices(biz))}

    @router.get("/onboarding", response_class=HTMLResponse)
    def form() -> HTMLResponse:
        return HTMLResponse(_page(_form_values(store.get_rules(biz)), **progress()))

    @router.post("/onboarding/rules", response_class=HTMLResponse)
    async def save_rules(request: Request) -> HTMLResponse:
        submitted = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        rules, errors = _parse_rules(biz, submitted, store.get_rules(biz))
        if errors:
            return HTMLResponse(_page(_submitted_values(submitted), rule_errors=errors, **progress()), status_code=400)
        store.save_rules(rules)
        return HTMLResponse(_page(_form_values(rules), notice="Rules saved.", **progress()))

    @router.post("/onboarding/invoices", response_class=HTMLResponse)
    async def upload_invoices(file: UploadFile) -> HTMLResponse:
        current = _form_values(store.get_rules(biz))
        rows, errors = _parse_invoices(await file.read())
        invoices: list[Invoice] = []
        for row_no, uploaded in rows:
            try:
                invoices.append(_keep_payments(store.get_invoice(biz, uploaded.invoice_id), uploaded))
            except _Invalid as exc:
                errors.append(f"row {row_no}: {exc}")
        if errors:
            return HTMLResponse(_page(current, invoice_errors=errors, **progress()), status_code=400)
        store.upsert_invoices(biz, invoices)
        return HTMLResponse(_page(current, notice=f"Uploaded {len(invoices)} invoices.", **progress()))

    return router


# --- rules ----------------------------------------------------------------------------------------------------------


def _parse_rules(
    business_id: str, form: dict[str, str], stored: BusinessRules | None
) -> tuple[BusinessRules | None, list[str]]:
    errors: list[str] = []

    def field(name: str, parse):
        try:
            return parse(form.get(name, "").strip())
        except _Invalid as exc:
            errors.append(f"{name}: {exc}")
            return None

    values = {
        "owner_phone": field("owner_phone", _phone),
        "escalation_thresholds_days": field("escalation_thresholds_days", _thresholds),
        "match_confidence_threshold": field("match_confidence_threshold", lambda s: _bounded_float(s, 0.0, 1.0)),
        "ambiguity_margin": field("ambiguity_margin", lambda s: _bounded_float(s, 0.0, 0.5)),
        "approval_timeout_minutes": field("approval_timeout_minutes", _positive_int),
    }
    if errors:
        return None, errors
    if stored is not None:
        values["auto_confirm_exact_match"] = stored.auto_confirm_exact_match
    return BusinessRules(business_id=business_id, **values), []


def _phone(raw: str) -> str:
    try:
        return normalise_phone(raw)
    except ValueError:
        raise _Invalid("must be an international number like +919876543210") from None


def _thresholds(raw: str) -> list[int]:
    parts = [p.strip() for p in raw.split(",")]
    if not raw or not all(_DIGITS.fullmatch(p) for p in parts):
        raise _Invalid("must be a comma-separated list of whole days, e.g. 15, 30, 45")
    days = [int(p) for p in parts]
    if days[0] <= 0 or any(b <= a for a, b in zip(days, days[1:], strict=False)):
        raise _Invalid("must be positive and strictly ascending, e.g. 15, 30, 45")
    return days


def _bounded_float(raw: str, low: float, high: float) -> float:
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not (low <= value <= high):  # also rejects nan
        raise _Invalid(f"must be a number from {low:g} to {high:g}")
    return value


def _positive_int(raw: str) -> int:
    if not _DIGITS.fullmatch(raw) or int(raw) <= 0:
        raise _Invalid("must be a whole number greater than 0")
    return int(raw)


# --- invoices -------------------------------------------------------------------------------------------------------


def _parse_invoices(data: bytes) -> tuple[list[tuple[int, Invoice]], list[str]]:
    """Returns (row number, invoice) pairs, or errors. Errors mean the whole file is rejected."""
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return [], ["file must be UTF-8 encoded CSV"]
    reader = csv.reader(io.StringIO(text, newline=""))
    header = next(reader, None)
    if header is None:
        return [], ["file is empty"]
    columns = [h.strip().lower() for h in header]
    missing = [c for c in REQUIRED_COLUMNS if c not in columns]
    if missing:
        return [], [f"missing column(s): {', '.join(missing)}"]

    invoices: list[tuple[int, Invoice]] = []
    errors: list[str] = []
    seen: set[str] = set()
    for cells in reader:
        row_no = reader.line_num  # header is row 1, like a spreadsheet
        if not any(c.strip() for c in cells):
            continue
        row = {col: (cells[i].strip() if i < len(cells) else "") for i, col in enumerate(columns)}
        row_errors: list[str] = []

        def cell(name: str, parse, row=row, row_errors=row_errors):
            try:
                return parse(row.get(name, ""))
            except _Invalid as exc:
                row_errors.append(f"{name} {exc} (got {row.get(name, '')!r})")
                return None

        values = {
            "invoice_id": cell("invoice_id", _required),
            "customer_name": cell("customer_name", _required),
            "customer_phone": cell("customer_phone", lambda s: _phone(s) if s else None),
            "amount_due": cell("amount_due", _amount),
            "due_date": cell("due_date", _date),
            "credit_term_days": cell("credit_term_days", _non_negative_int),
        }
        if values["invoice_id"] in seen:
            row_errors.append(f"invoice_id {values['invoice_id']!r} appears more than once")
        if row_errors:
            errors.extend(f"row {row_no}: {e}" for e in row_errors)
            continue
        seen.add(values["invoice_id"])
        invoices.append((row_no, Invoice(**values)))

    if not errors and not invoices:
        errors.append("file has no invoice rows")
    return invoices, errors


def _required(raw: str) -> str:
    if not raw:
        raise _Invalid("is required")
    return raw


def _amount(raw: str) -> float:
    if not _AMOUNT.fullmatch(raw) or float(raw.replace(",", "")) <= 0:
        raise _Invalid("must be a positive amount like 15000 or 1,50,000")
    return float(raw.replace(",", ""))


def _date(raw: str) -> date:
    for shape, fmt in zip(_DATE_SHAPES, _DATE_FORMATS, strict=True):
        if shape.fullmatch(raw):
            try:
                return datetime.strptime(raw, fmt).date()
            except ValueError:
                break
    raise _Invalid("must be a real date as YYYY-MM-DD or DD/MM/YYYY")


def _non_negative_int(raw: str) -> int:
    if not _DIGITS.fullmatch(raw):
        raise _Invalid("must be a whole number of days (0 or more)")
    return int(raw)


def _keep_payments(existing: Invoice | None, uploaded: Invoice) -> Invoice:
    """Re-uploading the invoice list must not wipe payments already recorded against an invoice.

    An upload must never close an invoice (closing needs owner approval, spec 5.1) or hide an overpayment, so a new
    amount_due below amount_paid, or one that would newly reach amount_paid, raises _Invalid.
    """
    if existing is None or existing.amount_paid == 0:
        return uploaded
    paid = round(existing.amount_paid, 2)
    due = round(uploaded.amount_due, 2)
    if due < paid:
        raise _Invalid(
            f"invoice {uploaded.invoice_id}: amount_due {_money(due)} is below the {_money(paid)} already paid; "
            "an overpayment needs owner review, not a re-upload"
        )
    if due == paid and existing.status != InvoiceStatus.PAID:
        raise _Invalid(
            f"invoice {uploaded.invoice_id}: amount_due {_money(due)} equals the {_money(paid)} already paid, "
            "which would close the invoice; closing needs owner approval"
        )
    status = InvoiceStatus.PAID if due == paid else InvoiceStatus.PARTIAL
    return uploaded.model_copy(update={"amount_paid": existing.amount_paid, "status": status})


def _money(amount: float) -> str:
    text = f"{amount:.2f}"
    return text.removesuffix(".00")


# --- HTML -----------------------------------------------------------------------------------------------------------


def _form_values(rules: BusinessRules | None) -> dict[str, str]:
    rules = rules or BusinessRules(business_id="", owner_phone="")
    return {
        "owner_phone": rules.owner_phone,
        "escalation_thresholds_days": ", ".join(str(d) for d in rules.escalation_thresholds_days),
        "match_confidence_threshold": f"{rules.match_confidence_threshold:g}",
        "ambiguity_margin": f"{rules.ambiguity_margin:g}",
        "approval_timeout_minutes": str(rules.approval_timeout_minutes),
    }


def _submitted_values(form: dict[str, str]) -> dict[str, str]:
    keys = _form_values(None).keys()
    return {k: form.get(k, "") for k in keys}


_FIELDS = (
    # (name, label, input attributes, suffix, helper text)
    ("owner_phone", "Owner WhatsApp number", 'type="tel" placeholder="+919876543210" autocomplete="tel"', "",
     "Approval requests go to this number. International format, like +919876543210."),
    ("escalation_thresholds_days", "Escalation thresholds", 'placeholder="15, 30, 45" inputmode="numeric"', "days",
     "Days overdue at which reminders step up, ascending and comma-separated."),
    ("match_confidence_threshold", "Match confidence threshold", 'type="number" step="any" min="0" max="1"', "0 to 1",
     "How sure a payment-to-invoice match must be. 0.8 means 80% sure; below it the owner is asked."),
    ("ambiguity_margin", "Ambiguity margin", 'type="number" step="any" min="0" max="0.5"', "0 to 0.5",
     "If the top two invoices score closer than this (0.15 = 15 points), the match counts as unclear."),
    ("approval_timeout_minutes", "Approval timeout", 'type="number" min="1" step="1" inputmode="numeric"', "min",
     "Minutes an approval waits for the owner before it expires."),
)  # fmt: skip

_STYLE = """<style>
.wb-setup-fields { display: grid; gap: 16px 20px; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); }
.wb-setup-fields .dh-affix > label { font-size: 13px; line-height: 18px; }
.wb-help { margin: 0; color: var(--dh-faint); font-size: 12.5px; line-height: 1.45; }
.wb-setup ul { margin: 4px 0 0; padding-left: 1.1em; }
.wb-setup .dh-notice > div { min-width: 0; overflow-wrap: anywhere; }
.wb-chips { display: flex; flex-wrap: wrap; gap: 8px; }
.wb-sample { margin: 0; padding: 10px 12px; border-radius: 10px; background: var(--dh-well); overflow-x: auto;
  font: 12.5px/1.5 ui-monospace, SFMono-Regular, Menlo, monospace; }
.wb-setup .dh-field input[type="file"] { width: auto; max-width: 100%; height: auto; padding: 0.55em; font-size: 14px; }
.wb-setup .dh-stepper { padding: 2px 0; }
</style>"""

_CHECK = '<i><svg viewBox="0 0 12 12" aria-hidden="true"><path d="M2.500 6.300 5 8.700l4.500-5.200" /></svg></i>'


def _error_notice(title: str, errors: list[str]) -> str:
    if not errors:
        return ""
    items = "".join(f"<li>{esc(e)}</li>" for e in errors)
    return (
        f'<div class="dh-notice wb-notice" data-kind="bad" role="alert"><div><b>{esc(title)}</b>'
        f"<ul>{items}</ul></div></div>"
    )


def _stepper(rules_done: bool, invoices_done: bool) -> str:
    """Rules -> Invoices -> Bank statement. There is no HTML statement form (POST /statements is a JSON API upload),
    so the last step is text."""
    states = ["done" if rules_done else "active"]
    states.append("done" if invoices_done else ("active" if rules_done else ""))
    states.append("active" if rules_done and invoices_done else "")
    words = {"done": "Completed", "active": "Current step", "": "Up next"}
    items = []
    for no, (label, state) in enumerate(zip(("Rules", "Invoices", "Bank statement"), states, strict=True), start=1):
        attrs = f' data-state="{state}"' if state else ""
        attrs += ' aria-current="step"' if state == "active" else ""
        mark = _CHECK if state == "done" else f"<i>{no}</i>"
        items.append(f"<li{attrs}>{mark}<span>{esc(label)} <small>{words[state]}</small></span></li>")
    return f'<ol class="dh-stepper" aria-label="Setup progress">{"".join(items)}</ol>'


def _rules_card(values: dict[str, str]) -> str:
    fields = []
    for name, label, attrs, suffix, helper in _FIELDS:
        tail = f"<b>{esc(suffix)}</b>" if suffix else ""
        fields.append(
            f'<div class="dh-affix">\n<label for="{name}">{esc(label)}</label>\n<div><input id="{name}" name="{name}" '
            f'{attrs} value="{esc(values[name])}" aria-describedby="{name}-help" required>{tail}</div>'
            f'<p class="wb-help" id="{name}-help">{esc(helper)}</p></div>'
        )
    return f"""<section class="wb-card" aria-labelledby="rules-h">
<div class="wb-card-head"><h2 id="rules-h">Rules</h2></div>
<form class="wb-stack" method="post" action="/onboarding/rules">
<div class="wb-setup-fields">{"".join(fields)}</div>
<div class="dh-notice"><div><b>Every action that closes money needs the owner's Approve on WhatsApp, even for an exact
 amount match.</b><ul><li>Invoice close always requires owner approval.</li>
<li>Write-off always requires owner approval.</li></ul>These are fixed and cannot be changed.</div></div>
<div><button class="dh-button" type="submit">Save rules</button></div>
</form></section>"""


def _invoices_card() -> str:
    columns = REQUIRED_COLUMNS[:2] + OPTIONAL_COLUMNS + REQUIRED_COLUMNS[2:]
    chips = "".join(f'<kbd class="dh-key">{esc(c)}</kbd>' for c in columns)
    sample = "INV-2234,Rajesh Traders,+919876543210,15000,2026-11-20,30"
    return f"""<section class="wb-card" aria-labelledby="invoices-h">
<div class="wb-card-head"><h2 id="invoices-h">Invoices</h2></div>
<form class="wb-stack" method="post" action="/onboarding/invoices" enctype="multipart/form-data">
<p class="wb-muted" style="margin:0">Upload a CSV with a header row and these columns (customer_phone is optional):</p>
<div class="wb-chips">{chips}</div>
<div class="wb-stack" style="gap:6px"><p class="wb-help">Sample row</p><pre class="wb-sample">{esc(sample)}</pre></div>
<p class="wb-help">Dates as YYYY-MM-DD or DD/MM/YYYY. Amounts like 15000 or 1,50,000. The whole file is rejected if any
 row is invalid. Re-uploading keeps payments already recorded.</p>
<label class="dh-field"><span>Invoice CSV file</span>
<input type="file" name="file" accept=".csv,text/csv" required></label>
<div><button class="dh-button" type="submit">Upload invoices</button></div>
</form></section>"""


def _page(
    values: dict[str, str],
    rule_errors: list[str] | None = None,
    invoice_errors: list[str] | None = None,
    notice: str = "",
    *,
    rules_done: bool = False,
    invoices_done: bool = False,
) -> str:
    statement = (
        '<p class="wb-help">Bank statement: after invoices, send the bank\'s CSV statement to the admin upload at '
        '<span class="wb-mono">POST /statements</span>; this page has no form for it yet.</p>'
    )
    body = f"""{_STYLE}<div class="wb-stack wb-setup" style="gap:20px">
<section class="wb-card wb-stack" aria-label="Setup progress">{_stepper(rules_done, invoices_done)}{statement}</section>
{ui_notice(notice, "good") if notice else ""}
{_error_notice("Rules not saved. Fix these fields:", rule_errors or [])}
{_error_notice("Invoice file rejected; nothing was saved. Fix these rows:", invoice_errors or [])}
{_rules_card(values)}
{_invoices_card()}
</div>"""
    return page(
        "Setup", body, active="/onboarding", subtitle="Business rules and the invoice list the agent matches against"
    )
