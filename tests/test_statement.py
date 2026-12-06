from datetime import date
from pathlib import Path

import pytest

from app.domain import Language
from app.statement import parse_statement, parse_statement_report

FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def test_hdfc_style_returns_only_credit_rows_with_upi_fields():
    payments = parse_statement(load("statement_hdfc.csv"))

    assert [(p.amount, p.upi_ref, p.payer_name, p.paid_on) for p in payments] == [
        (150000.00, "412345678901", "RAJESH TRADERS", date(2024, 4, 1)),
        (2500.50, "498765432109", "MEERA STORES", date(2024, 4, 3)),
    ]


def test_sbi_style_parses_iso_dates_and_skips_debits():
    payments = parse_statement(load("statement_sbi.csv"))

    assert [(p.amount, p.paid_on) for p in payments] == [
        (75000.00, date(2024, 4, 5)),
        (12345.00, date(2024, 4, 7)),
    ]
    assert payments[0].upi_ref == "411122223333"
    assert payments[0].payer_name == "GUPTA AND SONS"


def test_non_upi_credit_falls_back_to_ref_column_without_payer():
    payment = parse_statement(load("statement_sbi.csv"))[1]

    assert payment.upi_ref == "UTR998877"
    assert payment.payer_name is None


def test_payment_keeps_narration_language_and_audit_entity():
    payment = parse_statement(load("statement_hdfc.csv"))[1]

    assert payment.raw_text == "UPI/498765432109/MEERA STORES/ybl"
    assert payment.language == Language.ENGLISH
    assert payment.entities == [
        {
            "source": "statement",
            "row": 4,
            "columns": {
                "date": "Date",
                "narration": "Narration",
                "credit": "Deposit Amt.",
                "ref": "Chq./Ref.No.",
            },
        }
    ]


@pytest.mark.parametrize(
    "header",
    [
        "Value Date,Remarks,UTR,Cr",
        "Txn Date,Narration,Ref.No.,Credit",
    ],
)
def test_header_variants_are_recognised(header):
    csv_bytes = f"{header}\n01/04/2024,UPI/412345678901/RAJESH TRADERS/okaxis,X1,500\n".encode()

    [payment] = parse_statement(csv_bytes)

    assert (payment.amount, payment.upi_ref, payment.paid_on) == (500.0, "412345678901", date(2024, 4, 1))


def test_utf8_bom_is_ignored():
    csv_bytes = "\ufeffDate,Narration,Credit\n2024-04-01,CASH DEPOSIT,100\n".encode()

    assert parse_statement(csv_bytes)[0].amount == 100.0


def test_unknown_headers_raise_value_error_naming_them():
    with pytest.raises(ValueError, match="Posting Day.*Memo.*Amount"):
        parse_statement(b"Posting Day,Memo,Amount\n01/04/2024,x,1\n")


def one_row(narration: str, ref: str = "", credit: str = "500", day: str = "01/04/2026") -> bytes:
    return f"Date,Narration,Ref No,Credit\n{day},{narration},{ref},{credit}\n".encode()


@pytest.mark.parametrize(
    ("narration", "rrn", "payer"),
    [
        ("UPI/CR/412345678901/RAJESH TRADERS/HDFC/rajesh@okhdfc/Payment", "412345678901", "RAJESH TRADERS"),
        ("UPI-RAJESH TRADERS-rajesh@okaxis-HDFC0001234-412345678901-INV2234", "412345678901", "RAJESH TRADERS"),
        ("IMPS/P2A/412345678902/GUPTA ENTERPRISES/SBIN/XXXXXX1234", "412345678902", "GUPTA ENTERPRISES"),
    ],
)
def test_rrn_and_payer_found_in_slash_and_hyphen_narrations(narration, rrn, payer):
    [payment] = parse_statement(one_row(narration, ref="X1"))

    assert (payment.upi_ref, payment.payer_name) == (rrn, payer)


def test_hyphen_upi_narration_fills_invoice_ref():
    [payment] = parse_statement(one_row("UPI-RAJESH TRADERS-rajesh@okaxis-HDFC0001234-412345678901-INV2234"))

    assert payment.invoice_ref == "INV-2234"


def test_neft_narration_gives_payer_and_invoice_ref_with_ref_column_as_upi_ref():
    [payment] = parse_statement(one_row("NEFT CR-HDFC0000001-RAJESH TRADERS-SBIN0001234-INV2234", ref="N123456789"))

    assert (payment.payer_name, payment.invoice_ref, payment.upi_ref) == ("RAJESH TRADERS", "INV-2234", "N123456789")


def test_hyphenated_invoice_ref_is_kept():
    [payment] = parse_statement(one_row("NEFT CR-HDFC0000001-RAJESH TRADERS-INV-2234"))

    assert payment.invoice_ref == "INV-2234"


def test_sixteen_digit_ref_column_becomes_twelve_digit_rrn_when_narration_has_none():
    [payment] = parse_statement(one_row("CASH DEPOSIT BY RAJESH", ref="0000412345678901"))

    assert payment.upi_ref == "412345678901"


@pytest.mark.parametrize(
    ("day", "expected"),
    [
        ("01-04-2026", date(2026, 4, 1)),
        ("01/04/26", date(2026, 4, 1)),
        ("01 Apr 2026", date(2026, 4, 1)),
    ],
)
def test_more_date_formats_are_accepted(day, expected):
    [payment] = parse_statement(one_row("CASH DEPOSIT", day=day))

    assert payment.paid_on == expected


GOOD_AND_BAD_ROWS = b"""Date,Narration,Ref No,Credit
01/04/2026,UPI/412345678901/RAJESH TRADERS/okaxis,X1,500
02/04/2026,UPI/412345678902/MEERA STORES/ybl,X2,-
03/04/2026,UPI/412345678903/GUPTA AND SONS/oksbi,X3,abc
32/13/2026,UPI/412345678904/SHARMA/oksbi,X4,100
05/04/2026,UPI/412345678905/ACME/ybl,X5,"2,000.00"
"""


def test_malformed_rows_are_skipped_and_good_rows_returned():
    payments = parse_statement(GOOD_AND_BAD_ROWS)

    assert [p.upi_ref for p in payments] == ["412345678901", "412345678905"]


def test_report_lists_each_skipped_row_with_a_reason():
    payments, skipped = parse_statement_report(GOOD_AND_BAD_ROWS)

    assert len(payments) == 2
    assert [(s["source"], s["row"]) for s in skipped] == [("statement", 3), ("statement", 4), ("statement", 5)]
    assert all(s["skipped"] for s in skipped)


def test_unknown_headers_still_raise_from_report():
    with pytest.raises(ValueError):
        parse_statement_report(b"Posting Day,Memo,Amount\n01/04/2024,x,1\n")
