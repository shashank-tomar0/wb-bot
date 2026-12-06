from datetime import date

import pytest

from app.config import get_settings
from app.domain import Language
from app.ports import PaymentExtractor
from app.sie.extractor import LABELS, SieExtractionError, SieExtractor

MODEL = "urchade/gliner_multi-v2.1"


def entity(text: str, span: str, label: str, score: float = 0.9) -> dict:
    start = text.index(span)
    return {"text": span, "label": label, "score": score, "start": start, "end": start + len(span)}


class StubClient:
    """Returns a recorded SIE ExtractResult for a single item."""

    def __init__(self, entities: list[dict], error: dict | None = None):
        self.entities = entities
        self.error = error
        self.calls: list[tuple] = []

    def extract(self, model, items, *, labels=None, **kwargs):
        self.calls.append((model, items, labels))
        result = {"model": model, "id": "item-0", "entities": self.entities}
        if self.error:
            result["error"] = self.error
        return result


def run(text: str, *entities: tuple) -> tuple:
    client = StubClient([entity(text, *e) for e in entities])
    return SieExtractor(client, MODEL).extract(text), client


def test_satisfies_port():
    extractor: PaymentExtractor = SieExtractor(StubClient([]), MODEL)
    assert extractor.extract("hi").raw_text == "hi"


def test_spec_example():
    text = "maine 15000 bhej diya for invoice 2234"
    payment, _ = run(text, ("15000", "amount", 0.91), ("invoice 2234", "invoice number", 0.88))
    assert payment.amount == 15000
    assert payment.invoice_ref == "INV-2234"
    assert payment.language == Language.HINGLISH
    assert payment.raw_text == text


def test_calls_sie_extract_with_text_item_and_labels():
    text = "paid 500"
    _, client = run(text)
    assert client.calls == [
        (MODEL, {"text": text}, ["amount", "invoice number", "UPI reference", "payer name", "date"])
    ]
    assert LABELS == ["amount", "invoice number", "UPI reference", "payer name", "date"]


def test_sie_entities_are_kept_for_audit():
    text = "Ramesh paid 15000"
    payment, _ = run(text, ("Ramesh", "payer name", 0.8), ("15000", "amount", 0.9))
    assert payment.entities == [
        {"text": "Ramesh", "label": "payer name", "score": 0.8, "start": 0, "end": 6, "source": "sie"},
        {"text": "15000", "label": "amount", "score": 0.9, "start": 12, "end": 17, "source": "sie"},
    ]


@pytest.mark.parametrize(
    ("span", "expected"),
    [
        ("15k", 15000),
        ("1.5k", 1500),
        ("15,000", 15000),
        ("₹15000", 15000),
        ("₹ 15,000.50", 15000.5),
        ("Rs. 15000", 15000),
        ("rs 15000/-", 15000),
        ("INR 1,50,000", 150000),
        ("१५०००", 15000),
        ("₹१५,०००", 15000),
        ("1.5 lakh", 150000),
        ("2 lac", 200000),
        ("₹3 lakhs", 300000),
        ("1 crore", 10000000),
        ("2.5 cr", 25000000),
    ],
)
def test_amount_normalisation(span, expected):
    payment, _ = run(f"sent {span} today", (span, "amount"))
    assert payment.amount == expected


@pytest.mark.parametrize(
    "span", ["INV-2234", "inv 2234", "INV2234", "invoice 2234", "Invoice no. 2234", "bill 2234", "2234"]
)
def test_invoice_ref_normalisation(span):
    payment, _ = run(f"paid for {span} ok", (span, "invoice number"))
    assert payment.invoice_ref == "INV-2234"


def test_invoice_ref_with_devanagari_digits():
    payment, _ = run("बिल २२३४ का पैसा", ("२२३४", "invoice number"))
    assert payment.invoice_ref == "INV-2234"


@pytest.mark.parametrize("span", ["2-2-4-1", "2 2 4 1", "invoice 2-2-4-1", "INV 2 2 4 1", "२-२-४-१"])
def test_invoice_ref_spoken_as_single_digits_is_joined(span):
    payment, _ = run(f"paid for {span} ok", (span, "invoice number"))
    assert payment.invoice_ref == "INV-2241"


def test_invoice_ref_date_like_span_is_not_joined():
    payment, _ = run("invoice 2026-11-20", ("2026-11-20", "invoice number"))
    assert payment.invoice_ref == "INV-2026"


def test_fallback_invoice_ref_joins_spoken_digits_and_keeps_them_out_of_amount():
    payment, _ = run("मैंने invoice 2-2-4-1 के लिए 8,500 रुपये भेज दिये")
    assert payment.invoice_ref == "INV-2241"
    assert payment.amount == 8500


@pytest.mark.parametrize("span", ["412345678901", "UTR 412345678901", "4123 4567 8901"])
def test_upi_ref_normalisation(span):
    payment, _ = run(f"done, {span}.", (span, "UPI reference"))
    assert payment.upi_ref == "412345678901"


def test_upi_ref_that_is_not_12_digits_is_rejected():
    payment, _ = run("ref 12345", ("12345", "UPI reference"))
    assert payment.upi_ref is None


def test_payer_name():
    payment, _ = run("from  Ramesh Kumar ", (" Ramesh Kumar ", "payer name"))
    assert payment.payer_name == "Ramesh Kumar"


@pytest.mark.parametrize(
    ("span", "expected"),
    [
        ("12/03/2025", date(2025, 3, 12)),
        ("12-03-2025", date(2025, 3, 12)),
        ("12.03.25", date(2025, 3, 12)),
        ("2025-03-12", date(2025, 3, 12)),
        ("12 March 2025", date(2025, 3, 12)),
        ("12 Mar 2025", date(2025, 3, 12)),
    ],
)
def test_date_normalisation(span, expected):
    payment, _ = run(f"paid on {span}", (span, "date"))
    assert payment.paid_on == expected


def test_unparseable_date_is_none():
    payment, _ = run("paid yesterday", ("yesterday", "date"))
    assert payment.paid_on is None


def test_highest_scoring_span_wins():
    text = "paid 500 of 15000"
    payment, _ = run(text, ("500", "amount", 0.6), ("15000", "amount", 0.95))
    assert payment.amount == 15000


def test_falls_back_to_regex_when_sie_finds_nothing_and_records_it():
    text = "paid ₹15,000 for bill 2234 UTR 412345678901"
    payment, _ = run(text)
    assert payment.amount == 15000
    assert payment.invoice_ref == "INV-2234"
    assert payment.upi_ref == "412345678901"
    assert {e["label"] for e in payment.entities} == {"amount", "invoice number", "UPI reference"}
    assert all(e["source"] == "fallback" for e in payment.entities)
    amount = next(e for e in payment.entities if e["label"] == "amount")
    assert text[amount["start"] : amount["end"]] == amount["text"]


def test_fallback_amount_ignores_invoice_and_upi_numbers():
    payment, _ = run("invoice 2234 ke liye 15000 bheje, ref 412345678901")
    assert payment.amount == 15000


def test_sie_item_error_raises_instead_of_falling_back():
    client = StubClient([], error={"code": "model_unavailable", "message": "worker down"})
    with pytest.raises(SieExtractionError) as excinfo:
        SieExtractor(client, MODEL).extract("paid ₹15,000 for bill 2234")
    assert excinfo.value.code == "model_unavailable"
    assert excinfo.value.message == "worker down"
    assert "model_unavailable" in str(excinfo.value)


@pytest.mark.parametrize(
    "text",
    ["9876543210 se 15000 bheja", "+91 9876543210 se 15000 bheja", "+919876543210 se 15000 bheja"],
)
def test_fallback_amount_ignores_mobile_numbers(text):
    payment, _ = run(text)
    assert payment.amount == 15000


def test_fallback_amount_understands_lakh():
    payment, _ = run("maine 1.5 lakh bheje")
    assert payment.amount == 150000


def test_fallback_handles_devanagari_digits():
    payment, _ = run("मैंने १५००० भेज दिए")
    assert payment.amount == 15000
    assert payment.language == Language.HINDI


def test_no_fallback_entry_when_sie_found_the_field():
    text = "maine 15000 bhej diya for invoice 2234"
    payment, _ = run(text, ("15000", "amount"), ("invoice 2234", "invoice number"))
    assert [e["source"] for e in payment.entities] == ["sie", "sie"]


def test_fallback_used_when_sie_span_does_not_normalise():
    text = "paid fifteen thousand, Rs 15000"
    payment, _ = run(text, ("fifteen thousand", "amount"))
    assert payment.amount == 15000
    assert [e["source"] for e in payment.entities if e["label"] == "amount"] == ["sie", "fallback"]


def test_nothing_found():
    payment, _ = run("hello there")
    assert (payment.amount, payment.invoice_ref, payment.upi_ref, payment.payer_name, payment.paid_on) == (None,) * 5
    assert payment.entities == []


@pytest.mark.live
def test_live_sie_extract_spec_example():
    settings = get_settings()
    if not settings.sie_api_key:
        pytest.skip("SIE_API_KEY not set")
    from app.sie.client import make_client

    extractor = SieExtractor(make_client(settings), settings.sie_extract_model)
    payment = extractor.extract("maine 15000 bhej diya for invoice 2234")
    assert payment.amount == 15000
    assert payment.invoice_ref == "INV-2234"
    assert payment.language == Language.HINGLISH
    sources = {e["label"]: e["source"] for e in payment.entities if e["label"] in ("amount", "invoice number")}
    assert sources == {"amount": "sie", "invoice number": "sie"}


@pytest.mark.live
def test_live_sie_extract_hindi_spoken_digit_invoice_ref():
    settings = get_settings()
    if not settings.sie_api_key:
        pytest.skip("SIE_API_KEY not set")
    from app.sie.client import make_client

    extractor = SieExtractor(make_client(settings), settings.sie_extract_model)
    payment = extractor.extract("मैंने invoice 2-2-4-1 के लिए 8,500 रुपये भीज दिये हैं।")
    assert payment.invoice_ref == "INV-2241"
    assert payment.amount == 8500
