import shutil
import zipfile
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
from pptx import Presentation
from pptx.util import Inches

import bot
from certificate_generator import CertificateGenerator
from conftest import DESC, FakeBot, make_update, run
from database import Database
from pptx_processor import TemplateError
from template_builder import UploadError, analyse_pptx, image_to_pptx


def make_png(path, size=(2000, 1400)):
    Image.new("RGB", size, "#f6efe0").save(path)
    return path


def png_bytes(size=(800, 600)):
    b = BytesIO(); Image.new("RGB", size, "#abcdef").save(b, "PNG"); return b.getvalue()


def pptx_with(path, texts):
    from pptx import Presentation
    prs = Presentation(); slide = prs.slides.add_slide(prs.slide_layouts[6])
    for i, t in enumerate(texts):
        slide.shapes.add_textbox(Inches(1), Inches(1 + i), Inches(5), Inches(1)).text_frame.text = t
    prs.save(str(path)); return path


# ---------------------------------------------------------------- analysis
def test_builtin_template_is_valid(need_template):
    from conftest import TEMPLATE
    assert analyse_pptx(TEMPLATE) == ("Name of Recipient Here", "Description")


def test_pptx_with_name_and_description_accepted(tmp_path):
    assert analyse_pptx(pptx_with(tmp_path / "a.pptx", ["Name", "Description", "Other text"])) == ("Name", "Description")
    assert analyse_pptx(pptx_with(tmp_path / "b.pptx", ["{{name}}", "[Description]"]))[0] == "{{name}}"


@pytest.mark.parametrize("texts", [["Name"], ["Description"], [], ["Name", "Name", "Description"], ["Name", "Description", "Description"]])
def test_pptx_missing_or_duplicate_fields_rejected(tmp_path, texts):
    with pytest.raises(UploadError) as e:
        analyse_pptx(pptx_with(tmp_path / "x.pptx", texts))
    assert '"Name"' in str(e.value) and '"Description"' in str(e.value)


def test_non_pptx_rejected(tmp_path):
    f = tmp_path / "x.pptx"; f.write_text("not a zip")
    with pytest.raises(UploadError):
        analyse_pptx(f)
    z = tmp_path / "y.pptx"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("hello.txt", "x")
    with pytest.raises(UploadError):
        analyse_pptx(z)


def test_external_content_rejected(tmp_path):
    src = pptx_with(tmp_path / "a.pptx", ["Name", "Description"])
    evil = tmp_path / "evil.pptx"
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(evil, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "ppt/slides/_rels/slide1.xml.rels":
                data = data.replace(b"</Relationships>",
                                    b'<Relationship Id="rId99" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" '
                                    b'Target="http://example.com/x.png" TargetMode="External"/></Relationships>')
            zout.writestr(item, data)
    with pytest.raises(UploadError):
        analyse_pptx(evil)


# ------------------------------------------------------------------- image
def test_image_becomes_editable_pptx(tmp_path):
    png = make_png(tmp_path / "bg.png")
    out = image_to_pptx(png, tmp_path / "t.pptx", tmp_path)
    assert analyse_pptx(out) == ("Name", "Description")
    prs = Presentation(str(out))
    assert abs(prs.slide_width / prs.slide_height - 2000 / 1400) < 0.001      # aspect ratio kept
    assert sum(1 for s in prs.slides[0].shapes if s.shape_type == 13) == 1     # background picture


def test_portrait_and_transparent_images(tmp_path):
    p = tmp_path / "p.png"; Image.new("RGBA", (900, 1400), (255, 0, 0, 0)).save(p)
    prs = Presentation(str(image_to_pptx(p, tmp_path / "t.pptx", tmp_path)))
    assert prs.slide_height > prs.slide_width


def test_bad_images_rejected(tmp_path):
    bad = tmp_path / "bad.png"; bad.write_bytes(b"garbage")
    with pytest.raises(UploadError):
        image_to_pptx(bad, tmp_path / "t.pptx", tmp_path)
    tiny = tmp_path / "tiny.png"; Image.new("RGB", (50, 50)).save(tiny)
    with pytest.raises(UploadError):
        image_to_pptx(tiny, tmp_path / "t.pptx", tmp_path)


@pytest.mark.usefixtures("need_office")
def test_custom_template_renders_with_correct_aspect(cfg, tmp_path):
    from database import TemplateRecord
    cfg.uploads_dir = tmp_path / "up"; cfg.uploads_dir.mkdir()
    image_to_pptx(make_png(tmp_path / "bg.png"), cfg.uploads_dir / "t.pptx", tmp_path)
    rec = TemplateRecord(1, 111, "x", "image", "t.pptx", "Name", "Description")
    res = CertificateGenerator(cfg).generate(["Aisha Khan"], DESC, tmp_path / "w", template=rec)
    assert res[0].ok, res[0].error
    with Image.open(res[0].path) as im:
        assert abs(im.width / im.height - 2000 / 1400) < 0.01


# ---------------------------------------------------------------------- DB
def test_template_ownership_and_active(db):
    a = db.add_template(111, "A", "pptx", "a.pptx", "Name", "Description")
    b = db.add_template(222, "B", "image", "b.pptx", "Name", "Description")
    assert db.get_template(a.id, 111) and db.get_template(a.id, 222) is None
    assert [t.name for t in db.list_templates(111)] == ["A"]
    assert db.get_active_template(111) is None
    db.set_active_template(111, a.id)
    assert db.get_active_template(111).id == a.id and db.get_active_template(222) is None
    db.delete_template(a.id, 222)                       # not the owner: no effect
    assert db.get_template(a.id, 111)
    db.delete_template(a.id, 111)
    assert db.get_active_template(111) is None          # falls back to default


def test_templates_persist(tmp_path):
    p = tmp_path / "x.db"
    rec = Database(p).add_template(1, "T", "pptx", "t.pptx", "Name", "Description")
    assert Database(p).get_template(rec.id, 1).filename == "t.pptx"


# ---------------------------------------------------------------- handlers
def doc(name, mime="application/octet-stream", size=1000, fid="f1"):
    return type("D", (), dict(file_id=fid, file_name=name, mime_type=mime, file_size=size))()


def test_upload_requires_command_first(harness):
    u = make_update(document=doc("a.pptx"))
    run(bot.on_upload(u, harness.ctx))
    assert "/upload_template" in u.message.replies[0]


def test_unauthorised_upload_blocked(harness):
    u = make_update(user_id=999, document=doc("a.pptx"))
    run(bot.on_upload(u, harness.ctx))
    assert u.message.replies == [bot.DENIED]


def test_image_upload_flow_saves_activates_and_returns_pptx(harness):
    run(bot.cmd_upload_template(make_update(text="/upload_template Gold Design"), harness.ctx))
    harness.bot.files["f1"] = png_bytes()
    u = make_update(document=doc("design.png", "image/png"))
    run(bot.on_upload(u, harness.ctx))
    rec = harness.app.db.get_active_template(111)
    assert rec and rec.name == "Gold Design" and rec.kind == "image"
    assert (harness.app.cfg.uploads_dir / rec.filename).exists()
    names = [n for n, _ in harness.bot.documents]
    assert names == ["preview.png", "Gold Design.pptx"]                 # preview + editable PPTX
    assert "ACTIVE" in harness.bot.messages[-1]
    # later generations use it (and per-user: admin 222 still on default)
    def individual(uid, name):
        run(bot.cmd_create_individual(make_update(user_id=uid, text="/create_individual"), harness.ctx))
        run(bot.cmd_skip(make_update(user_id=uid, text="/skip"), harness.ctx))          # skip description
        run(bot.on_text(make_update(user_id=uid, text=name), harness.ctx))
    individual(111, "A")
    assert harness.gen.templates[-1].id == rec.id
    individual(222, "B")
    assert harness.gen.templates[-1] is None


def test_pptx_upload_validated(harness, tmp_path):
    run(bot.cmd_upload_template(make_update(text="/upload_template"), harness.ctx))
    bad = pptx_with(tmp_path / "bad.pptx", [])
    harness.bot.files["f1"] = bad.read_bytes()
    u = make_update(document=doc("bad.pptx"))
    run(bot.on_upload(u, harness.ctx))
    assert u.message.replies[-1].startswith("ERROR") and harness.app.db.list_templates(111) == []
    assert list(harness.app.cfg.uploads_dir.glob("*")) == []            # nothing left behind
    good = pptx_with(tmp_path / "good.pptx", ["Name", "Description"])
    harness.bot.files["f2"] = good.read_bytes()
    run(bot.on_upload(make_update(document=doc("good.pptx", fid="f2")), harness.ctx))   # still waiting -> accepted
    assert [t.kind for t in harness.app.db.list_templates(111)] == ["pptx"]


def test_unsupported_and_oversized_files(harness):
    run(bot.cmd_upload_template(make_update(text="/upload_template"), harness.ctx))
    u = make_update(document=doc("virus.exe")); run(bot.on_upload(u, harness.ctx))
    assert "Unsupported" in u.message.replies[0]
    u = make_update(document=doc("big.pptx", size=999_999_999)); run(bot.on_upload(u, harness.ctx))
    assert "too large" in u.message.replies[0]


def test_template_commands_and_isolation(harness):
    db = harness.app.db
    mine = db.add_template(111, "Mine", "pptx", "m.pptx", "Name", "Description")
    theirs = db.add_template(222, "Theirs", "pptx", "t.pptx", "Name", "Description")
    u = make_update(text="/templates"); run(bot.cmd_templates(u, harness.ctx))
    assert "Mine" in u.message.replies[0] and "Theirs" not in u.message.replies[0]
    u = make_update(text=f"/use_template {theirs.id}"); run(bot.cmd_use_template(u, harness.ctx))
    assert u.message.replies[0] == "Template not found." and db.get_active_template(111) is None
    run(bot.cmd_use_template(make_update(text=f"/use_template {mine.id}"), harness.ctx))
    assert db.get_active_template(111).id == mine.id
    run(bot.cmd_use_template(make_update(text="/use_template 0"), harness.ctx))
    assert db.get_active_template(111) is None
    u = make_update(text=f"/delete_template {theirs.id}"); run(bot.cmd_delete_template(u, harness.ctx))
    assert u.message.replies[0] == "Template not found." and db.get_template(theirs.id, 222)
    (harness.app.cfg.uploads_dir / "m.pptx").write_bytes(b"x")
    run(bot.cmd_delete_template(make_update(text=f"/delete_template {mine.id}"), harness.ctx))
    assert db.get_template(mine.id, 111) is None and not (harness.app.cfg.uploads_dir / "m.pptx").exists()


def test_batch_review_and_generation_use_chosen_template(harness):
    from test_sessions import walk_to_confirmation
    rec = harness.app.db.add_template(111, "Gold", "image", "g.pptx", "Name", "Description")
    harness.app.db.set_active_template(111, rec.id)
    s, u = walk_to_confirmation(harness)
    assert "Template: Gold" in u.message.replies[-1]
    from conftest import FakeQuery
    run(bot.on_callback(make_update(query=FakeQuery(f"cz:confirm:{s.sid}")), harness.ctx))
    assert harness.gen.templates[-1].id == rec.id


# ------------------------------------------- overwrite text that already exists
def filled_pptx(path, name_shape_name=None):
    """A template that already contains a real name and a two-paragraph description."""
    prs = Presentation(); slide = prs.slides.add_slide(prs.slide_layouts[6])
    t = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1)); t.text_frame.text = "Rahul Sharma"
    d = slide.shapes.add_textbox(Inches(1), Inches(3), Inches(6), Inches(1))
    d.text_frame.text = "Old description line one"; d.text_frame.add_paragraph().text = "Old line two"
    slide.shapes.add_textbox(Inches(1), Inches(5), Inches(6), Inches(1)).text_frame.text = "CERTIFICATE OF PARTICIPATION"
    if name_shape_name:
        t.name = name_shape_name
    prs.save(str(path)); return path


def test_filled_template_needs_mapping_with_candidates(tmp_path):
    from template_builder import NeedsMapping
    with pytest.raises(NeedsMapping) as e:
        analyse_pptx(filled_pptx(tmp_path / "f.pptx"))
    assert [c.text for c in e.value.candidates] == [
        "Rahul Sharma", "Old description line one Old line two", "CERTIFICATE OF PARTICIPATION"]


def test_shape_named_name_is_detected_automatically(tmp_path):
    from pptx_processor import is_locator
    p = filled_pptx(tmp_path / "f.pptx", name_shape_name="Name")
    from template_builder import NeedsMapping
    with pytest.raises(NeedsMapping):             # description still unknown -> must be chosen
        analyse_pptx(p)
    prs = Presentation(str(p))
    prs.slides[0].shapes[1].name = "Description"; prs.save(str(p))
    n, d = analyse_pptx(p)
    assert is_locator(n) and is_locator(d)


def test_existing_text_is_overwritten_and_extra_paragraphs_removed(cfg, tmp_path, need_template):
    from pptx_processor import fill_certificate, make_locator
    p = filled_pptx(tmp_path / "f.pptx")
    ids = [sh.shape_id for sh in Presentation(str(p)).slides[0].shapes]
    cfg.name_placeholder, cfg.description_placeholder = make_locator(0, ids[0]), make_locator(0, ids[1])
    cfg.name_underline_shape = ""
    from fonts import ensure_fontconfig
    out = fill_certificate(p, tmp_path / "o.pptx", "Aisha Khan", "New description here.", cfg,
                           ensure_fontconfig(cfg.fonts_dir, cfg.temp_dir))
    shapes = list(Presentation(str(out)).slides[0].shapes)
    assert shapes[0].text_frame.text == "Aisha Khan"
    assert shapes[1].text_frame.text == "New description here." and len(shapes[1].text_frame.paragraphs) == 1
    assert shapes[2].text_frame.text == "CERTIFICATE OF PARTICIPATION"       # everything else untouched
    assert Presentation(str(p)).slides[0].shapes[0].text_frame.text == "Rahul Sharma"   # source file unchanged


def test_mapping_flow_end_to_end(harness, tmp_path):
    from conftest import FakeQuery
    run(bot.cmd_upload_template(make_update(text="/upload_template Filled"), harness.ctx))
    harness.bot.files["f1"] = filled_pptx(tmp_path / "f.pptx").read_bytes()
    u = make_update(document=doc("f.pptx")); run(bot.on_upload(u, harness.ctx))
    assert "which text is the participant name" in u.message.replies[-1].lower().replace("\n", " ")
    assert harness.app.db.list_templates(111) == [] and len(list(harness.app.cfg.uploads_dir.glob("*.pptx"))) == 1
    # picking the description first is refused / out of order
    q = FakeQuery("tm:desc:1"); run(bot.on_map_callback(make_update(query=q), harness.ctx))
    assert q.answers == ["Already processed."]
    run(bot.on_map_callback(make_update(query=FakeQuery("tm:name:0")), harness.ctx))
    q = FakeQuery("tm:desc:0"); run(bot.on_map_callback(make_update(query=q), harness.ctx))     # same box as name
    assert "different box" in q.answers[0]
    q = FakeQuery("tm:desc:1"); run(bot.on_map_callback(make_update(query=q), harness.ctx))
    rec = harness.app.db.get_active_template(111)
    assert rec and rec.name == "Filled" and rec.name_ph.startswith("@shape:0:") and rec.desc_ph.startswith("@shape:0:")
    assert "overwritten" in harness.bot.messages[-1]
    q = FakeQuery("tm:desc:1"); run(bot.on_map_callback(make_update(query=q), harness.ctx))    # replay
    assert len(harness.app.db.list_templates(111)) == 1


def test_mapping_cancel_removes_file(harness, tmp_path):
    from conftest import FakeQuery
    run(bot.cmd_upload_template(make_update(text="/upload_template"), harness.ctx))
    harness.bot.files["f1"] = filled_pptx(tmp_path / "f.pptx").read_bytes()
    run(bot.on_upload(make_update(document=doc("f.pptx")), harness.ctx))
    run(bot.on_map_callback(make_update(query=FakeQuery("tm:cancel:0")), harness.ctx))
    assert list(harness.app.cfg.uploads_dir.glob("*.pptx")) == [] and harness.app.db.list_templates(111) == []
    q = FakeQuery("tm:name:0"); run(bot.on_map_callback(make_update(query=q), harness.ctx))
    assert "expired" in q.answers[0]


@pytest.mark.usefixtures("need_office")
def test_overwrite_template_renders(cfg, tmp_path):
    from database import TemplateRecord
    from pptx_processor import make_locator
    cfg.uploads_dir = tmp_path / "up"; cfg.uploads_dir.mkdir()
    filled_pptx(cfg.uploads_dir / "f.pptx")
    ids = [sh.shape_id for sh in Presentation(str(cfg.uploads_dir / "f.pptx")).slides[0].shapes]
    rec = TemplateRecord(1, 111, "f", "pptx", "f.pptx", make_locator(0, ids[0]), make_locator(0, ids[1]))
    res = CertificateGenerator(cfg).generate(["Aisha Khan"], "Brand new text", tmp_path / "w", template=rec)
    assert res[0].ok, res[0].error
