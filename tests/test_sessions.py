"""Session state machine + Telegram handler behaviour (Telegram is faked; no network, no real token)."""
import asyncio
import zipfile
from pathlib import Path

import pytest

import bot
from conftest import FakeQuery, make_update, run
from session_manager import SessionActiveError, SessionManager, State, format_review


# ------------------------------------------------------------ SessionManager
def mgr(tmp_path, timeout=900, now=lambda: 1000.0):
    return SessionManager(timeout, tmp_path, clock=now)


def test_start_and_no_overlap(tmp_path):
    m = mgr(tmp_path)
    s = m.start(1, 1)
    assert s.state == State.WAITING_FOR_EVENT_NAME
    with pytest.raises(SessionActiveError):
        m.start(1, 1)


def test_sessions_are_per_user(tmp_path):
    m = mgr(tmp_path)
    a = m.start(1, 1); b = m.start(2, 2)
    assert m.get(1) is a and m.get(2) is b and a.sid != b.sid
    assert m.valid_callback(2, a.sid) is None      # another user's callback is refused


def test_cancel_removes_session_and_temp_files(tmp_path):
    m = mgr(tmp_path)
    s = m.start(1, 1)
    m.set_event(s, "EDS SBC", "EDS_SBC", False); m.set_description(s, "d", True); m.set_names(s, ["A"])
    s = m.claim_confirmation(1, s.sid)
    assert s.temp_dir.exists() and m.cancel(1) == "stopping" and s.cancel_event.is_set()
    m.finish(1)
    assert not s.temp_dir.exists() and m.get(1) is None


def test_cancel_idle_session(tmp_path):
    m = mgr(tmp_path)
    m.start(1, 1)
    assert m.cancel(1) == "cancelled" and m.cancel(1) == "none"


def test_expiry(tmp_path):
    t = [1000.0]
    m = mgr(tmp_path, timeout=60, now=lambda: t[0])
    m.start(1, 1)
    t[0] += 61
    assert m.get(1) is None and m.pop_expired_notice(1) and not m.pop_expired_notice(1)
    m.start(1, 1)                                  # can start fresh afterwards


def test_generating_session_does_not_expire(tmp_path):
    t = [1000.0]
    m = mgr(tmp_path, timeout=60, now=lambda: t[0])
    s = m.start(1, 1)
    m.set_event(s, "E", "E", False); m.set_description(s, "d", False); m.set_names(s, ["A"])
    m.claim_confirmation(1, s.sid)
    t[0] += 10_000
    assert m.get(1) is s


def test_confirmation_claim_only_once_and_only_in_right_state(tmp_path):
    m = mgr(tmp_path)
    s = m.start(1, 1)
    assert m.claim_confirmation(1, s.sid) is None   # not yet at confirmation step
    m.set_event(s, "E", "E", False); m.set_description(s, "d", False); m.set_names(s, ["A"])
    assert m.claim_confirmation(1, "deadbeef") is None
    assert m.claim_confirmation(1, s.sid) is s
    assert m.claim_confirmation(1, s.sid) is None   # duplicate callback


def test_purge_stale_temp(tmp_path):
    m = mgr(tmp_path)
    (m.temp_root / "old").mkdir(parents=True)
    m.purge_stale_temp()
    assert not (m.temp_root / "old").exists()


def test_review_text_matches_spec_and_truncates(tmp_path):
    m = mgr(tmp_path)
    s = m.start(1, 1)
    m.set_event(s, "EDS SBC", "EDS_SBC", False); m.set_description(s, "Full description.", True)
    m.set_names(s, ["Rahul Sharma", "Aisha Khan", "Adil Ahmad"])
    t = format_review(s)
    assert t.startswith("PLEASE REVIEW YOUR CERTIFICATE DETAILS\n\nEvent: EDS SBC\n\nDescription:\nFull description.")
    assert "Total participants: 3" in t and "1. Rahul Sharma\n2. Aisha Khan\n3. Adil Ahmad" in t
    assert "Output file:\nEDS_SBC.zip" in t and t.endswith("Proceed with certificate generation?")
    m.set_names(s, [f"Participant Number {i}" for i in range(300)])
    assert len(format_review(s)) <= 4096 and "more" in format_review(s)


# ----------------------------------------------------------- bot handlers
def test_unauthorised_user_blocked_everywhere(harness):
    for handler, text in [(bot.cmd_start, "/start"), (bot.cmd_create_individual, "/create_individual"),
                          (bot.cmd_skip, "/skip"), (bot.cmd_create_zip, "/create_zip"),
                          (bot.cmd_status, "/status"), (bot.cmd_cancel, "/cancel"), (bot.on_text, "hello")]:
        u = make_update(user_id=999, text=text)
        run(handler(u, harness.ctx))
        assert u.message.replies == [bot.DENIED], text
    assert harness.app.db.get_description() is None and harness.app.sessions.get(999) is None


def test_unauthorised_callback_blocked(harness):
    s = harness.app.sessions.start(111, 111)
    q = FakeQuery(f"cz:cancel:{s.sid}")
    run(bot.on_callback(make_update(user_id=999, query=q), harness.ctx))
    assert q.answers == ["Not authorised."] and harness.app.sessions.get(111) is s


def test_groups_ignored(harness):
    u = make_update(text="/create_individual", chat_type="group")
    run(bot.cmd_create_individual(u, harness.ctx))
    assert u.message.replies == [] and harness.app.db.get_description() is None


def walk_to_confirmation(h, saved=None, use_reuse=False, desc="Batch description.", names="Rahul Sharma,Aisha Khan,Adil Ahmad"):
    if saved:
        h.app.db.set_description(saved)
    u = make_update(text="/create_zip"); run(bot.cmd_create_zip(u, h.ctx))
    assert u.message.replies[-1] == "Enter Folder/Event Name"
    u = make_update(text="EDS SBC"); run(bot.on_text(u, h.ctx))
    s = h.app.sessions.get(111)
    if saved:
        assert s.state == State.WAITING_FOR_DESCRIPTION_CHOICE
        labels = [b.text for row in u.message.markups[-1].inline_keyboard for b in row]
        assert labels == ["Reuse saved description", "Enter a new description"]
        q = FakeQuery(f"cz:{'reuse' if use_reuse else 'new'}:{s.sid}")
        run(bot.on_callback(make_update(query=q), h.ctx))
        if use_reuse:
            s = h.app.sessions.get(111)
            assert s.description == saved and s.state == State.WAITING_FOR_PARTICIPANT_NAMES
    else:
        assert u.message.replies[-1] == "Enter Description of Event"
    if not (saved and use_reuse):
        run(bot.on_text(make_update(text=desc), h.ctx))
    u = make_update(text=names); run(bot.on_text(u, h.ctx))
    return h.app.sessions.get(111), u


def test_batch_wizard_requires_confirmation(harness):
    s, u = walk_to_confirmation(harness)
    assert s.state == State.WAITING_FOR_CONFIRMATION and harness.gen.calls == []
    labels = [b.text for row in u.message.markups[-1].inline_keyboard for b in row]
    assert labels == ["CONFIRM GENERATION", "CANCEL"] and "Output file:\nEDS_SBC.zip" in u.message.replies[-1]
    u = make_update(text="go ahead"); run(bot.on_text(u, harness.ctx))      # typing does not confirm
    assert harness.gen.calls == [] and "CONFIRM" in u.message.replies[-1]


def test_batch_confirm_generates_zip_and_updates_description(harness):
    s, _ = walk_to_confirmation(harness, saved="Old desc.", use_reuse=False, desc="New batch desc.")
    run(bot.on_callback(make_update(query=FakeQuery(f"cz:confirm:{s.sid}")), harness.ctx))
    (fname, data), = harness.bot.documents
    assert fname == "EDS_SBC.zip"
    tmp = Path(harness.app.cfg.temp_dir) / "x.zip"; tmp.write_bytes(data)
    assert sorted(zipfile.ZipFile(tmp).namelist()) == [
        "EDS_SBC/Adil Ahmad.png", "EDS_SBC/Aisha Khan.png", "EDS_SBC/Rahul Sharma.png"]
    assert harness.app.db.get_description() == "New batch desc."
    assert harness.bot.messages[-1] == ("GENERATION COMPLETED\n\nEvent: EDS SBC\n\nTotal participants: 3\n\n"
                                        "Successful certificates: 3\n\nZIP file: EDS_SBC.zip")
    assert harness.app.sessions.get(111) is None                             # session cleaned up


def test_reusing_saved_description_keeps_it(harness):
    s, _ = walk_to_confirmation(harness, saved="Saved desc.", use_reuse=True)
    run(bot.on_callback(make_update(query=FakeQuery(f"cz:confirm:{s.sid}")), harness.ctx))
    assert harness.gen.calls[0][1] == "Saved desc." and harness.app.db.get_description() == "Saved desc."


def test_cancel_button_discards_everything_and_keeps_saved_description(harness):
    s, _ = walk_to_confirmation(harness, saved="Old desc.", use_reuse=False, desc="Unconfirmed new desc.")
    q = FakeQuery(f"cz:cancel:{s.sid}")
    run(bot.on_callback(make_update(query=q), harness.ctx))
    assert harness.app.sessions.get(111) is None and harness.gen.calls == []
    assert harness.app.db.get_description() == "Old desc."                  # NOT updated
    assert "cancelled" in harness.bot.messages[-1].lower()


def test_cancel_command(harness):
    walk_to_confirmation(harness)
    u = make_update(text="/cancel"); run(bot.cmd_cancel(u, harness.ctx))
    assert "cancelled" in u.message.replies[0] and harness.app.sessions.get(111) is None
    u = make_update(text="/cancel"); run(bot.cmd_cancel(u, harness.ctx))
    assert u.message.replies[0].startswith("No active")


def test_duplicate_confirm_callback_runs_generation_once(harness):
    s, _ = walk_to_confirmation(harness)

    async def both():
        q1, q2 = FakeQuery(f"cz:confirm:{s.sid}"), FakeQuery(f"cz:confirm:{s.sid}")
        await asyncio.gather(bot.on_callback(make_update(query=q1), harness.ctx),
                             bot.on_callback(make_update(query=q2), harness.ctx))
        return q1, q2
    q1, q2 = run(both())
    assert len(harness.gen.calls) == 1 and len(harness.bot.documents) == 1
    assert any(a and "Already processed" in a for a in q1.answers + q2.answers) or \
           any(a and "no longer active" in a for a in q1.answers + q2.answers)
    # replay after completion is harmless
    q3 = FakeQuery(f"cz:confirm:{s.sid}")
    run(bot.on_callback(make_update(query=q3), harness.ctx))
    assert len(harness.gen.calls) == 1


def test_new_create_zip_during_active_session_asks_before_overwrite(harness):
    walk_to_confirmation(harness)
    s = harness.app.sessions.get(111)
    u = make_update(text="/create_zip"); run(bot.cmd_create_zip(u, harness.ctx))
    assert "Cancel it and start over?" in u.message.replies[0]
    assert harness.app.sessions.get(111) is s and s.names                    # nothing overwritten
    run(bot.on_callback(make_update(query=FakeQuery(f"cz:keep:{s.sid}")), harness.ctx))
    assert harness.app.sessions.get(111) is s
    run(bot.on_callback(make_update(query=FakeQuery(f"cz:restart:{s.sid}")), harness.ctx))
    new = harness.app.sessions.get(111)
    assert new is not s and new.state == State.WAITING_FOR_EVENT_NAME and not new.names


def test_stale_callback_after_restart_is_rejected(harness):
    s, _ = walk_to_confirmation(harness)
    harness.app.sessions.cancel(111)
    harness.app.sessions.start(111, 111)
    q = FakeQuery(f"cz:confirm:{s.sid}")
    run(bot.on_callback(make_update(query=q), harness.ctx))
    assert harness.gen.calls == [] and "no longer active" in q.answers[0]


def test_batch_validation_errors_keep_state(harness):
    run(bot.cmd_create_zip(make_update(text="/create_zip"), harness.ctx))
    run(bot.on_text(make_update(text="EDS"), harness.ctx))
    u = make_update(text="   "); run(bot.on_text(u, harness.ctx))
    assert u.message.replies[0].startswith("ERROR")
    run(bot.on_text(make_update(text="Desc"), harness.ctx))
    u = make_update(text="A,,B"); run(bot.on_text(u, harness.ctx))
    assert u.message.replies[0].startswith("ERROR")
    assert harness.app.sessions.get(111).state == State.WAITING_FOR_PARTICIPANT_NAMES


def test_expired_session_message(harness):
    t = [1000.0]
    harness.app.sessions.clock = lambda: t[0]
    run(bot.cmd_create_zip(make_update(text="/create_zip"), harness.ctx))
    t[0] += 2000
    u = make_update(text="EDS"); run(bot.on_text(u, harness.ctx))
    assert "expired" in u.message.replies[0]


def test_failed_upload_never_reports_completion(harness):
    s, _ = walk_to_confirmation(harness)
    harness.bot.fail_documents = True
    run(bot.on_callback(make_update(query=FakeQuery(f"cz:confirm:{s.sid}")), harness.ctx))
    assert any("UPLOAD FAILED" in m for m in harness.bot.messages)
    assert not any("GENERATION COMPLETED" in m for m in harness.bot.messages)


def test_status_command(harness):
    u = make_update(text="/status"); run(bot.cmd_status(u, harness.ctx))
    assert "NOT SET" in u.message.replies[0] and "none active" in u.message.replies[0]
    walk_to_confirmation(harness)
    u = make_update(text="/status"); run(bot.cmd_status(u, harness.ctx))
    assert "WAITING_FOR_CONFIRMATION" in u.message.replies[0] and "Participants: 3" in u.message.replies[0]
    harness.app.db.set_description("Hello desc")
    u = make_update(text="/status"); run(bot.cmd_status(u, harness.ctx))
    assert "Saved description: SET" in u.message.replies[0] and "Hello desc" in u.message.replies[0]
