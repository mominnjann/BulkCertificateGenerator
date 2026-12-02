from __future__ import annotations

import asyncio
import logging
import re
import secrets
import shutil
import sys
import time
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import (
    Application, ApplicationBuilder, CallbackQueryHandler, CommandHandler,
    ContextTypes, MessageHandler, filters,
)

from certificate_generator import CertificateGenerator, GenerationCancelled
from config import Config, ConfigError
from richtext import entities_to_markup, strip_markup
from database import Database, TemplateRecord
from image_renderer import RenderError
from pptx_processor import TemplateError
from pptx_processor import is_locator
from template_builder import DESCRIPTION_FIELD, NAME_FIELD, NeedsMapping, UploadError, analyse_pptx, image_to_pptx
from session_manager import SessionActiveError, SessionManager, State, format_review
from validators import (
    ValidationError, extract_command_argument, parse_names, sanitize_event_name, sanitize_filename, validate_description,
)
from zip_manager import ZipError, build_zips

log = logging.getLogger("certificate_bot")

DENIED = "Access denied. This is a private bot."
CALLBACK_RE = re.compile(r"^cz:(reuse|new|confirm|cancel|restart|keep):([0-9a-f]{8})$")

HELP_TEXT = (
    "COMMANDS\n\n"
    "/create_individual\n"
    "  Certificates for one or several people, sent as separate PNGs.\n"
    "  Asks for the description (or reuse the saved one), then the name(s), separated by commas.\n"
    "  Send /skip at a step to leave that part empty.\n\n"
    "/create_zip\n"
    "  Guided batch mode: event name, description, participants, review, then one ZIP of PNGs.\n\n"
    "TEMPLATES\n"
    "/upload_template [name]  Add your own template (send a PPTX with \"Name\" and \"Description\" fields, or an image).\n"
    "/templates  List your templates.\n"
    "/use_template <id>  Make a template active (0 = built-in default).\n"
    "/get_template <id>  Download a template PPTX to edit it.\n"
    "/delete_template <id>  Remove a template.\n\n"
    "/status  Show saved description, active template and any running batch.\n"
    "/cancel  Cancel the active /create_zip or /create_individual session.\n"
    "/help    Show this message."
)


# ------------------------------------------------------------------ app state
@dataclass
class App:
    cfg: Config
    db: Database
    sessions: SessionManager
    generator: CertificateGenerator
    gen_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    awaiting_upload: dict = field(default_factory=dict)   # user_id -> (template name, expires_at)
    pending_map: dict = field(default_factory=dict)       # user_id -> template waiting for Name/Description choice


def app_of(context: ContextTypes.DEFAULT_TYPE) -> App:
    return context.application.bot_data["app"]


# ---------------------------------------------------------------- authorisation
def admin_only(handler):
    """Every command and callback is checked against the admins table."""

    @wraps(handler)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        chat, user = update.effective_chat, update.effective_user
        if chat is None or user is None or chat.type != "private":
            return  # ignore groups/channels entirely
        if not app_of(context).db.is_admin(user.id):
            log.warning("Unauthorised access attempt by user id %s", user.id)
            if update.callback_query:
                await update.callback_query.answer("Not authorised.", show_alert=True)
            elif update.effective_message:
                await update.effective_message.reply_text(DENIED)
            return
        return await handler(update, context)

    return wrapper


# --------------------------------------------------------------------- helpers
def rich_text(message) -> str:
    """Message text with Telegram bold converted to **bold** markers."""
    return entities_to_markup(message.text or "", getattr(message, "entities", None))


async def send_long(bot, chat_id: int, text: str) -> None:
    """Send text in chunks below Telegram's 4096 character limit."""
    while text:
        chunk, text = text[:4000], text[4000:]
        await bot.send_message(chat_id=chat_id, text=chunk)


async def send_file(bot, chat_id: int, path: Path, filename: str, retries: int = 2) -> None:
    """Upload a document; returns only after Telegram accepted it, else raises."""
    last: Exception | None = None
    for attempt in range(retries + 1):
        try:
            with open(path, "rb") as fh:
                await bot.send_document(
                    chat_id=chat_id, document=fh, filename=filename,
                    read_timeout=120, write_timeout=300, connect_timeout=30,
                )
            return
        except TelegramError as exc:
            last = exc
            wait = getattr(exc, "retry_after", None)
            await asyncio.sleep(float(wait) + 1 if wait else 2 * (attempt + 1))
    raise last  # type: ignore[misc]


def explain_telegram_error(exc: Exception) -> str:
    msg = str(exc)
    if "too large" in msg.lower() or "413" in msg:
        return "file is larger than Telegram allows"
    return "Telegram rejected or could not receive the upload"


def kb(*rows: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(t, callback_data=d) for t, d in row] for row in rows])


def preflight_message(exc: Exception) -> str:
    if isinstance(exc, (TemplateError, RenderError)):
        return f"ERROR: {exc}"
    return "ERROR: Generation could not start."


# ---------------------------------------------------------------- simple commands
@admin_only
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Welcome to Bulk Certificate Generator Bot.\n\n"
        "I generate participation certificates from the official template.\n\n" + HELP_TEXT
    )


@admin_only
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(HELP_TEXT)


@admin_only
async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    app = app_of(context)
    uid = update.effective_user.id
    desc = app.db.get_description()
    lines = []
    if desc:
        preview = desc if len(desc) <= 300 else desc[:300] + "..."
        lines.append(f"Saved description: SET\n{preview}")
    else:
        lines.append("Saved description: NOT SET (it is saved when you enter one in /create_individual or /create_zip)")
    lines.append(f"\nActive template: {template_label(app.db.get_active_template(uid))}")
    s = app.sessions.get(uid)
    if s is None:
        if app.sessions.pop_expired_notice(uid):
            lines.append("\nYour previous session expired.")
        else:
            lines.append("\nBatch session: none active.")
    else:
        lines.append(f"\n{'Individual' if s.mode == 'individual' else 'Batch'} session: {s.state.value}")
        if s.event_name:
            lines.append(f"Event: {s.event_name}")
        if s.state == State.GENERATING:
            lines.append(f"Progress: {s.progress_done}/{s.progress_total} certificates")
        elif s.names:
            lines.append(f"Participants: {len(s.names)}")
    await update.message.reply_text("\n".join(lines))


@admin_only
async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    app = app_of(context)
    result = app.sessions.cancel(update.effective_user.id)
    if result == "none":
        await update.message.reply_text("No active session to cancel.")
    elif result == "stopping":
        await update.message.reply_text("Stopping generation... temporary files will be deleted.")
    else:
        await update.message.reply_text(
            "Session cancelled. Temporary files deleted. The saved description was not changed."
        )


# ------------------------------------------------------------ individual mode
async def run_individual(app: App, bot, chat_id: int, uid: int, names: list[str], description: str,
                         template, cancelled=None) -> None:
    """Generate and send one PNG per name (no ZIP). Used by /create_individual.

    An empty name or description (skipped in /create_individual) leaves that placeholder blank.
    """
    if app.gen_lock.locked():
        await bot.send_message(chat_id=chat_id, text="Another generation is in progress. Yours will start as soon as it finishes.")
    async with app.gen_lock:
        await bot.send_message(chat_id=chat_id, text=f"Generating {len(names)} certificate(s)...")
        work = Path(await asyncio.to_thread(_mkdtemp, app.cfg.temp_dir, "ind_"))
        try:
            try:
                results = await asyncio.to_thread(
                    app.generator.generate, names, description, work, None, cancelled, template=template)
            except GenerationCancelled:
                await bot.send_message(chat_id=chat_id, text="Generation cancelled. Temporary files deleted.")
                return
            except (TemplateError, RenderError) as exc:
                await bot.send_message(chat_id=chat_id, text=preflight_message(exc))
                return
            except Exception:
                log.exception("Individual generation crashed")
                await bot.send_message(chat_id=chat_id, text="ERROR: Certificate generation failed unexpectedly.")
                return

            failures: list[str] = []
            ok = 0
            for r in results:
                label = r.name or "(no name)"
                if not r.ok:
                    failures.append(f"- {label}: {r.error}")
                    continue
                try:
                    await send_file(bot, chat_id, r.path, r.filename)
                    ok += 1
                except Exception as exc:
                    failures.append(f"- {label}: generated but upload failed ({explain_telegram_error(exc)})")
            text = (
                "Certificate generation completed.\n\n"
                f"Total certificates: {len(names)}\n"
                f"Successfully generated: {ok}"
            )
            if failures:
                text += "\n\nFailed:\n" + "\n".join(failures)
            await send_long(bot, chat_id, text)
            app.db.add_history(uid, "individual", None, len(names), ok, len(names) - ok)
        finally:
            shutil.rmtree(work, ignore_errors=True)


def _mkdtemp(root: Path, prefix: str) -> str:
    import tempfile
    root.mkdir(parents=True, exist_ok=True)
    return tempfile.mkdtemp(prefix=prefix, dir=root)


# ------------------------------------------------------------------ templates
PREVIEW_DESC = "This is a sample description used to preview your template."


def template_label(rec: TemplateRecord | None) -> str:
    return "0 - Default (built-in)" if rec is None else f"{rec.id} - {rec.name} ({rec.kind})"


def _template_id(text: str) -> int | None:
    arg = extract_command_argument(text).lstrip("#").strip()
    return int(arg) if arg.isdigit() else None


@admin_only
async def cmd_upload_template(update: Update, context: ContextTypes.DEFAULT_TYPE):
    app = app_of(context)
    uid = update.effective_user.id
    if len(app.db.list_templates(uid)) >= app.cfg.max_templates_per_user:
        await update.message.reply_text(
            f"You already have {app.cfg.max_templates_per_user} templates. Remove one with /delete_template <id>.")
        return
    name = re.sub(r"\s+", " ", strip_markup(extract_command_argument(rich_text(update.message)))).strip()[:40] or "My template"
    drop_pending(app, uid)
    app.awaiting_upload[uid] = (name, time.time() + app.cfg.upload_wait_seconds)
    await update.message.reply_text(
        f'Ready to receive template "{name}".\n\n'
        "Send ONE of:\n"
        '1) a PowerPoint file (.pptx) that contains a text box with the text "Name" and one with "Description"\n'
        "2) an image (PNG/JPG) of your certificate design - I will turn it into an editable PPTX with those two fields\n\n"
        "Send it as a File/Document (not as a compressed photo) for the best quality. Use /cancel_upload to abort."
    )


def drop_pending(app: App, uid: int) -> None:
    """Forget an unfinished template mapping and delete its stored file."""
    pend = app.pending_map.pop(uid, None)
    if pend:
        (app.cfg.uploads_dir / pend["filename"]).unlink(missing_ok=True)


@admin_only
async def cmd_cancel_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    app = app_of(context)
    uid = update.effective_user.id
    gone = app.awaiting_upload.pop(uid, None) or uid in app.pending_map
    drop_pending(app, uid)
    await update.message.reply_text("Template upload cancelled." if gone else "No template upload is pending.")


async def finalize_template(app: App, bot, chat_id: int, uid: int, name: str, kind: str, filename: str,
                            name_ph: str, desc_ph: str, work: Path, overwrote: bool = False) -> TemplateRecord:
    """Render a preview with the candidate template; only if it works is it saved and activated."""
    candidate = TemplateRecord(0, uid, name, kind, filename, name_ph, desc_ph)
    async with app.gen_lock:
        results = await asyncio.to_thread(
            app.generator.generate, ["Sample Name"], PREVIEW_DESC, work / "preview", None, None, candidate)
    if not results[0].ok:
        raise UploadError(f"The template could not be used: {results[0].error}")
    rec = app.db.add_template(uid, name, kind, filename, name_ph, desc_ph)
    app.db.set_active_template(uid, rec.id)
    app.awaiting_upload.pop(uid, None)
    await send_file(bot, chat_id, results[0].path, "preview.png")
    text = f'Template saved as #{rec.id} "{rec.name}" and is now ACTIVE.\nThe image above is a preview.'
    if overwrote:
        text += "\n\nThe text already in the Name/Description boxes is overwritten for every certificate."
    await bot.send_message(chat_id=chat_id, text=text)
    return rec


@admin_only
async def on_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    app = app_of(context)
    uid, msg = update.effective_user.id, update.message
    entry = app.awaiting_upload.get(uid)
    if not entry or entry[1] < time.time():
        app.awaiting_upload.pop(uid, None)
        await msg.reply_text("To add a template, send /upload_template first.")
        return
    name = entry[0]

    doc = getattr(msg, "document", None)
    photos = getattr(msg, "photo", None)
    if doc:
        ext = Path(doc.file_name or "").suffix.lower()
        mime = (doc.mime_type or "").lower()
        if ext == ".pptx":
            kind = "pptx"
        elif mime.startswith("image/") or ext in {".png", ".jpg", ".jpeg", ".webp"}:
            kind = "image"
        else:
            await msg.reply_text("Unsupported file. Send a .pptx file or a PNG/JPG image.")
            return
        file_id, size = doc.file_id, doc.file_size or 0
    elif photos:
        kind, file_id, size = "image", photos[-1].file_id, photos[-1].file_size or 0
    else:
        return
    if size > app.cfg.max_upload_bytes:
        await msg.reply_text(f"File is too large (max {app.cfg.max_upload_bytes // (1024 * 1024)} MB).")
        return

    chat_id = update.effective_chat.id
    await msg.reply_text("Checking your template and rendering a preview...")
    work = Path(await asyncio.to_thread(_mkdtemp, app.cfg.temp_dir, "upl_"))
    stored: Path | None = None
    try:
        src = work / "upload.bin"
        tg_file = await context.bot.get_file(file_id)
        await tg_file.download_to_drive(custom_path=str(src))
        candidates = None
        if kind == "pptx":
            pptx_path = src
            try:
                name_ph, desc_ph = await asyncio.to_thread(analyse_pptx, src)
            except NeedsMapping as nm:
                candidates, name_ph, desc_ph = nm.candidates, "", ""
        else:
            pptx_path = work / "template.pptx"
            await asyncio.to_thread(image_to_pptx, src, pptx_path, work)
            name_ph, desc_ph = NAME_FIELD, DESCRIPTION_FIELD
        filename = f"{secrets.token_hex(8)}.pptx"
        app.cfg.uploads_dir.mkdir(parents=True, exist_ok=True)
        stored = app.cfg.uploads_dir / filename
        shutil.copyfile(pptx_path, stored)

        if candidates is not None:  # no placeholders: let the owner pick the existing Name/Description boxes
            drop_pending(app, uid)
            app.awaiting_upload.pop(uid, None)
            app.pending_map[uid] = dict(name=name, filename=filename, cands=candidates, step="name",
                                        name_loc=None, expires=time.time() + app.cfg.upload_wait_seconds)
            stored = None
            await msg.reply_text(
                'I did not find "Name" / "Description" placeholders, so I will overwrite text that already exists.\n\n'
                "Which text is the participant NAME?\n\n" + candidate_list(candidates),
                reply_markup=candidate_keyboard("name", candidates))
            return

        rec = await finalize_template(app, context.bot, chat_id, uid, name, kind, filename, name_ph, desc_ph, work,
                                      overwrote=is_locator(name_ph) or is_locator(desc_ph))
        stored = None  # kept
        if kind == "image":
            await msg.reply_text(
                "I added a \"Name\" and a \"Description\" field on your image. Positions are a default guess: "
                "download the PPTX below, move/resize/restyle the two fields in PowerPoint, then upload it again "
                "with /upload_template.")
            await send_file(context.bot, chat_id, pptx_path, f"{sanitize_filename(rec.name)}.pptx")
    except (UploadError, TemplateError, RenderError) as exc:
        await msg.reply_text(f"ERROR: {exc}\n\nSend a corrected file, or /cancel_upload.")
    except TelegramError:
        log.exception("Telegram error during upload handling")
        await msg.reply_text("Could not download or send the file via Telegram. Please try again.")
    except Exception:
        log.exception("Template upload failed")
        await msg.reply_text("ERROR: The template could not be processed.")
    finally:
        if stored is not None:
            stored.unlink(missing_ok=True)
        shutil.rmtree(work, ignore_errors=True)


def candidate_list(cands) -> str:
    return "\n".join(f"{i + 1}. {c.text[:50]}{'...' if len(c.text) > 50 else ''}" for i, c in enumerate(cands))


def candidate_keyboard(step: str, cands, exclude: int | None = None) -> InlineKeyboardMarkup:
    buttons = [InlineKeyboardButton(str(i + 1), callback_data=f"tm:{step}:{i}")
               for i in range(len(cands)) if i != exclude]
    rows = [buttons[i:i + 5] for i in range(0, len(buttons), 5)]
    rows.append([InlineKeyboardButton("Cancel", callback_data="tm:cancel:0")])
    return InlineKeyboardMarkup(rows)


TM_RE = re.compile(r"^tm:(name|desc|cancel):(\d{1,2})$")


@admin_only
async def on_map_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Owner picks which existing text boxes are the Name and the Description."""
    app = app_of(context)
    q, uid, chat_id = update.callback_query, update.effective_user.id, update.effective_chat.id
    m = TM_RE.match(q.data or "")
    pend = app.pending_map.get(uid)
    if not m or pend is None or pend["expires"] < time.time():
        drop_pending(app, uid)
        await q.answer("This template setup expired. Send /upload_template again.", show_alert=True)
        return
    action, idx = m.group(1), int(m.group(2))
    cands = pend["cands"]
    if action == "cancel":
        drop_pending(app, uid)
        await q.answer("Cancelled")
        await _strip_buttons(q, "Template upload cancelled.")
        return
    if idx >= len(cands) or action != pend["step"]:
        await q.answer("Already processed.")
        return
    if action == "name":
        pend["name_loc"], pend["name_idx"], pend["step"] = cands[idx].locator, idx, "desc"
        await q.answer()
        await _strip_buttons(q, f"NAME box: {idx + 1}")
        await context.bot.send_message(
            chat_id=chat_id, text="Which text is the DESCRIPTION?\n\n" + candidate_list(cands),
            reply_markup=candidate_keyboard("desc", cands, exclude=idx))
        return
    if idx == pend.get("name_idx"):
        await q.answer("Pick a different box for the description.", show_alert=True)
        return
    pend = app.pending_map.pop(uid)          # claim: a double tap cannot finish twice
    await q.answer("Rendering preview...")
    await _strip_buttons(q, f"DESCRIPTION box: {idx + 1}")
    work = Path(await asyncio.to_thread(_mkdtemp, app.cfg.temp_dir, "upl_"))
    keep = False
    try:
        await finalize_template(app, context.bot, chat_id, uid, pend["name"], "pptx", pend["filename"],
                                pend["name_loc"], cands[idx].locator, work, overwrote=True)
        keep = True
    except (UploadError, TemplateError, RenderError) as exc:
        await context.bot.send_message(chat_id=chat_id, text=f"ERROR: {exc}")
    except Exception:
        log.exception("Template mapping failed")
        await context.bot.send_message(chat_id=chat_id, text="ERROR: The template could not be processed.")
    finally:
        if not keep:
            (app.cfg.uploads_dir / pend["filename"]).unlink(missing_ok=True)
        shutil.rmtree(work, ignore_errors=True)


@admin_only
async def cmd_templates(update: Update, context: ContextTypes.DEFAULT_TYPE):
    app = app_of(context)
    uid = update.effective_user.id
    active = app.db.get_active_template(uid)
    active_id = active.id if active else 0
    rows = [(0, "Default (built-in)", "pptx")] + [(t.id, t.name, t.kind) for t in app.db.list_templates(uid)]
    lines = [f"{'> ' if i == active_id else '  '}{i} - {n} ({k})" for i, n, k in rows]
    await update.message.reply_text(
        "YOUR TEMPLATES (> = active)\n\n" + "\n".join(lines) +
        "\n\n/use_template <id>   /get_template <id>   /delete_template <id>   /upload_template")


@admin_only
async def cmd_use_template(update: Update, context: ContextTypes.DEFAULT_TYPE):
    app = app_of(context)
    uid, tid = update.effective_user.id, _template_id(update.message.text)
    if tid is None:
        await update.message.reply_text("Usage: /use_template <id>  (see /templates)")
        return
    if tid == 0:
        app.db.set_active_template(uid, None)
        await update.message.reply_text("Active template: built-in default.")
        return
    rec = app.db.get_template(tid, uid)
    if rec is None:
        await update.message.reply_text("Template not found.")
        return
    app.db.set_active_template(uid, rec.id)
    await update.message.reply_text(f'Active template: #{rec.id} "{rec.name}".')


@admin_only
async def cmd_delete_template(update: Update, context: ContextTypes.DEFAULT_TYPE):
    app = app_of(context)
    uid, tid = update.effective_user.id, _template_id(update.message.text)
    if not tid:
        await update.message.reply_text("Usage: /delete_template <id>  (the built-in default cannot be deleted)")
        return
    rec = app.db.delete_template(tid, uid)
    if rec is None:
        await update.message.reply_text("Template not found.")
        return
    (app.cfg.uploads_dir / rec.filename).unlink(missing_ok=True)
    await update.message.reply_text(f'Template #{rec.id} "{rec.name}" deleted.')


@admin_only
async def cmd_get_template(update: Update, context: ContextTypes.DEFAULT_TYPE):
    app = app_of(context)
    uid, tid = update.effective_user.id, _template_id(update.message.text)
    if tid is None:
        await update.message.reply_text("Usage: /get_template <id>")
        return
    if tid == 0:
        path, fname = app.cfg.template_path, "default_template.pptx"
    else:
        rec = app.db.get_template(tid, uid)
        if rec is None:
            await update.message.reply_text("Template not found.")
            return
        path, fname = app.cfg.uploads_dir / rec.filename, f"{sanitize_filename(rec.name)}.pptx"
    try:
        await send_file(context.bot, update.effective_chat.id, path, fname)
    except Exception:
        await update.message.reply_text("Could not send the template file.")


# ------------------------------------------------------------------ batch mode
def prompt_for(session, app: App) -> tuple[str, InlineKeyboardMarkup | None]:
    st = session.state
    if session.mode == "individual":
        if st == State.WAITING_FOR_DESCRIPTION:
            return "Enter the event description.\n\nSend /skip to leave the description empty.", None
        if st == State.WAITING_FOR_DESCRIPTION_CHOICE:
            saved = app.db.get_description() or ""
            preview = saved if len(saved) <= 500 else saved[:500] + "..."
            return (f"A saved description exists:\n\n{preview}\n\nUse it, enter a new one, or send /skip to leave "
                    "the description empty.",
                    kb([("Use saved description", f"cz:reuse:{session.sid}")],
                       [("Enter a new description", f"cz:new:{session.sid}")]))
        if st == State.WAITING_FOR_PARTICIPANT_NAMES:
            return ("Enter the participant name(s), separated by commas.\n\n"
                    "Send /skip to leave the name empty."), None
        return "Generation in progress. Use /status to follow it or /cancel to stop it.", None
    if st == State.WAITING_FOR_EVENT_NAME:
        return "Enter Folder/Event Name", None
    if st == State.WAITING_FOR_DESCRIPTION:
        return "Enter Description of Event", None
    if st == State.WAITING_FOR_DESCRIPTION_CHOICE:
        saved = app.db.get_description() or ""
        preview = saved if len(saved) <= 500 else saved[:500] + "..."
        return (
            f"A saved description exists:\n\n{preview}\n\nWhich description should be used?",
            kb([("Reuse saved description", f"cz:reuse:{session.sid}")],
               [("Enter a new description", f"cz:new:{session.sid}")]),
        )
    if st == State.WAITING_FOR_PARTICIPANT_NAMES:
        return "Enter Participant names separated by comma", None
    if st == State.WAITING_FOR_CONFIRMATION:
        return format_review(session), kb(
            [("CONFIRM GENERATION", f"cz:confirm:{session.sid}"), ("CANCEL", f"cz:cancel:{session.sid}")]
        )
    return "Generation in progress. Use /status to follow it or /cancel to stop it.", None


async def begin_session(update: Update, context: ContextTypes.DEFAULT_TYPE, mode: str) -> None:
    app = app_of(context)
    uid, chat_id = update.effective_user.id, update.effective_chat.id
    try:
        s = app.sessions.start(uid, chat_id, mode)
    except SessionActiveError:
        s = app.sessions.get(uid)
        if s is not None and s.state == State.GENERATING:
            await update.message.reply_text("A batch is being generated right now. Use /cancel to stop it first.")
            return
        if s is not None:
            s.pending_mode = mode       # remembered so "Cancel and restart" starts the requested wizard
            await update.message.reply_text(
                "You already have an active session. Cancel it and start over?",
                reply_markup=kb([("Cancel and restart", f"cz:restart:{s.sid}"),
                                 ("Keep current session", f"cz:keep:{s.sid}")]),
            )
            return
        s = app.sessions.start(uid, chat_id, mode)  # it expired between the two calls
    if mode == "individual":
        app.sessions.begin_individual(s, bool(app.db.get_description()))
    text, markup = prompt_for(s, app)
    await update.message.reply_text(text, reply_markup=markup)


@admin_only
async def cmd_create_zip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await begin_session(update, context, "zip")


@admin_only
async def cmd_create_individual(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Guided single/multiple certificate creation (description + names, each skippable with /skip)."""
    await begin_session(update, context, "individual")


@admin_only
async def cmd_skip(update: Update, context: ContextTypes.DEFAULT_TYPE):
    app = app_of(context)
    uid = update.effective_user.id
    s = app.sessions.get(uid)
    if s is None:
        await update.message.reply_text("Nothing to skip. /skip works inside /create_individual.")
        return
    if s.mode != "individual":
        await update.message.reply_text("/skip is only available in /create_individual.")
        return
    what = app.sessions.skip(s)
    if what == "description":
        await update.message.reply_text("Description skipped: the certificates will have no description.")
        text, markup = prompt_for(s, app)
        await update.message.reply_text(text, reply_markup=markup)
    elif what == "name":
        await update.message.reply_text("Name skipped: the certificate will have no name.")
        await finish_individual(app, context.bot, s, [""])
    else:
        await update.message.reply_text("Nothing to skip right now.")


async def finish_individual(app: App, bot, s, names: list[str]) -> None:
    """Validate, then generate for an individual-mode session."""
    uid, chat_id = s.user_id, s.chat_id
    template = app.db.get_active_template(uid)
    try:
        app.generator.preflight(template)
    except Exception as exc:
        log.error("Preflight failed: %s", exc)
        await bot.send_message(chat_id=chat_id, text=preflight_message(exc))
        return
    if not app.sessions.start_generating(s, names):
        return                                   # duplicate message / double /skip
    try:
        if s.description_is_new and s.description:   # a newly typed description becomes the saved default
            app.db.set_description(s.description)
        await run_individual(app, bot, chat_id, uid, names, s.description, template,
                             cancelled=s.cancel_event.is_set)
    finally:
        app.sessions.finish(uid)


@admin_only
async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    app = app_of(context)
    uid = update.effective_user.id
    text = rich_text(update.message)
    s = app.sessions.get(uid)
    if s is None:
        if app.sessions.pop_expired_notice(uid):
            await update.message.reply_text("Your session expired. Send /create_zip or /create_individual to start again.")
        else:
            await update.message.reply_text("No active session. Use /create_individual, /create_zip or /help.")
        return

    st = s.state
    if s.mode == "individual":
        if st == State.WAITING_FOR_DESCRIPTION:
            try:
                desc = validate_description(text, app.cfg.max_description_length)
            except ValidationError as exc:
                await update.message.reply_text(f"ERROR: {exc}\n\n{prompt_for(s, app)[0]}")
                return
            app.sessions.set_description(s, desc, is_new=True)
        elif st == State.WAITING_FOR_PARTICIPANT_NAMES:
            try:
                names = parse_names(strip_markup(text), app.cfg.max_names_individual, app.cfg.max_name_length)
            except ValidationError as exc:
                await update.message.reply_text(f"ERROR: {exc}\n\n{prompt_for(s, app)[0]}")
                return
            await finish_individual(app, context.bot, s, names)
            return
        elif st == State.WAITING_FOR_DESCRIPTION_CHOICE:
            await update.message.reply_text("Please choose one of the buttons above, send /skip, or /cancel.")
            return
        else:
            await update.message.reply_text("Generation in progress. Use /status or /cancel.")
            return
        prompt, markup = prompt_for(s, app)
        await update.message.reply_text(prompt, reply_markup=markup)
        return

    if st == State.WAITING_FOR_EVENT_NAME:
        try:
            folder = sanitize_event_name(strip_markup(text))
        except ValidationError as exc:
            await update.message.reply_text(f"ERROR: {exc}\n\nEnter Folder/Event Name")
            return
        raw = re.sub(r"\s+", " ", strip_markup(text)).strip()[:80]
        app.sessions.set_event(s, raw, folder, bool(app.db.get_description()))
    elif st == State.WAITING_FOR_DESCRIPTION:
        try:
            desc = validate_description(text, app.cfg.max_description_length)
        except ValidationError as exc:
            await update.message.reply_text(f"ERROR: {exc}\n\nEnter Description of Event")
            return
        app.sessions.set_description(s, desc, is_new=True)
    elif st == State.WAITING_FOR_PARTICIPANT_NAMES:
        try:
            names = parse_names(strip_markup(text), app.cfg.max_names_batch, app.cfg.max_name_length)
        except ValidationError as exc:
            await update.message.reply_text(f"ERROR: {exc}\n\nEnter Participant names separated by comma")
            return
        s.template = app.db.get_active_template(uid)
        app.sessions.set_names(s, names)
    elif st == State.WAITING_FOR_DESCRIPTION_CHOICE:
        await update.message.reply_text("Please choose one of the buttons above, or /cancel.")
        return
    elif st == State.WAITING_FOR_CONFIRMATION:
        await update.message.reply_text("Please press CONFIRM GENERATION or CANCEL on the review message.")
        return
    else:
        await update.message.reply_text("Generation in progress. Use /status or /cancel.")
        return

    prompt, markup = prompt_for(s, app)
    await update.message.reply_text(prompt, reply_markup=markup)


@admin_only
async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    app = app_of(context)
    q = update.callback_query
    uid = update.effective_user.id
    m = CALLBACK_RE.match(q.data or "")
    if not m:
        await q.answer()
        return
    action, sid = m.groups()
    s = app.sessions.valid_callback(uid, sid)
    if s is None:
        await q.answer("This session is no longer active.", show_alert=True)
        await _strip_buttons(q, "(expired - send /create_zip to start again)")
        return

    if action == "confirm":
        claimed = app.sessions.claim_confirmation(uid, sid)  # atomic: only the first press wins
        if claimed is None:
            await q.answer("Already processed.")
            return
        await q.answer("Generation started")
        await _strip_buttons(q, "Confirmed. Generating certificates...")
        await run_batch(app, claimed, context.bot)
        return

    if action == "cancel":
        result = app.sessions.cancel(uid)
        await q.answer("Cancelled")
        await _strip_buttons(q, "Cancelled.")
        text = ("Stopping generation... temporary files will be deleted." if result == "stopping" else
                "Session cancelled. Temporary files deleted. The saved description was not changed.")
        await context.bot.send_message(chat_id=s.chat_id, text=text)
        return

    if action == "restart":
        if s.state == State.GENERATING:
            await q.answer("A batch is generating; use /cancel first.", show_alert=True)
            return
        mode = s.pending_mode or "zip"
        app.sessions.cancel(uid)
        new = app.sessions.start(uid, s.chat_id, mode)
        if mode == "individual":
            app.sessions.begin_individual(new, bool(app.db.get_description()))
        await q.answer("Restarted")
        await _strip_buttons(q, "Previous session cancelled.")
        text, markup = prompt_for(new, app)
        await context.bot.send_message(chat_id=s.chat_id, text=text, reply_markup=markup)
        return

    if action == "keep":
        await q.answer("Continuing")
        await _strip_buttons(q, "Continuing your current session.")
        text, markup = prompt_for(s, app)
        await context.bot.send_message(chat_id=s.chat_id, text=text, reply_markup=markup)
        return

    # reuse / new: only valid while the description choice is pending
    if s.state != State.WAITING_FOR_DESCRIPTION_CHOICE:
        await q.answer("Already processed.")
        return
    if action == "reuse":
        saved = app.db.get_description()
        if not saved:
            app.sessions.ask_new_description(s)
            await q.answer()
            await _strip_buttons(q, "No saved description found.")
        else:
            app.sessions.set_description(s, saved, is_new=False)
            await q.answer("Using saved description")
            await _strip_buttons(q, "Using the saved description.")
    else:  # new
        app.sessions.ask_new_description(s)
        await q.answer()
        await _strip_buttons(q, "Entering a new description.")
    text, markup = prompt_for(s, app)
    await context.bot.send_message(chat_id=s.chat_id, text=text, reply_markup=markup)


async def _strip_buttons(query, note: str) -> None:
    """Remove the inline keyboard so it cannot be pressed twice."""
    try:
        base = query.message.text or ""
        await query.edit_message_text(f"{base}\n\n{note}"[:4000], reply_markup=None)
    except TelegramError:
        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except TelegramError:
            pass


async def run_batch(app: App, s, bot) -> None:
    """Generate, zip and deliver a confirmed batch."""
    uid, chat_id = s.user_id, s.chat_id
    zips: list[Path] = []
    try:
        # The default description changes only now, after explicit confirmation.
        if s.description_is_new:
            app.db.set_description(s.description)
        if app.gen_lock.locked():
            await bot.send_message(chat_id=chat_id, text="Another generation is running; yours will start next.")
        async with app.gen_lock:
            def progress(done, total):
                s.progress_done, s.progress_total = done, total

            try:
                results = await asyncio.to_thread(
                    app.generator.generate, s.names, s.description, s.temp_dir,
                    progress, s.cancel_event.is_set, template=s.template,
                )
            except GenerationCancelled:
                await bot.send_message(chat_id=chat_id, text="Generation cancelled. Temporary files deleted.")
                return
            except (TemplateError, RenderError) as exc:
                await bot.send_message(chat_id=chat_id, text=preflight_message(exc))
                return
            except Exception:
                log.exception("Batch generation crashed")
                await bot.send_message(chat_id=chat_id, text="ERROR: Certificate generation failed unexpectedly.")
                return

            ok = [r for r in results if r.ok]
            failed = [r for r in results if not r.ok]
            failure_text = "\n".join(f"- {r.name}: {r.error}" for r in failed)
            if not ok:
                await send_long(bot, chat_id, "ERROR: No certificates could be generated.\n\n" + failure_text)
                app.db.add_history(uid, "batch", s.event_name, len(s.names), 0, len(failed))
                return

            try:
                zips = await asyncio.to_thread(
                    build_zips, s.folder_name, [(r.filename, r.path) for r in ok],
                    s.temp_dir / "zip", app.cfg.telegram_max_upload_bytes,
                )
            except ZipError as exc:
                await bot.send_message(chat_id=chat_id, text=f"ERROR: Could not create the ZIP file: {exc}")
                return

            sent: list[str] = []
            for z in zips:
                try:
                    await send_file(bot, chat_id, z, z.name)
                    sent.append(z.name)
                except Exception as exc:
                    saved_note = _keep_zip(app, z)
                    await bot.send_message(
                        chat_id=chat_id,
                        text=f"UPLOAD FAILED for {z.name}: {explain_telegram_error(exc)}.\n{saved_note}",
                    )
            if len(sent) != len(zips):
                app.db.add_history(uid, "batch", s.event_name, len(s.names), len(ok), len(failed))
                return  # never claim completion when delivery failed

            text = (
                "GENERATION COMPLETED\n\n"
                f"Event: {s.event_name}\n\n"
                f"Total participants: {len(s.names)}\n\n"
                f"Successful certificates: {len(ok)}\n\n"
                f"ZIP file: {', '.join(sent)}"
            )
            if failed:
                text += f"\n\nFailed certificates: {len(failed)}\n{failure_text}"
            await send_long(bot, chat_id, text)
            app.db.add_history(uid, "batch", s.event_name, len(s.names), len(ok), len(failed))
    finally:
        app.sessions.finish(uid)


def _keep_zip(app: App, zip_path: Path) -> str:
    try:
        app.cfg.output_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(zip_path, app.cfg.output_dir / zip_path.name)
        return "The ZIP was kept in the server's output folder so it can be retrieved manually."
    except OSError:
        return "The ZIP could not be kept on the server either."


# ----------------------------------------------------------------- application
async def on_error(update, context: ContextTypes.DEFAULT_TYPE):
    log.error("Unhandled error", exc_info=context.error)
    if isinstance(update, Update) and update.effective_chat and update.effective_chat.type == "private":
        try:
            await context.bot.send_message(update.effective_chat.id, "Something went wrong. Please try again.")
        except TelegramError:
            pass


def build_application(cfg: Config) -> Application:
    cfg.ensure_dirs()
    db = Database(cfg.db_path)
    db.sync_admins(cfg.admin_ids)
    sessions = SessionManager(cfg.session_timeout, cfg.temp_dir)
    sessions.purge_stale_temp()
    known = {t.filename for uid in cfg.admin_ids for t in db.list_templates(uid)}
    for f in cfg.uploads_dir.glob("*.pptx"):   # half-finished uploads from a previous run
        if f.name not in known:
            f.unlink(missing_ok=True)
    generator = CertificateGenerator(cfg)
    try:
        generator.preflight()
        log.info("Template and tools OK.")
    except Exception as exc:
        log.warning("Preflight warning: %s", exc)

    application = ApplicationBuilder().token(cfg.bot_token).concurrent_updates(True).build()
    application.bot_data["app"] = App(cfg, db, sessions, generator)

    private = filters.ChatType.PRIVATE
    for name, fn in [
        ("start", cmd_start), ("help", cmd_help), ("create_zip", cmd_create_zip),
        ("create_individual", cmd_create_individual), ("skip", cmd_skip), ("cancel", cmd_cancel),
        ("status", cmd_status), ("upload_template", cmd_upload_template), ("cancel_upload", cmd_cancel_upload),
        ("templates", cmd_templates), ("use_template", cmd_use_template),
        ("delete_template", cmd_delete_template), ("get_template", cmd_get_template),
    ]:
        application.add_handler(CommandHandler(name, fn, filters=private))
    application.add_handler(MessageHandler((filters.Document.ALL | filters.PHOTO) & private, on_upload))
    application.add_handler(CallbackQueryHandler(on_callback, pattern=r"^cz:"))
    application.add_handler(CallbackQueryHandler(on_map_callback, pattern=r"^tm:"))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & private, on_text))
    application.add_error_handler(on_error)
    return application


def main() -> int:
    logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # keeps the bot token out of logs
    try:
        cfg = Config.from_env()
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1
    application = build_application(cfg)
    log.info("Bot started (single-user mode).")
    application.run_polling(allowed_updates=Update.ALL_TYPES)
    return 0


if __name__ == "__main__":
    sys.exit(main())
