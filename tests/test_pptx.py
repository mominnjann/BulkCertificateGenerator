import hashlib
import shutil
from pathlib import Path

import pytest
from pptx import Presentation

from certificate_generator import CertificateGenerator
from fonts import ensure_fontconfig, resolve_font_file, text_width_pt
from pptx_processor import (
    FitError, PlaceholderError, TemplateError, check_template, fill_certificate, find_placeholder, iter_shapes,
)
from conftest import DESC, TEMPLATE

pytestmark = pytest.mark.usefixtures("need_template")


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def shape_by_id(prs, sid):
    return next(s for s in iter_shapes(prs.slides[0].shapes) if s.shape_id == sid)


def fill(cfg, tmp_path, name="Rahul Sharma", desc=DESC, tpl=None, out="o.pptx"):
    conf = ensure_fontconfig(cfg.fonts_dir, cfg.temp_dir)
    cfg2 = cfg
    if tpl:
        cfg2.template_path = tpl
    return fill_certificate(cfg2.template_path, tmp_path / out, name, desc, cfg2, conf), conf


def test_description_replacement(cfg, tmp_path):
    out, _ = fill(cfg, tmp_path)
    prs = Presentation(str(out))
    assert shape_by_id(prs, 15).text_frame.text == DESC
    assert shape_by_id(prs, 13).text_frame.paragraphs[0].text == "Rahul Sharma"
    assert find_placeholder(prs, cfg.name_placeholder) == []


def test_formatting_preserved_on_replaced_runs(cfg, tmp_path):
    out, _ = fill(cfg, tmp_path)
    run = shape_by_id(Presentation(str(out)), 13).text_frame.paragraphs[0].runs[0]
    assert run.font.name == "Calibri (MS)" and run.font.size.pt == 42.0
    assert str(run.font.color.rgb) == "00619C"


def test_original_template_never_modified(cfg, tmp_path):
    before = sha(TEMPLATE)
    fill(cfg, tmp_path, "A"); fill(cfg, tmp_path, "B", out="o2.pptx")
    assert sha(TEMPLATE) == before
    with pytest.raises(ValueError):
        fill_certificate(TEMPLATE, TEMPLATE, "x", "y", cfg)
    assert sha(TEMPLATE) == before


def test_each_certificate_starts_from_fresh_template(cfg, tmp_path):
    a, _ = fill(cfg, tmp_path, "First Person", out="a.pptx")
    b, _ = fill(cfg, tmp_path, "Second Person", desc="Other description.", out="b.pptx")
    assert "First Person" not in shape_by_id(Presentation(str(b)), 13).text_frame.text
    assert shape_by_id(Presentation(str(a)), 15).text_frame.text == DESC


def test_everything_else_untouched(cfg, tmp_path):
    out, _ = fill(cfg, tmp_path)
    o, n = Presentation(str(TEMPLATE)), Presentation(str(out))
    assert (o.slide_width, o.slide_height) == (n.slide_width, n.slide_height)
    for so, sn in zip(iter_shapes(o.slides[0].shapes), iter_shapes(n.slides[0].shapes)):
        if so.shape_id in (13, 15, 17):   # name, description, underline (wrap tweak only)
            continue
        assert (so.shape_id, so.left, so.top, so.width, so.height) == (sn.shape_id, sn.left, sn.top, sn.width, sn.height)
        if so.has_text_frame:
            assert so.text_frame.text == sn.text_frame.text
    underline_o, underline_n = shape_by_id(o, 17), shape_by_id(n, 17)
    assert (underline_o.left, underline_o.width, underline_o.text_frame.text) == (
        underline_n.left, underline_n.width, underline_n.text_frame.text)
    # pictures (logos/background) are still all there
    pics = lambda p: sum(1 for s in iter_shapes(p.slides[0].shapes) if s.shape_type == 13)
    assert pics(o) == pics(n)


def test_missing_name_placeholder_stops_generation(cfg, tmp_path):
    cfg.name_placeholder = "Nonexistent Name Token"
    with pytest.raises(PlaceholderError):
        fill(cfg, tmp_path)
    with pytest.raises(PlaceholderError):
        check_template(TEMPLATE, cfg)


def test_missing_description_placeholder(cfg, tmp_path):
    cfg.description_placeholder = "Nonexistent Description Token"
    with pytest.raises(PlaceholderError):
        fill(cfg, tmp_path)


def test_missing_template_file(cfg, tmp_path):
    cfg.template_path = tmp_path / "nope.pptx"
    with pytest.raises(TemplateError):
        check_template(cfg.template_path, cfg)


def test_placeholder_split_over_runs(cfg, tmp_path):
    prs = Presentation(str(TEMPLATE))
    para = shape_by_id(prs, 13).text_frame.paragraphs[0]
    run = para.runs[0]
    run.text = "Name of "
    import copy
    for part in ("Recipient ", "Here"):
        new = copy.deepcopy(run._r)
        para._p.append(new)
        new.find("{http://schemas.openxmlformats.org/drawingml/2006/main}t").text = part
    split = tmp_path / "split.pptx"
    prs.save(str(split))
    assert len(find_placeholder(Presentation(str(split)), cfg.name_placeholder)) == 1
    cfg.template_path = split
    out, _ = fill(cfg, tmp_path, "Aisha Khan", tpl=split, out="s.pptx")
    para = shape_by_id(Presentation(str(out)), 13).text_frame.paragraphs[0]
    assert para.text == "Aisha Khan" and len(para.runs) == 1


def test_long_description_wraps_and_stays_clear_of_logos(cfg, tmp_path):
    long_desc = ("For successfully participating in the IEEE Expert Talk on Novel SiC Devices for Next Generation "
                 "Power Electronic Applications organised by the Electron Devices Society. ") * 2
    out, conf = fill(cfg, tmp_path, desc=long_desc.strip())
    prs = Presentation(str(out))
    box = shape_by_id(prs, 15)
    assert box.text_frame.text == long_desc.strip()
    logos_top = min(s.top for s in prs.slides[0].shapes if s.top and s.top > box.top and s.shape_type != 6)
    assert box.top + box.height <= logos_top
    assert box.width > 1_393_439          # box widened so text wraps over several lines


def test_very_long_description_shrinks_font(cfg, tmp_path):
    out, _ = fill(cfg, tmp_path, desc=("word " * 150).strip())
    size = shape_by_id(Presentation(str(out)), 15).text_frame.paragraphs[0].runs[0].font.size.pt
    assert 12 <= size < 23.63


def test_impossibly_long_description_reports_error(cfg, tmp_path):
    with pytest.raises(FitError):
        fill(cfg, tmp_path, desc=("word " * 900).strip())


def test_short_description_keeps_original_size(cfg, tmp_path):
    out, _ = fill(cfg, tmp_path)
    assert shape_by_id(Presentation(str(out)), 15).text_frame.paragraphs[0].runs[0].font.size.pt == 23.63


def test_long_name_fits_name_box(cfg, tmp_path):
    name = "Dr. Muhammad Abdullah Al-Rashid Bin Mohammad Khan Ahmed"
    out, conf = fill(cfg, tmp_path, name=name)
    prs = Presentation(str(out))
    box = shape_by_id(prs, 13)
    run = box.text_frame.paragraphs[0].runs[0]
    assert run.font.size.pt < 42
    font = resolve_font_file("Calibri (MS)", False, str(conf))
    assert text_width_pt(name, font, run.font.size.pt) <= box.width / 12700


def test_absurdly_long_name_reports_error(cfg, tmp_path):
    with pytest.raises(FitError):
        fill(cfg, tmp_path, name="W" * 80)


def test_unicode_names_in_pptx(cfg, tmp_path):
    for i, n in enumerate(["José Núñez", "Zoë Müller", "राहुल शर्मा", "محمد علي"]):
        out, _ = fill(cfg, tmp_path, name=n, out=f"u{i}.pptx")
        assert shape_by_id(Presentation(str(out)), 13).text_frame.paragraphs[0].text == n


# ------------------------------- real rendering (needs LibreOffice + poppler)
@pytest.mark.usefixtures("need_office")
def test_end_to_end_png_generation(cfg, tmp_path):
    from PIL import Image
    before = sha(TEMPLATE)
    gen = CertificateGenerator(cfg)
    names = ["Rahul Sharma", "Aisha Khan", "Adil Ahmad", "Rahul Sharma", "José Núñez"]
    res = gen.generate(names, DESC, tmp_path / "work")
    assert all(r.ok for r in res), [r.error for r in res]
    assert [r.filename for r in res] == [
        "Rahul Sharma.png", "Aisha Khan.png", "Adil Ahmad.png", "Rahul Sharma_2.png", "José Núñez.png"]
    with Image.open(res[0].path) as im:
        w, h = im.size
    assert abs(w / h - 10693400 / 7556500) < 0.01   # slide aspect ratio preserved
    assert sha(TEMPLATE) == before


@pytest.mark.usefixtures("need_office")
def test_generation_stops_when_placeholder_missing(cfg, tmp_path):
    cfg.name_placeholder = "Missing Token"
    with pytest.raises(PlaceholderError):
        CertificateGenerator(cfg).generate(["A"], DESC, tmp_path / "w")


@pytest.mark.usefixtures("need_office")
def test_per_name_failure_is_reported_separately(cfg, tmp_path):
    res = CertificateGenerator(cfg).generate(["Good Name", "W" * 80], DESC, tmp_path / "w")
    assert res[0].ok and not res[1].ok and "too long" in res[1].error


def test_bold_segments_become_bold_runs(cfg, tmp_path):
    out, _ = fill(cfg, tmp_path, desc="For attending the **IEEE Expert Talk** on SiC.")
    para = shape_by_id(Presentation(str(out)), 15).text_frame.paragraphs[0]
    assert [(r.text, r.font.bold) for r in para.runs] == [
        ("For attending the ", None), ("IEEE Expert Talk", True), (" on SiC.", None)]
    assert all(r.font.size.pt == 23.63 and r.font.name == "Calibri (MS)" for r in para.runs)


@pytest.mark.usefixtures("need_office")
def test_bold_renders(cfg, tmp_path):
    res = CertificateGenerator(cfg).generate(["A B"], "For the **IEEE Expert Talk** today.", tmp_path / "w")
    assert res[0].ok


def test_all_runs_get_fitted_size_when_bold_and_shrunk(cfg, tmp_path):
    text = "**" + "bold words " * 40 + "** then plain words " * 1 + "more " * 40
    out, _ = fill(cfg, tmp_path, desc=text.strip())
    runs = shape_by_id(Presentation(str(out)), 15).text_frame.paragraphs[0].runs
    sizes = {r.font.size.pt for r in runs}
    assert len(runs) >= 2 and len(sizes) == 1 and sizes.pop() < 23.63
