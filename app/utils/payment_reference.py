"""Short transfer references buyers add to bank transfer descriptions.

``SUO-`` plus the invoice's numeric id in Crockford base 32 (no I, L, O or U),
padded to four characters. Decoding tolerates the case, spacing and look-alike
letters people type into banking apps, so a pasted bank narration finds its invoice.
"""

from __future__ import annotations

import re

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_LOOKALIKES = str.maketrans({"O": "0", "I": "1", "L": "1"})
_PATTERN = re.compile(r"SUO[\s\-_/.:]*([0-9A-Z]{4,8})(?![0-9A-Z])", re.IGNORECASE)


def encode(invoice_pk: int) -> str:
    digits = ""
    value = invoice_pk
    while value:
        value, remainder = divmod(value, 32)
        digits = _ALPHABET[remainder] + digits
    return f"SUO-{digits.rjust(4, '0')}"


def candidate_invoice_pks(text: str | None) -> list[int]:
    """Invoice ids a reference in ``text`` could mean, e.g. from a pasted bank narration.

    Banks sometimes glue the next word onto the code, so every prefix of at least
    four characters is a candidate; callers match them within one business.
    """
    match = _PATTERN.search(text or "")
    if not match:
        return []
    code = match.group(1).upper().translate(_LOOKALIKES)
    candidates: list[int] = []
    value = 0
    for position, char in enumerate(code, start=1):
        if char not in _ALPHABET:
            break
        value = value * 32 + _ALPHABET.index(char)
        if position >= 4 and value:
            candidates.append(value)
    return candidates
