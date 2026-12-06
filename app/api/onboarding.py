"""Spec 5.1 onboarding: a plain HTML form for business rules and an invoice CSV upload.

Rules come from fixed form fields only (no free-text NLU, spec 4). Invoice close and write-off approval are not form
fields: BusinessRules hardcodes them to True, and the form only states that.
"""

from __future__ import annotations

import csv
import io
import math
import re
from datetime import date, datetime
from html import escape

from fastapi import APIRouter, Request, UploadFile
from fastapi.responses import HTMLResponse

from app.config import get_settings
from app.domain import BusinessRules, Invoice, InvoiceStatus
from app.ports import Store

REQUIRED_COLUMNS = ["invoice_id", "customer_name", "amount_due", "due_date", "credit_term_days"]
OPTIONAL_COLUMNS = ["customer_phone"]

_PHONE = re.compile(r"\+[1-9][0-9]{7,14}")
_DIGITS = re.compile(r"[0-9]+")
_PHONE_SEPARATORS = re.compile(r"[\s\-()]")
# Plain digits, Indian grouping (1,50,000 / 12,34,567) or western grouping (150,000), optional paise.
_AMOUNT = re.compile(r"([0-9]+|[0-9]{1,2}(,[0-9]{2})*,[0-9]{3}|[0-9]{1,3}(,[0-9]{3})+)(\.[0-9]{1,2})?")
_DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y")
_DATE_SHAPES = (re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}"), re.compile(r"[0-9]{1,2}/[0-9]{1,2}/[0-9]{4}"))


class _Invalid(ValueError):
    pass


def onboarding_router(store: Store, business_id: str | None = None) -> APIRouter:
    """`business_id` defaults to Settings.business_id (single business per deployment)."""
    biz = business_id or get_settings().business_id
    router = APIRouter()

    @router.get("/onboarding", response_class=HTMLResponse)
    def form() -> HTMLResponse:
        return HTMLResponse(_page(_form_values(store.get_rules(biz))))

    @router.post("/onboarding/rules", response_class=HTMLResponse)
    async def save_rules(request: Request) -> HTMLResponse:
        submitted = {k: v for k, v in (await request.form()).items() if isinstance(v, str)}
        rules, errors = _parse_rules(biz, submitted)
        if errors:
            return HTMLResponse(_page(_submitted_values(submitted), rule_errors=errors), status_code=400)
        store.save_rules(rules)
        return HTMLResponse(_page(_form_values(rules), notice="Rules saved."))

    @router.post("/onboarding/invoices", response_class=HTMLResponse)
    async def upload_invoices(file: UploadFile) -> HTMLResponse:
        current = _form_values(store.get_rules(biz))
        invoices, errors = _parse_invoices(await file.read())
        if errors:
            return HTMLResponse(_page(current, invoice_errors=errors), status_code=400)
        store.upsert_invoices(biz, [_keep_payments(store.get_invoice(biz, inv.invoice_id), inv) for inv in invoices])
        return HTMLResponse(_page(current, notice=f"Uploaded {len(invoices)} invoices."))

    return router


# --- rules ----------------------------------------------------------------------------------------------------------


def _parse_rules(business_id: str, form: dict[str, str]) -> tuple[BusinessRules | None, list[str]]:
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
    auto_confirm = form.get("auto_confirm_exact_match", "").lower() in {"on", "true", "1", "yes"}
    return BusinessRules(business_id=business_id, auto_confirm_exact_match=auto_confirm, **values), []


def _phone(raw: str) -> str:
    phone = _PHONE_SEPARATORS.sub("", raw)
    if not _PHONE.fullmatch(phone):
        raise _Invalid("must be an international number like +919876543210")
    return phone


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


def _parse_invoices(data: bytes) -> tuple[list[Invoice], list[str]]:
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

    invoices: list[Invoice] = []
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
        invoices.append(Invoice(**values))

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
    """Re-uploading the invoice list must not wipe payments already recorded against an invoice."""
    if existing is None or existing.amount_paid == 0:
        return uploaded
    paid = existing.amount_paid
    status = InvoiceStatus.PAID if round(paid, 2) >= round(uploaded.amount_due, 2) else InvoiceStatus.PARTIAL
    return uploaded.model_copy(update={"amount_paid": paid, "status": status})


# --- HTML -----------------------------------------------------------------------------------------------------------


def _form_values(rules: BusinessRules | None) -> dict[str, str]:
    rules = rules or BusinessRules(business_id="", owner_phone="")
    return {
        "owner_phone": rules.owner_phone,
        "auto_confirm_exact_match": "on" if rules.auto_confirm_exact_match else "",
        "escalation_thresholds_days": ", ".join(str(d) for d in rules.escalation_thresholds_days),
        "match_confidence_threshold": f"{rules.match_confidence_threshold:g}",
        "ambiguity_margin": f"{rules.ambiguity_margin:g}",
        "approval_timeout_minutes": str(rules.approval_timeout_minutes),
    }


def _submitted_values(form: dict[str, str]) -> dict[str, str]:
    keys = _form_values(None).keys()
    return {k: form.get(k, "") for k in keys}


def _error_list(errors: list[str]) -> str:
    if not errors:
        return ""
    items = "".join(f"<li>{escape(e)}</li>" for e in errors)
    return f'<ul class="errors">{items}</ul>'


def _page(
    values: dict[str, str],
    rule_errors: list[str] | None = None,
    invoice_errors: list[str] | None = None,
    notice: str = "",
) -> str:
    v = {k: escape(s, quote=True) for k, s in values.items()}
    checked = " checked" if values.get("auto_confirm_exact_match") else ""
    notice_html = f'<p class="notice">{escape(notice)}</p>' if notice else ""
    columns = ", ".join(REQUIRED_COLUMNS[:2] + OPTIONAL_COLUMNS + REQUIRED_COLUMNS[2:])
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Onboarding</title></head>
<body>
<h1>Onboarding</h1>
{notice_html}
<h2>Business rules</h2>
{_error_list(rule_errors or [])}
<form method="post" action="/onboarding/rules">
<p><label>Owner WhatsApp number <input name="owner_phone" value="{v["owner_phone"]}"
 placeholder="+919876543210" required></label></p>
<p><label><input type="checkbox" name="auto_confirm_exact_match"{checked}>
 Auto-confirm exact amount match from a known payer</label></p>
<p><label>Escalation thresholds (days overdue, ascending) <input name="escalation_thresholds_days"
 value="{v["escalation_thresholds_days"]}" placeholder="15, 30, 45" required></label></p>
<p><label>Match confidence threshold (0 to 1) <input name="match_confidence_threshold" type="number" step="any"
 min="0" max="1" value="{v["match_confidence_threshold"]}" required></label></p>
<p><label>Ambiguity margin between top two matches (0 to 0.5) <input name="ambiguity_margin" type="number"
 step="any" min="0" max="0.5" value="{v["ambiguity_margin"]}" required></label></p>
<p><label>Approval timeout (minutes) <input name="approval_timeout_minutes" type="number" min="1" step="1"
 value="{v["approval_timeout_minutes"]}" required></label></p>
<p>Invoice close always requires owner approval.<br>Write-off always requires owner approval.<br>
 These are fixed and cannot be changed.</p>
<p><button type="submit">Save rules</button></p>
</form>
<h2>Invoices</h2>
{_error_list(invoice_errors or [])}
<form method="post" action="/onboarding/invoices" enctype="multipart/form-data">
<p>CSV columns: {escape(columns)} (customer_phone optional). Dates as YYYY-MM-DD or DD/MM/YYYY.
 The whole file is rejected if any row is invalid.</p>
<p><input type="file" name="file" accept=".csv,text/csv" required></p>
<p><button type="submit">Upload invoices</button></p>
</form>
</body></html>
"""
