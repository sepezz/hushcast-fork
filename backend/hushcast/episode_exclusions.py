"""Literal, case-insensitive title exclusions scoped to a single podcast."""
from __future__ import annotations

import unicodedata


def _fold(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def normalize_exclusions(value: str | None) -> str | None:
    phrases = {}
    for line in (value or "").splitlines():
        phrase = line.strip()
        if phrase:
            phrases.setdefault(_fold(phrase), phrase)
    return "\n".join(phrases.values()) or None


def matching_exclusion(title: str, rules: str | None) -> str | None:
    folded = _fold(title)
    for line in (rules or "").splitlines():
        phrase = line.strip()
        if phrase and _fold(phrase) in folded:
            return phrase
    return None
