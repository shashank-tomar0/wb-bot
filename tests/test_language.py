import pytest

from app.domain import Language
from app.language import detect_language


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("मैंने 15000 भेज दिए", Language.HINDI),
        ("invoice 2234 ka paisa भेजा", Language.HINDI),
        ("maine 15000 bhej diya for invoice 2234", Language.HINGLISH),
        ("Payment kar diya hai", Language.HINGLISH),
        ("Bhai PAISA bheja", Language.HINGLISH),
        ("I paid 15000 for invoice 2234", Language.ENGLISH),
        ("Paid the karate class fee", Language.ENGLISH),
        ("", Language.ENGLISH),
        ("paid १५००० for invoice २२३४", Language.ENGLISH),
        ("maine १५००० bhej diya", Language.HINGLISH),
    ],
)
def test_detect_language(text, expected):
    assert detect_language(text) == expected
