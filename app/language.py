import re

from app.domain import Language

DEVANAGARI = re.compile(r"[\u0900-\u097F]")
WORD = re.compile(r"[a-z]+")
HINGLISH_MARKERS = frozenset(
    {
        "aaj",
        "aapka",
        "abhi",
        "baaki",
        "baki",
        "bhai",
        "bhej",
        "bheja",
        "bheje",
        "bhejdiya",
        "diya",
        "diye",
        "gaya",
        "hai",
        "hain",
        "haan",
        "hua",
        "kal",
        "kar",
        "karo",
        "kiya",
        "maine",
        "mera",
        "meri",
        "nahi",
        "paisa",
        "paise",
        "rupaye",
        "wala",
    }
)


def detect_language(text: str) -> Language:
    if DEVANAGARI.search(text):
        return Language.HINDI
    if HINGLISH_MARKERS.intersection(WORD.findall(text.lower())):
        return Language.HINGLISH
    return Language.ENGLISH
