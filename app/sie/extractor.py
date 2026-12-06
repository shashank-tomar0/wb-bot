"""SIE `extract` finds the payment spans; this module normalises them deterministically.

When SIE returns no usable span for a field, a regex over the raw text may fill it. Those spans are appended to
`entities` with source "fallback" so the audit log shows where each value came from.
"""

import re
from collections.abc import Callable
from datetime import date, datetime

from sie_sdk import SIEClient

from app.domain import ExtractedPayment
from app.language import detect_language

LABELS = ["amount", "invoice number", "UPI reference", "payer name", "date"]

DEVANAGARI_DIGITS = str.maketrans("०१२३४५६७८९", "0123456789")
AMOUNT = re.compile(r"(?:(?P<cur>₹|\b(?:rs|inr)\.?)\s*)?(?<![\d.])(?P<num>\d[\d,]*(?:\.\d+)?)(?:\s*(?P<k>k)\b)?", re.I)
INVOICE = re.compile(r"\b(?:inv(?:oice)?|bill|बिल)(?:\s*(?:no\.?|number|#))?\s*[-#:]?\s*\d+", re.I)
UPI = re.compile(r"(?<!\d)(?:\d{12}|\d{4} \d{4} \d{4})(?!\d)")
DATE = re.compile(r"(?<!\d)(?:\d{4}-\d{2}-\d{2}|\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4})(?!\d)")
DATE_FORMATS = ["%Y-%m-%d", "%d %B %Y", "%d %b %Y"] + [f"%d{s}%m{s}{y}" for s in "/-." for y in ("%Y", "%y")]


def _digits(span: str) -> str:
    return span.translate(DEVANAGARI_DIGITS)


def normalise_amount(span: str) -> float | None:
    match = AMOUNT.search(_digits(span))
    if not match:
        return None
    value = float(match["num"].replace(",", ""))
    return value * 1000 if match["k"] else value


def normalise_invoice_ref(span: str) -> str | None:
    match = re.search(r"\d+", _digits(span))
    return f"INV-{match.group()}" if match else None


def normalise_upi_ref(span: str) -> str | None:
    match = re.search(r"(?<!\d)\d{12}(?!\d)", re.sub(r"[\s-]", "", _digits(span)))
    return match.group() if match else None


def normalise_payer_name(span: str) -> str | None:
    return " ".join(span.split()) or None


def normalise_date(span: str) -> date | None:
    span = _digits(span).strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(span, fmt).date()
        except ValueError:
            continue
    return None


def _first(pattern: re.Pattern) -> Callable[[str], tuple[int, int] | None]:
    def find(text: str) -> tuple[int, int] | None:
        match = pattern.search(_digits(text))
        return match.span() if match else None

    return find


def _find_amount(text: str) -> tuple[int, int] | None:
    masked = _digits(text)
    for pattern in (INVOICE, UPI, DATE):
        masked = pattern.sub(lambda m: " " * len(m.group()), masked)
    matches = list(AMOUNT.finditer(masked))
    best = next((m for m in matches if m["cur"] or m["k"]), matches[0] if matches else None)
    return best.span() if best else None


NORMALISERS: dict[str, Callable[[str], object]] = {
    "amount": normalise_amount,
    "invoice number": normalise_invoice_ref,
    "UPI reference": normalise_upi_ref,
    "payer name": normalise_payer_name,
    "date": normalise_date,
}
FALLBACKS: dict[str, Callable[[str], tuple[int, int] | None]] = {
    "amount": _find_amount,
    "invoice number": _first(INVOICE),
    "UPI reference": _first(UPI),
    "date": _first(DATE),
}


class SieExtractor:
    def __init__(self, client: SIEClient, model: str):
        self.client = client
        self.model = model

    def extract(self, text: str) -> ExtractedPayment:
        result = self.client.extract(self.model, {"text": text}, labels=LABELS)
        entities = [{**e, "source": "sie"} for e in result.get("entities", [])]
        values = {}
        for label, normalise in NORMALISERS.items():
            spans = sorted((e for e in entities if e.get("label") == label), key=lambda e: -e.get("score", 0.0))
            value = next((v for e in spans if (v := normalise(e.get("text", ""))) is not None), None)
            if value is None and label in FALLBACKS and (found := FALLBACKS[label](text)):
                start, end = found
                value = normalise(text[start:end])
                entities.append(
                    {"text": text[start:end], "label": label, "start": start, "end": end, "source": "fallback"}
                )
            values[label] = value
        return ExtractedPayment(
            amount=values["amount"],
            invoice_ref=values["invoice number"],
            upi_ref=values["UPI reference"],
            payer_name=values["payer name"],
            paid_on=values["date"],
            language=detect_language(text),
            raw_text=text,
            entities=entities,
        )
