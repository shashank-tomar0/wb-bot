import re

from app.domain import Language

# Devanagari letters only. Devanagari digits (U+0966-U+096F) appear in any-language payment texts.
DEVANAGARI = re.compile(r"[\u0904-\u0939\u093D\u0950\u0958-\u0961\u0971-\u097F]")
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
