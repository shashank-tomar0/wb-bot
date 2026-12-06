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
DATE_FORMATS = ("%d/%m/%Y", "%Y-%m-%d")
RRN = re.compile(r"\d{12}")


def parse_statement(csv_bytes: bytes) -> list[ExtractedPayment]:
    reader = csv.reader(io.StringIO(csv_bytes.decode("utf-8-sig")))
    headers = next(reader, [])
    columns = _map_columns(headers)
    payments = []
    for row in reader:
        if not any(cell.strip() for cell in row):
            continue
        cells = {field: row[index].strip() if index < len(row) else "" for field, index in columns.items()}
        amount = _amount(cells["credit"])
        if not amount:
            continue
        narration = cells["narration"]
        rrn, payer = _upi_details(narration)
        payments.append(
            ExtractedPayment(
                amount=amount,
                upi_ref=rrn or cells.get("ref") or None,
                payer_name=payer,
                paid_on=_date(cells["date"], reader.line_num),
                language=Language.ENGLISH,
                raw_text=narration,
                entities=[
                    {
                        "source": "statement",
                        "row": reader.line_num,
                        "columns": {field: headers[index].strip() for field, index in columns.items()},
                    }
                ],
            )
        )
    return payments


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
    return float(cleaned) if cleaned else None


def _date(text: str, row: int) -> date:
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"Row {row}: unrecognised date {text!r}")


def _upi_details(narration: str) -> tuple[str | None, str | None]:
    parts = [part.strip() for part in narration.split("/")]
    if parts[0].upper() != "UPI":
        return None, None
    rrn_index = next((i for i, part in enumerate(parts) if RRN.fullmatch(part)), None)
    if rrn_index is None:
        return None, None
    payer = next((p for p in parts[rrn_index + 1 :] if re.search(r"[A-Za-z]", p) and "@" not in p), None)
    return parts[rrn_index], payer
