"""Tiny bold markup: **bold** (what Telegram bold entities are converted to)."""
from __future__ import annotations

MARK = "**"


def parse_markup(text: str) -> tuple[str, list[bool]]:
    """Return (plain_text, bold_mask) with one mask entry per plain character."""
    plain: list[str] = []
    mask: list[bool] = []
    bold = False
    i = 0
    while i < len(text):
        if text.startswith(MARK, i):
            bold = not bold
            i += len(MARK)
            continue
        plain.append(text[i])
        mask.append(bold)
        i += 1
    return "".join(plain), mask


def segments(text: str) -> list[tuple[str, bool]]:
    plain, mask = parse_markup(text)
    out: list[tuple[str, bool]] = []
    for ch, b in zip(plain, mask):
        if out and out[-1][1] == b:
            out[-1] = (out[-1][0] + ch, b)
        else:
            out.append((ch, b))
    return out


def strip_markup(text: str) -> str:
    return parse_markup(text)[0]


def entities_to_markup(text: str, entities) -> str:
    """Wrap Telegram bold entities in ** markers. Offsets are UTF-16 code units."""
    if not text or not entities:
        return text or ""
    u16 = text.encode("utf-16-le")
    spans = sorted(
        ((e.offset, e.offset + e.length) for e in entities if getattr(e, "type", None) == "bold"),
        reverse=True,
    )
    for start, end in spans:
        a, b = u16[: start * 2], u16[start * 2: end * 2]
        c = u16[end * 2:]
        u16 = a + MARK.encode("utf-16-le") + b + MARK.encode("utf-16-le") + c
    return u16.decode("utf-16-le")
