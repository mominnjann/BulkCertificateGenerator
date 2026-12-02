"""Input validation and filename sanitisation (pure functions, no I/O)."""
from __future__ import annotations

import re
import unicodedata

MAX_FILENAME_CHARS = 100
_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]')
_WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL",
    *{f"COM{i}" for i in range(1, 10)},
    *{f"LPT{i}" for i in range(1, 10)},
}


class ValidationError(ValueError):
    """User-facing validation problem."""


def normalise_text(text: str) -> str:
    """NFC-normalise and drop control characters (keeps normal spaces)."""
    text = unicodedata.normalize("NFC", text)
    return "".join(ch for ch in text if ch in "\n\t " or unicodedata.category(ch)[0] != "C")


def validate_description(text: str | None, max_length: int = 1000) -> str:
    """Return a clean description or raise ValidationError.

    Punctuation and inner spacing are preserved; only the ends are stripped and
    line breaks are turned into single spaces (the certificate wraps by itself).
    """
    if text is None or not text.strip():
        raise ValidationError("Description cannot be empty.")
    cleaned = normalise_text(text)
    cleaned = re.sub(r"\s*[\r\n]+\s*", " ", cleaned).strip()
    if not cleaned:
        raise ValidationError("Description cannot be empty.")
    if len(cleaned) > max_length:
        raise ValidationError(f"Description is too long ({len(cleaned)} characters, max {max_length}).")
    return cleaned


def parse_names(text: str | None, max_names: int = 300, max_name_length: int = 80) -> list[str]:
    """Split a comma separated list into clean participant names."""
    if text is None or not text.strip():
        raise ValidationError("No participant names provided.")
    # Allow full-width / Arabic / Devanagari-style separators users often type.
    parts = re.split(r"[,\uff0c\u060c\n]", normalise_text(text))
    names: list[str] = []
    for index, raw in enumerate(parts, start=1):
        name = re.sub(r"\s+", " ", raw).strip()
        if not name:
            raise ValidationError(
                f"Empty participant name at position {index}. Check for doubled or trailing commas."
            )
        if len(name) > max_name_length:
            raise ValidationError(f"Name #{index} is too long ({len(name)} characters, max {max_name_length}).")
        names.append(name)
    if len(names) > max_names:
        raise ValidationError(f"Too many participants ({len(names)}). Maximum is {max_names}.")
    return names


def sanitize_filename(name: str, fallback: str = "certificate", replace_spaces: bool = False) -> str:
    """Make a string safe as a single path component (no traversal, no separators)."""
    s = normalise_text(name)
    s = _FORBIDDEN.sub("", s)
    s = re.sub(r"\s+", "_" if replace_spaces else " ", s).strip()
    s = s.replace("..", ".")
    s = s.strip(" ._")
    if replace_spaces:
        s = re.sub(r"_+", "_", s)
    s = s[:MAX_FILENAME_CHARS].rstrip(" ._")
    if not s or s.upper() in _WINDOWS_RESERVED:
        s = f"{fallback}_{s}" if s else fallback
    return s


def sanitize_event_name(name: str) -> str:
    """'EDS SBC' -> 'EDS_SBC' (used for the ZIP name and its inner folder)."""
    if name is None or not name.strip():
        raise ValidationError("Event name cannot be empty.")
    cleaned = sanitize_filename(name, fallback="event", replace_spaces=True)
    return cleaned


def unique_filename(base: str, used: set[str], ext: str = ".png") -> str:
    """Return a collision-free filename, adding _2, _3 ... (case-insensitive)."""
    base = sanitize_filename(base)
    candidate = f"{base}{ext}"
    counter = 2
    while candidate.casefold() in used:
        candidate = f"{base}_{counter}{ext}"
        counter += 1
    used.add(candidate.casefold())
    return candidate


def extract_command_argument(text: str | None) -> str:
    """Return everything after '/command' or '/command@bot', whitespace preserved."""
    if not text:
        return ""
    parts = text.split(None, 1)
    return parts[1].strip() if len(parts) > 1 else ""
