"""Font handling: private fontconfig setup + text measurement.

The template uses the font names "Calibri (MS)", "Calibri (MS) Bold", "Unna" and
"Montserrat". "Calibri (MS)" is not a real installed font name, so LibreOffice
would silently substitute a different (wider) font and break the layout.
We therefore write a *private* fontconfig file that
  * maps the Calibri names to Carlito (metric-compatible with Calibri),
  * adds the project's ./fonts directory (Unna, Montserrat).
The system fontconfig is never modified.
"""
from __future__ import annotations

import os
import subprocess
from functools import lru_cache
from pathlib import Path

from PIL import ImageFont

_FALLBACK_FILES = [
    "/usr/share/fonts/truetype/crosextra/Carlito-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
]
_FALLBACK_BOLD = [
    "/usr/share/fonts/truetype/crosextra/Carlito-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
]


def ensure_fontconfig(fonts_dir: Path, work_dir: Path) -> Path:
    """Write (or refresh) the private fontconfig file and return its path."""
    cfg_dir = Path(work_dir) / "fontconfig"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    conf = cfg_dir / "fonts.conf"
    content = f"""<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "fonts.dtd">
<fontconfig>
  <include ignore_missing="yes">/etc/fonts/fonts.conf</include>
  <dir>{Path(fonts_dir).resolve()}</dir>
  <cachedir>{(cfg_dir / "cache").resolve()}</cachedir>
  <match target="pattern">
    <test name="family" qual="any"><string>Calibri (MS) Bold</string></test>
    <edit name="family" mode="assign" binding="strong"><string>Carlito</string></edit>
    <edit name="weight" mode="assign" binding="strong"><const>bold</const></edit>
  </match>
  <alias binding="same"><family>Calibri (MS)</family><prefer><family>Carlito</family></prefer></alias>
  <alias binding="same"><family>Calibri</family><prefer><family>Carlito</family></prefer></alias>
</fontconfig>
"""
    if not conf.exists() or conf.read_text(encoding="utf-8") != content:
        conf.write_text(content, encoding="utf-8")
    return conf


def font_env(conf: Path | None) -> dict[str, str]:
    env = os.environ.copy()
    if conf:
        env["FONTCONFIG_FILE"] = str(conf)
    return env


@lru_cache(maxsize=64)
def resolve_font_file(family: str, bold: bool, conf: str | None) -> str:
    """Return a font file path for *family* using the private fontconfig."""
    pattern = f"{family}:weight=bold" if bold else family
    try:
        out = subprocess.run(
            ["fc-match", "-f", "%{file}", pattern],
            env=font_env(Path(conf) if conf else None),
            capture_output=True, text=True, timeout=15,
        ).stdout.strip()
        if out and Path(out).exists():
            return out
    except (OSError, subprocess.SubprocessError):
        pass
    for cand in (_FALLBACK_BOLD if bold else _FALLBACK_FILES):
        if Path(cand).exists():
            return cand
    raise RuntimeError("No usable font found for text measurement (install fonts-crosextra-carlito).")


@lru_cache(maxsize=64)
def _load(font_file: str) -> ImageFont.FreeTypeFont:
    # Measure at a large size, scale down: avoids integer-pixel rounding errors.
    return ImageFont.truetype(font_file, 200)


def text_width_pt(text: str, font_file: str, size_pt: float) -> float:
    return _load(font_file).getlength(text) * size_pt / 200.0


def wrap_lines(text: str, font_file: str, size_pt: float, max_width_pt: float) -> list[str]:
    """Greedy word wrap (a single over-long word is kept on its own line)."""
    words = text.split(" ")
    lines: list[str] = []
    current = ""
    for word in words:
        trial = word if not current else f"{current} {word}"
        if current and text_width_pt(trial, font_file, size_pt) > max_width_pt:
            lines.append(current)
            current = word
        else:
            current = trial
    if current:
        lines.append(current)
    return lines


def has_complex_script(text: str) -> bool:
    """True when the text goes beyond Latin/Greek/Cyrillic (fallback fonts, wider/unknown metrics)."""
    return any(ord(c) > 0x052F for c in text)


def wrap_rich(plain: str, mask: list[bool], regular: str, bold: str, size_pt: float, max_width_pt: float) -> list[str]:
    """Word wrap where bold characters are measured with the bold font. Returns the lines (plain text)."""
    def width(a: int, b: int) -> float:
        total, i = 0.0, a
        while i < b:
            j = i
            while j < b and mask[j] == mask[i]:
                j += 1
            total += text_width_pt(plain[i:j], bold if mask[i] else regular, size_pt)
            i = j
        return total

    words, i = [], 0
    for w in plain.split(" "):
        words.append((i, i + len(w)))
        i += len(w) + 1
    lines: list[str] = []
    cur_start = cur_end = None
    for a, b in words:
        if cur_start is None:
            cur_start, cur_end = a, b
        elif width(cur_start, b) > max_width_pt:
            lines.append(plain[cur_start:cur_end])
            cur_start, cur_end = a, b
        else:
            cur_end = b
    if cur_start is not None:
        lines.append(plain[cur_start:cur_end])
    return lines
