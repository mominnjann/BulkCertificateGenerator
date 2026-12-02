"""PPTX inspection and placeholder replacement.

Only the recipient-name and description placeholders are touched. Everything
else (background, logos, signatures, colours, run formatting) stays as-is.
The master template is never modified: every certificate starts from a fresh
``Presentation(template_path)`` and is saved under a different path.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

from pptx import Presentation
from pptx.util import Emu, Pt

from config import Config
from fonts import has_complex_script, resolve_font_file, text_width_pt, wrap_rich
from richtext import parse_markup, segments, strip_markup
import copy

A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"


class TemplateError(Exception):
    """Template missing/unreadable."""


class PlaceholderError(TemplateError):
    """Placeholder missing or ambiguous."""


class FitError(Exception):
    """Text cannot be made to fit its box."""


@dataclass
class Location:
    slide_index: int
    shape: object
    paragraph: object


# --------------------------------------------------------------------- inspect
def iter_shapes(shapes):
    """Yield every shape, descending into groups."""
    for shape in shapes:
        yield shape
        if shape.shape_type == 6:  # GROUP
            yield from iter_shapes(shape.shapes)


LOCATOR_PREFIX = "@shape:"


def make_locator(slide_index: int, shape_id: int) -> str:
    """Placeholder spec that selects a shape by id, whatever text it currently holds."""
    return f"{LOCATOR_PREFIX}{slide_index}:{shape_id}"


def is_locator(placeholder: str) -> bool:
    return placeholder.startswith(LOCATOR_PREFIX)


def _find_by_locator(prs, placeholder: str) -> list[Location]:
    try:
        s_idx, sid = (int(x) for x in placeholder[len(LOCATOR_PREFIX):].split(":"))
    except ValueError:
        return []
    if not 0 <= s_idx < len(prs.slides):
        return []
    for shape in iter_shapes(prs.slides[s_idx].shapes):
        if shape.shape_id == sid and shape.has_text_frame:
            for para in shape.text_frame.paragraphs:
                if para.text.strip():
                    return [Location(s_idx, shape, para)]
    return []


def _collapse_paragraphs(location: Location) -> None:
    """Existing text is being overwritten: keep only the chosen paragraph (and its formatting)."""
    keep = location.paragraph._p
    for para in list(location.shape.text_frame.paragraphs):
        if para._p is not keep:
            para._p.getparent().remove(para._p)


def find_placeholder(prs, placeholder: str) -> list[Location]:
    """Locate the paragraph to fill.

    *placeholder* is either the exact placeholder text (matched on the joined text
    of all runs, so text split over several runs still works) or a shape locator
    (``@shape:<slide>:<id>``) that selects a box whose existing text is overwritten.
    """
    if is_locator(placeholder):
        return _find_by_locator(prs, placeholder)
    wanted = placeholder.strip()
    found: list[Location] = []
    for s_idx, slide in enumerate(prs.slides):
        for shape in iter_shapes(slide.shapes):
            if not shape.has_text_frame:
                continue
            for para in shape.text_frame.paragraphs:
                if para.text.strip() == wanted:
                    found.append(Location(s_idx, shape, para))
    return found


def inspect_template(path: Path | str) -> str:
    """Human-readable report of slides, text shapes, runs, fonts and geometry."""
    prs = _open(path)
    lines = [
        f"Template: {Path(path).name}",
        f"Slide size: {prs.slide_width} x {prs.slide_height} EMU "
        f"({prs.slide_width / 914400:.2f} x {prs.slide_height / 914400:.2f} in), slides: {len(prs.slides)}",
    ]
    for s_idx, slide in enumerate(prs.slides):
        lines.append(f"\n== Slide {s_idx + 1} (layout: {slide.slide_layout.name}) ==")
        for shape in iter_shapes(slide.shapes):
            if not shape.has_text_frame or not shape.text_frame.text.strip():
                continue
            tf = shape.text_frame
            lines.append(
                f"- [{shape.shape_id}] {shape.name!r} x={shape.left} y={shape.top} w={shape.width} h={shape.height} "
                f"wrap={tf.word_wrap} autosize={tf.auto_size}"
            )
            for p_idx, para in enumerate(tf.paragraphs):
                if not para.runs:
                    continue
                lines.append(f"    para {p_idx}: align={para.alignment} runs={len(para.runs)} text={para.text!r}")
                for run in para.runs:
                    size = run.font.size.pt if run.font.size else None
                    lines.append(f"      run {run.text!r} font={run.font.name} size={size} bold={run.font.bold}")
    return "\n".join(lines)


# ----------------------------------------------------------------- primitives
def _open(path: Path | str):
    p = Path(path)
    if not p.is_file():
        raise TemplateError(f"Template file not found: {p.name}. Put it in the templates/ folder.")
    try:
        return Presentation(str(p))
    except Exception as exc:  # corrupt / not a pptx
        raise TemplateError(f"Template could not be opened: {exc}") from exc


def _single(prs, placeholder: str, label: str) -> Location:
    locs = find_placeholder(prs, placeholder)
    if not locs:
        raise PlaceholderError(f"{label} placeholder {placeholder!r} was not found in the template.")
    if len(locs) > 1:
        raise PlaceholderError(f"{label} placeholder {placeholder!r} appears {len(locs)} times; it must be unique.")
    return locs[0]


def _set_paragraph_text(paragraph, text: str) -> None:
    """Put *text* into the first run (keeping its formatting); drop the other runs."""
    runs = paragraph.runs
    if not runs:
        raise PlaceholderError("Placeholder paragraph has no text runs.")
    runs[0].text = text
    for extra in runs[1:]:
        extra._r.getparent().remove(extra._r)
    for br in paragraph._p.findall(f"{{{A_NS}}}br"):
        paragraph._p.remove(br)


def _set_paragraph_rich(paragraph, markup: str) -> None:
    """Like _set_paragraph_text, but **bold** segments become separate bold runs (same formatting otherwise)."""
    segs = segments(markup) or [("", False)]   # empty text = skipped field
    runs = paragraph.runs
    if not runs:
        raise PlaceholderError("Placeholder paragraph has no text runs.")
    template_r = copy.deepcopy(runs[0]._r)
    _set_paragraph_text(paragraph, segs[0][0])
    first = paragraph.runs[0]
    first.font.bold = True if segs[0][1] else None
    anchor = first._r
    for text, bold in segs[1:]:
        new = copy.deepcopy(template_r)
        anchor.addnext(new)
        anchor = new
        from pptx.text.text import _Run
        r = _Run(new, paragraph)
        r.text = text
        r.font.bold = True if bold else None


def _first_run(location: Location):
    return location.paragraph.runs[0]


def _font_family(run) -> str:
    return run.font.name or "Calibri (MS)"


def _run_size_pt(run, default: float) -> float:
    """Explicit size of the run; user templates may inherit it, then use *default*."""
    return run.font.size.pt if run.font.size is not None else default


def _line_spacing_pt(paragraph, default: float) -> float:
    ls = paragraph.line_spacing
    if ls is not None and hasattr(ls, "pt"):
        return ls.pt
    return default


def _set_wrap(shape, wrap: str) -> None:
    shape.text_frame._txBody.find(f"{{{A_NS}}}bodyPr").set("wrap", wrap)


def _find_shape_by_name(prs, name: str):
    if not name:
        return None
    for slide in prs.slides:
        for shape in iter_shapes(slide.shapes):
            if shape.name == name:
                return shape
    return None


def available_bottom(slide, box, left: int, right: int) -> int:
    """Top edge of the nearest top-level shape below *box* that overlaps horizontally.

    Used so a long description never runs into logos/signatures underneath.
    """
    limit = None
    for shape in slide.shapes:
        if shape.shape_id == box.shape_id or shape.top is None:
            continue
        if shape.top <= box.top:
            continue
        if shape.left + shape.width <= left or shape.left >= right:
            continue
        limit = shape.top if limit is None else min(limit, shape.top)
    if limit is None:
        limit = slide.part.package.presentation_part.presentation.slide_height
    return limit


# --------------------------------------------------------------------- fitting
def _fit_name(location: Location, name: str, max_width_emu: int, cfg: Config, conf: str | None) -> float:
    run = _first_run(location)
    base = _run_size_pt(run, 40.0)
    font_file = resolve_font_file(_font_family(run), bool(run.font.bold), conf)
    safety = cfg.text_width_safety * (0.85 if has_complex_script(name) else 1.0)
    max_pt = max_width_emu / 12700 * safety
    size = base
    while text_width_pt(name, font_file, size) > max_pt:
        size -= 0.5
        if size < cfg.name_min_font_pt:
            raise FitError(
                f"Name is too long to fit on the certificate ({len(name)} characters)."
            )
    return size


def _fit_description(location: Location, text: str, width_emu: int, height_emu: int, cfg: Config, conf: str | None):
    run = _first_run(location)
    base = _run_size_pt(run, 22.0)
    base_spacing = _line_spacing_pt(location.paragraph, base * 1.4)
    ratio = base_spacing / base
    font_file = resolve_font_file(_font_family(run), bool(run.font.bold), conf)
    bold_file = resolve_font_file(_font_family(run), True, conf)
    plain, mask = parse_markup(text)
    safety = cfg.text_width_safety * (0.85 if has_complex_script(plain) else 1.0)
    max_w = width_emu / 12700 * safety
    max_h = height_emu / 12700
    size = base
    while True:
        lines = wrap_rich(plain, mask, font_file, bold_file, size, max_w)
        spacing = size * ratio
        if len(lines) * spacing <= max_h:
            return size, spacing, len(lines)
        size -= 0.25
        if size < cfg.description_min_font_pt:
            raise FitError("Description is too long to fit on the certificate.")


# ------------------------------------------------------------------ main entry
def check_template(template_path: Path | str, cfg: Config) -> None:
    """Raise TemplateError/PlaceholderError unless both placeholders exist exactly once."""
    prs = _open(template_path)
    _single(prs, cfg.name_placeholder, "Recipient-name")
    _single(prs, cfg.description_placeholder, "Description")


def fill_certificate(
    template_path: Path | str,
    out_path: Path | str,
    name: str,
    description: str,
    cfg: Config,
    fontconfig: Path | None = None,
) -> Path:
    """Create one certificate PPTX from a fresh copy of the template."""
    template_path, out_path = Path(template_path), Path(out_path)
    if template_path.resolve() == out_path.resolve():
        raise ValueError("Refusing to overwrite the master template.")
    conf = str(fontconfig) if fontconfig else None

    prs = _open(template_path)  # fresh in-memory copy for this certificate
    name_loc = _single(prs, cfg.name_placeholder, "Recipient-name")
    desc_loc = _single(prs, cfg.description_placeholder, "Description")
    slide_w = prs.slide_width
    # Overwrite mode: the box already holds text (maybe several paragraphs) - keep one, formatted as is.
    for loc, spec in ((name_loc, cfg.name_placeholder), (desc_loc, cfg.description_placeholder)):
        if is_locator(spec):
            _collapse_paragraphs(loc)

    # --- recipient name -----------------------------------------------------
    name_shape = name_loc.shape
    underline = _find_shape_by_name(prs, cfg.name_underline_shape)
    if underline is not None and underline.width:
        width, centre = underline.width, underline.left + underline.width // 2
        _prevent_wrap(underline)
    else:
        width, centre = name_shape.width, name_shape.left + name_shape.width // 2
    name = strip_markup(name)
    size = _fit_name(name_loc, name, width, cfg, conf)
    _set_paragraph_text(name_loc.paragraph, name)
    _first_run(name_loc).font.size = Pt(size)
    name_shape.left, name_shape.width = Emu(centre - width // 2), Emu(width)
    _set_wrap(name_shape, "square")

    # --- description ----------------------------------------------------------
    box = desc_loc.shape
    margin = int(slide_w * cfg.description_side_margin_ratio)
    left, width = margin, slide_w - 2 * margin
    slide = prs.slides[desc_loc.slide_index]
    bottom = available_bottom(slide, box, left, left + width) - int(prs.slide_height * cfg.description_bottom_gap_ratio)
    avail_h = bottom - box.top
    size, spacing, n_lines = _fit_description(desc_loc, description, width, avail_h, cfg, conf)
    _set_paragraph_rich(desc_loc.paragraph, description)
    for r in desc_loc.paragraph.runs:     # every run (bold pieces included) gets the fitted size
        r.font.size = Pt(size)
    desc_loc.paragraph.line_spacing = Pt(round(spacing, 2))
    box.left, box.width = Emu(left), Emu(width)
    box.height = Emu(int(n_lines * spacing * 12700))
    _set_wrap(box, "square")

    out_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out_path))
    return out_path


def _prevent_wrap(shape) -> None:
    """Decorative underline: stop a font-metric difference from wrapping its last '_'."""
    _set_wrap(shape, "none")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Inspect a certificate PPTX template")
    parser.add_argument("template", nargs="?", default=None)
    args = parser.parse_args(argv)
    cfg = Config.from_env(require_token=False)
    path = args.template or cfg.template_path
    try:
        print(inspect_template(path))
        check_template(path, cfg)
        print("\nOK: name and description placeholders found exactly once.")
        return 0
    except TemplateError as exc:
        print(f"ERROR: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
