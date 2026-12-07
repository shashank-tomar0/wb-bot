import pytest

from app.phones import normalise_phone


@pytest.mark.parametrize(
    "raw",
    ["+919876543210", "whatsapp:+919876543210", "+91 98765 43210", "+91-98765-43210", "whatsapp:+91 (98765) 43210"],
)
def test_normalises_to_e164(raw):
    assert normalise_phone(raw) == "+919876543210"


@pytest.mark.parametrize("raw", ["9876543210", "", "whatsapp:", "+0123456789", "+91abc"])
def test_rejects_non_e164(raw):
    with pytest.raises(ValueError):
        normalise_phone(raw)
