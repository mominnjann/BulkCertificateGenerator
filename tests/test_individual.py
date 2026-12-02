"""/create_individual wizard (description + names, each skippable with /skip)."""
import pytest
from pptx import Presentation
from pptx.util import Inches

import bot
from conftest import FakeQuery, make_update, run
from session_manager import State


def say(h, handler, text, user_id=111):
    u = make_update(user_id=user_id, text=text)
    run(handler(u, h.ctx))
    return u


def start(h):
    return say(h, bot.cmd_create_individual, "/create_individual")


def files(h):
    return [n for n, _ in h.bot.documents]


def test_full_flow_without_saved_description(harness):
    u = start(harness)
    assert "/skip" in u.message.replies[-1] and "description" in u.message.replies[-1].lower()
    u = say(harness, bot.on_text, "For attending the **IEEE Talk**.")
    assert "participant name" in u.message.replies[-1] and "/skip" in u.message.replies[-1]
    say(harness, bot.on_text, "Rahul Sharma, Aisha Khan,Rahul Sharma")
    assert files(harness) == ["Rahul Sharma.png", "Aisha Khan.png", "Rahul Sharma_2.png"]
    assert not any(n.endswith(".zip") for n in files(harness))
    assert harness.gen.calls[-1] == (["Rahul Sharma", "Aisha Khan", "Rahul Sharma"], "For attending the **IEEE Talk**.")
    assert "Total certificates: 3\nSuccessfully generated: 3" in harness.bot.messages[-1]
    assert harness.app.db.get_description() == "For attending the **IEEE Talk**."     # new description saved
    assert harness.app.sessions.get(111) is None                                       # session finished


def test_saved_description_can_be_reused(harness):
    harness.app.db.set_description("Saved text.")
    u = start(harness)
    labels = [b.text for row in u.message.markups[-1].inline_keyboard for b in row]
    assert labels == ["Use saved description", "Enter a new description"] and "/skip" in u.message.replies[-1]
    s = harness.app.sessions.get(111)
    run(bot.on_callback(make_update(query=FakeQuery(f"cz:reuse:{s.sid}")), harness.ctx))
    assert s.state == State.WAITING_FOR_PARTICIPANT_NAMES
    say(harness, bot.on_text, "A")
    assert harness.gen.calls[-1] == (["A"], "Saved text.") and harness.app.db.get_description() == "Saved text."


def test_choose_new_description_button(harness):
    harness.app.db.set_description("Saved text.")
    start(harness)
    s = harness.app.sessions.get(111)
    run(bot.on_callback(make_update(query=FakeQuery(f"cz:new:{s.sid}")), harness.ctx))
    assert s.state == State.WAITING_FOR_DESCRIPTION
    say(harness, bot.on_text, "Brand new.")
    say(harness, bot.on_text, "A")
    assert harness.gen.calls[-1][1] == "Brand new." and harness.app.db.get_description() == "Brand new."


def test_skip_description(harness):
    harness.app.db.set_description("Saved text.")
    start(harness)
    u = say(harness, bot.cmd_skip, "/skip")
    assert "Description skipped" in u.message.replies[0] and "participant name" in u.message.replies[1]
    say(harness, bot.on_text, "Aisha Khan")
    assert harness.gen.calls[-1] == (["Aisha Khan"], "")                 # empty description
    assert harness.app.db.get_description() == "Saved text."             # saved one untouched


def test_skip_name(harness):
    start(harness)
    say(harness, bot.on_text, "Some description")
    u = say(harness, bot.cmd_skip, "/skip")
    assert "Name skipped" in u.message.replies[0]
    assert harness.gen.calls[-1] == ([""], "Some description")
    assert files(harness) == ["certificate.png"]                          # safe fallback filename
    assert "Successfully generated: 1" in harness.bot.messages[-1]
    assert harness.app.db.get_description() == "Some description"        # typed description still saved


def test_skip_both(harness):
    start(harness)
    say(harness, bot.cmd_skip, "/skip")
    say(harness, bot.cmd_skip, "/skip")
    assert harness.gen.calls[-1] == ([""], "") and files(harness) == ["certificate.png"]
    assert harness.app.db.get_description() is None


def test_skip_outside_individual_session(harness):
    u = say(harness, bot.cmd_skip, "/skip")
    assert u.message.replies[0].startswith("Nothing to skip")
    say(harness, bot.cmd_create_zip, "/create_zip")
    u = say(harness, bot.cmd_skip, "/skip")
    assert "only available in /create_individual" in u.message.replies[0]
    assert harness.app.sessions.get(111).state == State.WAITING_FOR_EVENT_NAME


def test_double_skip_generates_once(harness):
    start(harness); say(harness, bot.on_text, "D")
    import asyncio

    async def both():
        a, b = make_update(text="/skip"), make_update(text="/skip")
        await asyncio.gather(bot.cmd_skip(a, harness.ctx), bot.cmd_skip(b, harness.ctx))
    run(both())
    assert len(harness.gen.calls) == 1 and files(harness) == ["certificate.png"]


def test_validation_errors_keep_the_step(harness):
    start(harness)
    u = say(harness, bot.on_text, "   ")
    assert u.message.replies[0].startswith("ERROR")
    say(harness, bot.on_text, "Desc")
    u = say(harness, bot.on_text, "A,,B")
    assert u.message.replies[0].startswith("ERROR") and "/skip" in u.message.replies[0]
    assert harness.app.sessions.get(111).state == State.WAITING_FOR_PARTICIPANT_NAMES and harness.gen.calls == []


def test_cancel_discards_new_description(harness):
    harness.app.db.set_description("Old.")
    start(harness)
    s = harness.app.sessions.get(111)
    run(bot.on_callback(make_update(query=FakeQuery(f"cz:new:{s.sid}")), harness.ctx))
    say(harness, bot.on_text, "Never confirmed")
    say(harness, bot.cmd_cancel, "/cancel")
    assert harness.app.sessions.get(111) is None and harness.gen.calls == []
    assert harness.app.db.get_description() == "Old."


def test_conflict_with_zip_session_restarts_in_requested_mode(harness):
    say(harness, bot.cmd_create_zip, "/create_zip")
    old = harness.app.sessions.get(111)
    u = start(harness)
    assert "Cancel it and start over?" in u.message.replies[0] and harness.app.sessions.get(111) is old
    run(bot.on_callback(make_update(query=FakeQuery(f"cz:restart:{old.sid}")), harness.ctx))
    new = harness.app.sessions.get(111)
    assert new is not old and new.mode == "individual" and new.state == State.WAITING_FOR_DESCRIPTION


def test_zip_wizard_still_works_after_conflict_cancel(harness):
    start(harness)
    old = harness.app.sessions.get(111)
    say(harness, bot.cmd_create_zip, "/create_zip")
    run(bot.on_callback(make_update(query=FakeQuery(f"cz:restart:{old.sid}")), harness.ctx))
    assert harness.app.sessions.get(111).mode == "zip"


def test_unauthorised_cannot_use_new_commands(harness):
    for h, t in [(bot.cmd_create_individual, "/create_individual"), (bot.cmd_skip, "/skip")]:
        u = say(harness, h, t, user_id=999)
        assert u.message.replies == [bot.DENIED]
    assert harness.app.sessions.get(999) is None


def test_status_shows_individual_session(harness):
    start(harness)
    u = say(harness, bot.cmd_status, "/status")
    assert "Individual session" in u.message.replies[0]


# ---------------------------------------------- real rendering with skipped parts
def blank_template(path):
    prs = Presentation(); slide = prs.slides.add_slide(prs.slide_layouts[6])
    for i, t in enumerate(("Name", "Description")):
        slide.shapes.add_textbox(Inches(1), Inches(1 + 2 * i), Inches(6), Inches(1)).text_frame.text = t
    prs.save(str(path))


def test_empty_name_and_description_leave_blank_text(cfg, tmp_path):
    from fonts import ensure_fontconfig
    from pptx_processor import fill_certificate
    cfg.name_placeholder, cfg.description_placeholder, cfg.name_underline_shape = "Name", "Description", ""
    blank_template(tmp_path / "t.pptx")
    conf = ensure_fontconfig(cfg.fonts_dir, cfg.temp_dir)
    out = fill_certificate(tmp_path / "t.pptx", tmp_path / "o.pptx", "", "", cfg, conf)
    assert [s.text_frame.text for s in Presentation(str(out)).slides[0].shapes] == ["", ""]
    out = fill_certificate(tmp_path / "t.pptx", tmp_path / "o2.pptx", "Aisha Khan", "", cfg, conf)
    assert [s.text_frame.text for s in Presentation(str(out)).slides[0].shapes] == ["Aisha Khan", ""]


@pytest.mark.usefixtures("need_office")
def test_blank_fields_render_end_to_end(cfg, tmp_path):
    from certificate_generator import CertificateGenerator
    from database import TemplateRecord
    cfg.uploads_dir = tmp_path / "up"; cfg.uploads_dir.mkdir()
    blank_template(cfg.uploads_dir / "t.pptx")
    rec = TemplateRecord(1, 111, "t", "pptx", "t.pptx", "Name", "Description")
    res = CertificateGenerator(cfg).generate(["", "Aisha Khan"], "", tmp_path / "w", template=rec)
    assert all(r.ok for r in res), [r.error for r in res]
    assert [r.filename for r in res] == ["certificate.png", "Aisha Khan.png"]


def test_upload_failure_is_reported_honestly(harness):
    harness.bot.fail_documents = True
    start(harness); say(harness, bot.on_text, "Desc"); say(harness, bot.on_text, "A")
    final = harness.bot.messages[-1]
    assert "Successfully generated: 0" in final and "upload failed" in final


def test_old_commands_are_gone():
    assert not hasattr(bot, "cmd_set_name") and not hasattr(bot, "cmd_set_description")
    assert "/set_name" not in bot.HELP_TEXT and "/set_description" not in bot.HELP_TEXT


def test_saved_description_survives_a_restart(harness, tmp_path):
    from database import Database
    start(harness); say(harness, bot.on_text, "Persisted description."); say(harness, bot.on_text, "A")
    assert Database(harness.app.db.path).get_description() == "Persisted description."   # new process, same DB
    u = start(harness)                                                                        # offered for reuse next time
    assert "Persisted description." in u.message.replies[-1]
