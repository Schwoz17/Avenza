"""Name helpers shared by the bank adapters (Xtradot, Flutterwave)."""

from __future__ import annotations

import unicodedata


def display_name(name: str) -> str:
    """Bank names arrive in capitals ("NGOZI ADAOBI EZE"). Speak them as names.

    Some text-to-speech engines spell out all-caps words letter by letter, so
    the read-back uses "Ngozi Adaobi Eze". Mixed-case names are left alone.
    """
    name = " ".join((name or "").split())
    if not name or name != name.upper():
        return name
    return " ".join(part[:1].upper() + part[1:].lower() if part.isalpha() else part.title() for part in name.split())


def same_name(a: str, b: str) -> bool:
    """True when two names match ignoring case, accents and spacing."""

    def fold(text: str) -> str:
        text = unicodedata.normalize("NFKD", text or "")
        text = "".join(ch for ch in text if not unicodedata.combining(ch))
        return " ".join(text.casefold().split())

    return fold(a) == fold(b)
