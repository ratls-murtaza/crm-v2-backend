"""Phone numbers are stored as E.164 text (+919876543210)."""

import re

from .errors import ValidationFailed

_DIGITS = re.compile(r"\D+")


def to_e164(raw, default_country="91"):
    """Normalise common Indian formats: 9876543210, 09876543210, 919876543210,
    +91 98765-43210. Numbers already starting with '+' keep their country code."""
    if raw is None or str(raw).strip() == "":
        return None
    raw = str(raw).strip()
    digits = _DIGITS.sub("", raw)
    if raw.startswith("+"):
        number = digits
    elif raw.startswith("00"):
        number = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        number = default_country + digits[1:]
    elif len(digits) == 10:
        number = default_country + digits
    else:
        number = digits
    if not 8 <= len(number) <= 15:
        raise ValidationFailed("INVALID_PHONE", f"Not a valid phone number: {raw}")
    if number.startswith("91") and len(number) != 12:
        raise ValidationFailed("INVALID_PHONE", f"Indian numbers have 10 digits: {raw}")
    return "+" + number
