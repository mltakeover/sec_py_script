"""Arabic text and digit normalisation used before any matching."""
from __future__ import annotations

import re
import unicodedata

_ARABIC_INDIC = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_DIACRITICS = re.compile(r"[ؐ-ًؚ-ٰٟۖ-ۭ]")
_TATWEEL = "ـ"
_PUNCT = re.compile(r"[؟?!:\.\،,\-–_()\[\]\"'«»]")
_SPACES = re.compile(r"\s+")


def digits_to_latin(text: str) -> str:
    """Arabic-Indic and Persian digits -> 0-9."""
    return (text or "").translate(_ARABIC_INDIC)


def norm_key(text: str) -> str:
    """Normalise a survey question so spelling variants compare equal.

    Removes diacritics, tatweel and punctuation, unifies alef/yaa/taa-marbuta forms,
    lower-cases Latin text and collapses whitespace (real data has double spaces).
    """
    t = unicodedata.normalize("NFKC", text or "")
    t = digits_to_latin(t)
    t = _DIACRITICS.sub("", t).replace(_TATWEEL, "")
    t = re.sub("[أإآٱ]", "ا", t)
    t = t.replace("ى", "ي").replace("ة", "ه").replace("ؤ", "و").replace("ئ", "ي")
    t = _PUNCT.sub(" ", t)
    t = _SPACES.sub(" ", t).strip().lower()
    return t


def norm_answer(text: str) -> str:
    """Lighter normalisation for answers: keeps hyphens so 'Yes - detail' can be split."""
    t = unicodedata.normalize("NFKC", text or "")
    t = digits_to_latin(t)
    t = _DIACRITICS.sub("", t).replace(_TATWEEL, "")
    t = re.sub("[أإآٱ]", "ا", t).replace("ى", "ي").replace("ة", "ه").replace("ئ", "ي")
    return _SPACES.sub(" ", t).strip()


def has_arabic(text: str) -> bool:
    return bool(re.search(r"[؀-ۿ]", text or ""))
