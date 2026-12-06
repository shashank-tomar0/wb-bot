import re

_SEPARATORS = re.compile(r"[\s\-()]")
_E164 = re.compile(r"\+[1-9]\d{7,14}")


def normalise_phone(raw: str) -> str:
    """'whatsapp:+91 98765-43210' -> '+919876543210'. Raises ValueError for anything that is not E.164."""
    phone = _SEPARATORS.sub("", raw.removeprefix("whatsapp:"))
    if not _E164.fullmatch(phone):
        raise ValueError(f"not an international phone number: {raw!r}")
    return phone
