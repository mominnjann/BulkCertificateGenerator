"""User-supplied templates: validate PPTX uploads and turn images into editable PPTX templates."""
from __future__ import annotations

import zipfile
from pathlib import Path

from lxml import etree
from PIL import Image
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Emu, Pt

from dataclasses import dataclass

from pptx_processor import TemplateError, iter_shapes, make_locator

NAME_FIELD = "Name"
DESCRIPTION_FIELD = "Description"
NAME_ALIASES = {"name", "{{name}}", "[name]", "<name>", "{name}", "recipient name", "name of recipient here"}
DESC_ALIASES = {"description", "{{description}}", "[description]", "<description>", "{description}", "event description"}

MAX_UNCOMPRESSED = 150 * 1024 * 1024
MAX_PIXELS = 50_000_000
MAX_ZIP_ENTRIES = 3000
REQUIREMENTS = (
    'The PPTX must contain exactly one text box whose text is "Name" and exactly one whose text is '
    '"Description" (these are replaced for every certificate). Put each on its own, in the position and '
    "font you want, then upload the file again."
)


class UploadError(TemplateError):
    """User-facing problem with an uploaded template."""


@dataclass
class Candidate:
    slide_index: int
    shape_id: int
    text: str

    @property
    def locator(self) -> str:
        return make_locator(self.slide_index, self.shape_id)


class NeedsMapping(UploadError):
    """No usable Name/Description placeholders, but the file has text boxes the user can pick from."""

    def __init__(self, message: str, candidates: list[Candidate]):
        super().__init__(message)
        self.candidates = candidates


MAX_CANDIDATES = 20


def text_candidates(prs) -> list[Candidate]:
    """Text boxes holding text, in reading order (top-to-bottom, left-to-right)."""
    found = []
    for s_idx, slide in enumerate(prs.slides):
        for shape in iter_shapes(slide.shapes):
            if shape.has_text_frame and shape.text_frame.text.strip():
                text = " ".join(shape.text_frame.text.split())
                found.append(((s_idx, shape.top or 0, shape.left or 0), Candidate(s_idx, shape.shape_id, text)))
    found.sort(key=lambda t: t[0])
    return [c for _, c in found][:MAX_CANDIDATES]


# ------------------------------------------------------------------ PPTX
def _safe_zip_check(path: Path) -> None:
    """Reject non-zip files, zip bombs and PPTX files that link to external content."""
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if len(infos) > MAX_ZIP_ENTRIES or sum(i.file_size for i in infos) > MAX_UNCOMPRESSED:
                raise UploadError("The PPTX is too large or complex.")
            names = {i.filename for i in infos}
            if "ppt/presentation.xml" not in names:
                raise UploadError("This is not a valid .pptx file (macro-enabled or old .ppt files are not supported).")
            if any(n.lower().endswith(("vbaproject.bin",)) for n in names):
                raise UploadError("Macro-enabled presentations are not accepted.")
            parser = etree.XMLParser(resolve_entities=False, no_network=True)
            for info in infos:
                if info.filename.endswith(".rels"):
                    root = etree.fromstring(zf.read(info), parser)
                    for rel in root:
                        if rel.get("TargetMode") == "External" and not rel.get("Type", "").endswith("/hyperlink"):
                            raise UploadError("The PPTX links to external content (images/files from the internet). "
                                              "Embed them instead.")
    except zipfile.BadZipFile as exc:
        raise UploadError("This is not a valid .pptx file.") from exc


def analyse_pptx(path: Path | str) -> tuple[str, str]:
    """Validate a PPTX and return the exact (name_placeholder, description_placeholder) texts found."""
    path = Path(path)
    _safe_zip_check(path)
    try:
        prs = Presentation(str(path))
    except Exception as exc:
        raise UploadError("The PPTX could not be opened.") from exc
    names, descs, named_n, named_d = [], [], [], []
    for s_idx, slide in enumerate(prs.slides):
        for shape in iter_shapes(slide.shapes):
            if not shape.has_text_frame:
                continue
            for para in shape.text_frame.paragraphs:
                t = para.text.strip()
                if t.casefold() in NAME_ALIASES:
                    names.append(t)
                elif t.casefold() in DESC_ALIASES:
                    descs.append(t)
            # A box *named* "Name"/"Description" (PowerPoint Selection Pane) is overwritten whatever it says.
            if shape.text_frame.text.strip():
                if shape.name.strip().casefold() in NAME_ALIASES:
                    named_n.append(make_locator(s_idx, shape.shape_id))
                elif shape.name.strip().casefold() in DESC_ALIASES:
                    named_d.append(make_locator(s_idx, shape.shape_id))

    def pick(texts, named):
        if len(texts) == 1:
            return texts[0]
        if not texts and len(named) == 1:
            return named[0]
        return None

    name_spec, desc_spec = pick(names, named_n), pick(descs, named_d)
    if name_spec and desc_spec:
        return name_spec, desc_spec
    found = f'found {len(names)} "Name" field(s) and {len(descs)} "Description" field(s)'
    message = f"{REQUIREMENTS}\n\nYour file: {found}."
    candidates = text_candidates(prs)
    if candidates:
        raise NeedsMapping(message, candidates)
    raise UploadError(message)


# ----------------------------------------------------------------- image
def image_to_pptx(image_path: Path | str, out_path: Path | str, work_dir: Path | str) -> Path:
    """Build a one-slide PPTX: the image as full-slide background + editable Name / Description boxes."""
    image_path, out_path, work_dir = Path(image_path), Path(out_path), Path(work_dir)
    try:
        with Image.open(image_path) as im:
            im.load()
            w, h = im.size
            if w < 200 or h < 200:
                raise UploadError("The image is too small (minimum 200x200 pixels).")
            if w * h > MAX_PIXELS:
                raise UploadError("The image is too large (maximum about 50 megapixels).")
            if im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGBA")
                bg = Image.new("RGB", im.size, "white")
                bg.paste(im, mask=im.split()[-1])
                im = bg
            else:
                im = im.convert("RGB")
            clean = work_dir / "background.png"
            im.save(clean, "PNG")
    except UploadError:
        raise
    except Exception as exc:
        raise UploadError("The image could not be read. Send a PNG or JPG.") from exc

    prs = Presentation()
    prs.slide_width = Emu(12192000)                       # 13.333 in
    prs.slide_height = Emu(int(round(12192000 * h / w)))
    slide = prs.slides.add_slide(prs.slide_layouts[6])    # blank
    slide.shapes.add_picture(str(clean), 0, 0, prs.slide_width, prs.slide_height)
    H, W = prs.slide_height, prs.slide_width

    def field(text: str, top_ratio: float, width_ratio: float, height_ratio: float, size_ratio: float, shape_name: str):
        width = int(W * width_ratio)
        box = slide.shapes.add_textbox(Emu((W - width) // 2), Emu(int(H * top_ratio)), Emu(width), Emu(int(H * height_ratio)))
        box.name = shape_name
        tf = box.text_frame
        tf.word_wrap = True
        tf.vertical_anchor = MSO_ANCHOR.TOP
        para = tf.paragraphs[0]
        para.alignment = PP_ALIGN.CENTER
        run = para.add_run()
        run.text = text
        run.font.name = "Calibri"
        run.font.size = Pt(round(H / 12700 * size_ratio, 1))
        run.font.color.rgb = RGBColor(0x1F, 0x29, 0x37)
        return box

    field(NAME_FIELD, 0.42, 0.62, 0.12, 0.075, "Name")
    field(DESCRIPTION_FIELD, 0.58, 0.72, 0.20, 0.038, "Description")
    prs.save(str(out_path))
    return out_path
