"""Parse bank/UPI statement CSV exports into ExtractedPayment, credit rows only. No SIE (spec 5.3)."""

from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime

from app.domain import ExtractedPayment, Language

HEADER_ALIASES = {
    "date": ("date", "txndate", "valuedate", "transactiondate"),
    "narration": ("narration", "description", "remarks"),
    "credit": ("credit", "depositamt", "cr"),
    "ref": ("refno", "utr", "chqrefno", "chqno"),
}
REQUIRED = ("date", "narration", "credit")
DATE_FORMATS = ("%d/%m/%Y", "%d/%m/%y", "%Y-%m-%d", "%d-%m-%Y", "%d %b %Y")
RRN = re.compile(r"(?<!\d)\d{12}(?!\d)")
PADDED_RRN = re.compile(r"0{4}(\d{12})")
INVOICE = re.compile(r"\bINV-?(\d+)\b", re.IGNORECASE)
IFSC = re.compile(r"[A-Z]{4}0[A-Z0-9]{6}")


def parse_statement(csv_bytes: bytes) -> list[ExtractedPayment]:
    return parse_statement_report(csv_bytes)[0]


def parse_statement_report(csv_bytes: bytes) -> tuple[list[ExtractedPayment], list[dict]]:
    """Return credit-row payments and one {"source", "row", "skipped"} entry per malformed row."""
    reader = csv.reader(io.StringIO(csv_bytes.decode("utf-8-sig")))
    headers = next(reader, [])
    columns = _map_columns(headers)
    payments, skipped = [], []
    for row in reader:
        if not any(cell.strip() for cell in row):
            continue
        cells = {field: row[index].strip() if index < len(row) else "" for field, index in columns.items()}
        try:
            payment = _payment(cells, headers, columns, reader.line_num)
        except ValueError as error:
            skipped.append({"source": "statement", "row": reader.line_num, "skipped": str(error)})
            continue
        if payment:
            payments.append(payment)
    return payments, skipped


def _payment(cells: dict[str, str], headers: list[str], columns: dict[str, int], row: int) -> ExtractedPayment | None:
    amount = _amount(cells["credit"])
    if not amount:
        return None
    narration = cells["narration"]
    rrn = RRN.search(narration)
    invoice = INVOICE.search(narration)
    return ExtractedPayment(
        amount=amount,
        invoice_ref=f"INV-{invoice.group(1)}" if invoice else None,
        upi_ref=rrn.group(0) if rrn else _ref(cells.get("ref", "")),
        payer_name=_payer(narration),
        paid_on=_date(cells["date"]),
        language=Language.ENGLISH,
        raw_text=narration,
        entities=[
            {
                "source": "statement",
                "row": row,
                "columns": {field: headers[index].strip() for field, index in columns.items()},
            }
        ],
    )


def _normalise(header: str) -> str:
    return re.sub(r"[^a-z]", "", header.lower())


def _map_columns(headers: list[str]) -> dict[str, int]:
    normalised = [_normalise(h) for h in headers]
    columns = {}
    for field, aliases in HEADER_ALIASES.items():
        for alias in aliases:
            if alias in normalised:
                columns[field] = normalised.index(alias)
                break
    missing = [field for field in REQUIRED if field not in columns]
    if missing:
        raise ValueError(f"Unrecognised statement headers {headers}; could not find columns for {missing}")
    return columns


def _amount(text: str) -> float | None:
    cleaned = text.replace(",", "")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        raise ValueError(f"unrecognised credit amount {text!r}") from None


def _date(text: str) -> date:
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"unrecognised date {text!r}")


def _ref(text: str) -> str | None:
    """Bank ref columns often hold the RRN zero-padded to 16 digits."""
    padded = PADDED_RRN.fullmatch(text)
    return padded.group(1) if padded else text or None


def _payer(narration: str) -> str | None:
    separator = "/" if "/" in narration else "-"
    parts = [part.strip() for part in narration.split(separator)]
    head = parts[0].upper()
    candidate = None
    if separator == "/" and head in ("UPI", "IMPS"):
        rrn_index = next((i for i, part in enumerate(parts) if RRN.fullmatch(part)), None)
        if rrn_index is not None:
            candidate = next((p for p in parts[rrn_index + 1 :] if _is_name(p)), None)
    elif head == "UPI" and len(parts) > 1:
        candidate = parts[1]
    elif head.startswith(("NEFT", "IMPS", "RTGS")) and len(parts) > 2 and IFSC.fullmatch(parts[1].upper()):
        candidate = parts[2]
    return candidate if candidate and _is_name(candidate) else None


def _is_name(part: str) -> bool:
    return bool(re.search(r"[A-Za-z]", part)) and "@" not in part
