"""PII guards: mask personal data before it leaves the process (traces), and refuse to store card numbers.

`redact(obj)` masks, in every string it finds (recursing through dicts, lists, tuples, sets, Pydantic models
and dataclasses):
    card-number-like digit runs (13-19 digits, spaces or dashes allowed)  → [CARD]
    email addresses                                                        → [EMAIL]
    phone numbers (US / NANP formats, optional +1)                         → [PHONE]
    street addresses ("1234 108th Ave NE", "500 Pine Street, Apt 4")       → [ADDRESS]
It also rounds `home_lat` / `home_lon` values to 2 decimals (about 1 km).

Regex masking is best effort: it over-masks rather than under-masks (any 13-19 digit run counts as a card),
and it cannot recognise every address format. It is a trace-export filter, not a substitute for keeping PII
out of prompts in the first place.
"""

from __future__ import annotations

import dataclasses
import re
from typing import Any

from pydantic import BaseModel

CARD_MASK, EMAIL_MASK, PHONE_MASK, ADDRESS_MASK = "[CARD]", "[EMAIL]", "[PHONE]", "[ADDRESS]"

# 13-19 digits, single spaces or dashes allowed between them ("4111 1111 1111 1111", "4111-1111-...").
CARD_RE = re.compile(r"(?<![\d.])\d(?:[ -]?\d){12,18}(?![\d])")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"(?<![\w.])(?:\+?1[ .-]?)?(?:\(\d{3}\)|\d{3})[ .-]?\d{3}[ .-]?\d{4}(?![\w])")
_SUFFIX = (
    r"(?:St|Street|Ave|Avenue|Rd|Road|Blvd|Boulevard|Dr|Drive|Ln|Lane|Way|Ct|Court|Pl|Place|Pkwy|Parkway|"
    r"Hwy|Highway|Ter|Terrace|Cir|Circle|Loop|Sq|Square)"
)
ADDRESS_RE = re.compile(
    r"\b\d{1,6}\s+"  # house number
    r"(?:(?:[NSEW]|NE|NW|SE|SW|North|South|East|West)\.?\s+)?"  # leading direction
    r"(?:[A-Za-z0-9][\w'.-]*\s+){0,4}?"  # street name words ("108th", "Martin Luther King Jr")
    + _SUFFIX
    + r"\b\.?"
    r"(?:\s+(?:NE|NW|SE|SW|N|S|E|W)\b)?"  # trailing direction
    r"(?:,?\s*(?:Apt|Unit|Suite|Ste|#)\.?\s*[\w-]+)?",  # unit
    re.IGNORECASE,
)
_ROUND_KEYS = {"home_lat", "home_lon"}
_MAX_DEPTH = 40


def redact_text(text: str) -> str:
    """Mask card numbers, emails, phones and street addresses in one string (cards first: longest digits)."""
    text = CARD_RE.sub(CARD_MASK, text)
    text = EMAIL_RE.sub(EMAIL_MASK, text)
    text = PHONE_RE.sub(PHONE_MASK, text)
    return ADDRESS_RE.sub(ADDRESS_MASK, text)


def redact(obj: Any, _depth: int = 0) -> Any:
    """Return a copy of `obj` with PII masked in every string. Unknown objects are returned unchanged."""
    if _depth > _MAX_DEPTH:
        return "[TRUNCATED]"
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, bool | int | float) or obj is None:
        return obj
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            if k in _ROUND_KEYS and isinstance(v, float):
                out[k] = round(v, 2)
            else:
                out[k] = redact(v, _depth + 1)
        return out
    if isinstance(obj, list | tuple):
        return [redact(v, _depth + 1) for v in obj]
    if isinstance(obj, set | frozenset):
        return sorted((redact(v, _depth + 1) for v in obj), key=str)
    if isinstance(obj, BaseModel):
        return redact(obj.model_dump(mode="json"), _depth + 1)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return redact(dataclasses.asdict(obj), _depth + 1)
    return obj


def contains_card_number(text: str) -> bool:
    """True if `text` holds something that looks like a full card number (13-19 digits)."""
    return bool(CARD_RE.search(text))


class CardNumberRefused(ValueError):
    """Raised when a card number would be stored. CartRoute keeps card METADATA only (AGENTS.md)."""


def card_number_fields(obj: Any, path: str = "") -> list[str]:
    """Paths of string fields (recursing like `redact`) that contain a card-number-like digit run.

    URLs in `source` fields are skipped: product and page ids in URLs can be long digit runs.
    """
    found: list[str] = []
    if isinstance(obj, str):
        if contains_card_number(obj):
            found.append(path or "<value>")
    elif isinstance(obj, BaseModel):
        found += card_number_fields(obj.model_dump(mode="json"), path)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("source", "source_ref") and isinstance(v, str) and v.startswith(("http://", "https://")):
                continue
            found += card_number_fields(v, f"{path}.{k}" if path else str(k))
    elif isinstance(obj, list | tuple):
        for i, v in enumerate(obj):
            found += card_number_fields(v, f"{path}[{i}]")
    return found
