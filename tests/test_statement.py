from datetime import date
from pathlib import Path

import pytest

from app.domain import Language
from app.statement import parse_statement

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
