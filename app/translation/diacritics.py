"""Persian diacritics and phonetic vocalization helpers for TTS.

Injects explicit vowel diacritics (َ ِ ُ ّ) on phonetically ambiguous words
and homographs (e.g., 'یکدَست' instead of 'یکدِست') so TTS models pronounce
spoken Persian naturally and accurately without phonetic errors.
"""

from __future__ import annotations

import re

# Persian / Arabic diacritical marks
FATHA = "\u064e"  # َ (a)
DAMMA = "\u064f"  # ُ (o)
KASRA = "\u0650"  # ِ (e)
SHADDA = "\u0651"  # ّ (gemination / double consonant)
SUKUN = "\u0652"  # ْ
ALL_DIACRITICS = "\u064b\u064c\u064d\u064e\u064f\u0650\u0651\u0652\u0653\u0670"

# Regular expression to remove diacritics
_RE_DIACRITICS = re.compile(f"[{ALL_DIACRITICS}]")

# Curated dictionary of words commonly misread by Persian TTS models
# mapping plain unvocalized forms to phonetically explicit forms.
PERSIAN_PRONUNCIATION_MAP: dict[str, str] = {
    # The exact issue raised by user: یکدست (read as yek-dest instead of yek-dast)
    "یکدست": f"یکد{FATHA}ست",
    "یک دست": f"یک د{FATHA}ست",
    "یک‌دست": f"یک‌د{FATHA}ست",
    "یکدستی": f"یکد{FATHA}ستی",
    # Common ambiguous words & homographs in speech & tech
    "درصد": f"د{FATHA}رص{FATHA}د",
    "درصدی": f"د{FATHA}رص{FATHA}دی",
    "پشت": f"پ{DAMMA}شت",
    "پشتی": f"پ{DAMMA}شتی",
    "پشتیبانی": f"پ{DAMMA}شتیبانی",
    "مهم": f"م{DAMMA}ه{FATHA}م{SHADDA}",
    "مهمی": f"م{DAMMA}ه{FATHA}م{SHADDA}ی",
    "مهمتر": f"م{DAMMA}ه{FATHA}م{SHADDA}‌تر",
    "مهم‌تر": f"م{DAMMA}ه{FATHA}م{SHADDA}‌تر",
    "مهمترین": f"م{DAMMA}ه{FATHA}م{SHADDA}‌ترین",
    "مهم‌ترین": f"م{DAMMA}ه{FATHA}م{SHADDA}‌ترین",
    "مدل": f"م{DAMMA}د{FATHA}ل",
    "مدل‌ها": f"م{DAMMA}د{FATHA}ل‌ها",
    "مدل ها": f"م{DAMMA}د{FATHA}ل‌ها",
    "مدلی": f"م{DAMMA}د{FATHA}لی",
    "توجه": f"ت{FATHA}و{FATHA}ج{SHADDA}ه",
    "دست کم": f"د{FATHA}ست‌ک{FATHA}م",
    "دست‌کم": f"د{FATHA}ست‌ک{FATHA}م",
    "به دست": f"به د{FATHA}ست",
    "به‌دست": f"به‌د{FATHA}ست",
    "از دست": f"از د{FATHA}ست",
    "از‌دست": f"از‌د{FATHA}ست",
    "در دست": f"در د{FATHA}ست",
    "شکل": f"ش{KASRA}کل",
    "شکلی": f"ش{KASRA}کلی",
    "شکل‌ها": f"ش{KASRA}کل‌ها",
    "مثل": f"م{KASRA}ثل",
    "مثلا": f"م{FATHA}ث{FATHA}لاً",
    "مثلاً": f"م{FATHA}ث{FATHA}لاً",
    "عنصر": f"ع{DAMMA}نص{DAMMA}ر",
    "عناصر": f"ع{FATHA}ناص{KASRA}ر",
    "سفارش": f"س{KASRA}فار{KASRA}ش",
    "سفارشی": f"س{KASRA}فار{KASRA}شی",
    "سرعت": f"س{DAMMA}رع{FATHA}ت",
    "مختلف": f"م{DAMMA}خت{FATHA}ل{KASRA}ف",
    "بهترین": f"ب{KASRA}هت{FATHA}رین",
    "دقت": f"د{KASRA}ق{SHADDA}{FATHA}ت",
    "کلیک": f"ک{KASRA}لیک",
    "متقارن": f"م{DAMMA}ت{FATHA}قار{KASRA}ن",
    "مستطیل": f"م{DAMMA}ست{FATHA}طیل",
    "نسخه": f"ن{DAMMA}سخ{KASRA}ه",
    "پروژه": f"پ{DAMMA}روژ{KASRA}ه",
    "پست": f"پ{DAMMA}ست",
    "پست‌ها": f"پ{DAMMA}ست‌ها",
    "شش": f"ش{KASRA}ش",
    "چطور": f"چ{KASRA}طور",
    "چطوری": f"چ{KASRA}طوری",
    "چطورید": f"چ{KASRA}طورید",
    "خوش آمدید": f"خوش آم{FATHA}دید",
    "توسعه دهنده": f"توسعه‌د{FATHA}ه{FATHA}نده",
    "توسعه‌دهنده": f"توسعه‌د{FATHA}ه{FATHA}نده",
    "توسعه دهندگان": f"توسعه‌د{FATHA}ه{FATHA}ندگان",
}


def strip_diacritics(text: str) -> str:
    """Remove Arabic/Persian diacritics from text."""
    if not text:
        return ""
    return _RE_DIACRITICS.sub("", text)


def has_diacritics(word: str) -> bool:
    """Check if a word contains any vocalization diacritics."""
    return bool(_RE_DIACRITICS.search(word))


def apply_persian_diacritics(text: str) -> str:
    """Add explicit pronunciation diacritics to known ambiguous words in Persian text.

    Uses word-boundary awareness so prefixes/suffixes don't incorrectly match,
    and skips words that already have vocalization markers.
    """
    if not text or not text.strip():
        return text

    result = text
    # Sort phrases by length descending to match multi-word phrases first (e.g. 'به دست' before 'دست')
    sorted_items = sorted(PERSIAN_PRONUNCIATION_MAP.items(), key=lambda kv: len(kv[0]), reverse=True)

    for plain, vocalized in sorted_items:
        pattern = rf"(?<![\u0621-\u064A\u067E\u0686\u0698\u06A9\u06AF\u06CC]){re.escape(plain)}(?![\u0621-\u064A\u067E\u0686\u0698\u06A9\u06AF\u06CC{ALL_DIACRITICS}])"
        result = re.sub(pattern, vocalized, result)

    return result
