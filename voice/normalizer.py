"""Deterministic Indian English number & currency normalizer (no LLM)."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

_ONES: dict[str, int] = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
}

_TENS: dict[str, int] = {
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}

_SCALES: dict[str, int] = {
    "hundred": 100,
    "k": 1_000,
    "thousand": 1_000,
    "lakh": 100_000,
    "lakhs": 100_000,
    "lac": 100_000,
    "lacs": 100_000,
    "crore": 10_000_000,
    "crores": 10_000_000,
}

_FILLER_WORDS = {
    "a",
    "an",
    "and",
    "rs",
    "inr",
    "rupee",
    "rupees",
    "budget",
    "around",
    "about",
    "approx",
    "approximately",
    "only",
    "is",
    "my",
    "for",
    "of",
}


def _parse_decimal(token: str) -> Decimal | None:
    try:
        return Decimal(token)
    except InvalidOperation:
        return None


def _tokens_to_rupees(tokens: list[str]) -> Decimal | None:
    """Convert a sequence of normalized number/scale tokens into a Decimal rupee amount."""
    total = Decimal(0)
    current = Decimal(0)
    seen_number = False

    for tok in tokens:
        if tok in _ONES:
            current += _ONES[tok]
            seen_number = True
        elif tok in _TENS:
            current += _TENS[tok]
            seen_number = True
        elif tok in _SCALES:
            scale = Decimal(_SCALES[tok])
            if not seen_number and current == 0:
                current = Decimal(1)
            if scale == 100:
                current *= scale
            else:
                total += current * scale
                current = Decimal(0)
            seen_number = True
        else:
            val = _parse_decimal(tok)
            if val is not None:
                current += val
                seen_number = True

    if not seen_number:
        return None
    return total + current


def parse_indian_currency_to_paise(text: str) -> int | None:
    """Convert spoken or formatted Indian currency text into exact integer paise."""
    if not text or not text.strip():
        return None

    cleaned = text.lower().strip()
    cleaned = cleaned.replace("₹", " ")
    cleaned = re.sub(r"\brs\.?\s*", " ", cleaned)
    # Remove commas inside numbers like 28,500
    cleaned = re.sub(r"(?<=\d),(?=\d)", "", cleaned)
    # Split attached scale suffixes like 2.5k or 1.2lakhs
    cleaned = re.sub(r"(\d+(?:\.\d+)?)\s*(k|lakhs?|lacs?|crores?|hundred|thousand)\b", r"\1 \2", cleaned)
    cleaned = cleaned.replace("-", " ")

    # Extract optional trailing paise clause, e.g. "and 50 paise"
    paise_extra = 0
    paise_match = re.search(r"\b(\d+)\s*paise\b", cleaned)
    if paise_match:
        paise_extra = int(paise_match.group(1))
        cleaned = cleaned[: paise_match.start()] + " " + cleaned[paise_match.end() :]
        # If the entire input was just "50 paise"
        if not re.sub(r"[^a-z0-9.]", "", cleaned):
            return paise_extra

    raw_tokens = re.findall(r"[a-z]+|\d+(?:\.\d+)?", cleaned)
    num_tokens = [
        tok
        for tok in raw_tokens
        if tok in _ONES or tok in _TENS or tok in _SCALES or _parse_decimal(tok) is not None
    ]
    if not num_tokens:
        return None

    rupees = _tokens_to_rupees(num_tokens)
    if rupees is None:
        return None

    return int((rupees * 100).to_integral_value()) + paise_extra


def format_paise_for_speech(paise: int) -> str:
    """Format integer paise cleanly for TTS speech (e.g. '19,830 rupees')."""
    sign = "minus " if paise < 0 else ""
    abs_paise = abs(paise)
    rupees, rem_paise = divmod(abs_paise, 100)
    rupee_unit = "rupee" if rupees == 1 else "rupees"
    if rem_paise == 0:
        return f"{sign}{rupees:,} {rupee_unit}"
    paisa_unit = "paisa" if rem_paise == 1 else "paise"
    return f"{sign}{rupees:,} {rupee_unit} and {rem_paise} {paisa_unit}"
