import asyncio
import os
import shutil
import types
from pathlib import Path

import pytest
from PIL import Image

from certificate_generator import CertResult
from config import BASE_DIR, Config
from database import Database
from session_manager import SessionManager
from validators import unique_filename

TEMPLATE = BASE_DIR / "tests" / "fixtures" / "ieee_template.pptx"   # tests use the original IEEE template, independent of your own
DESC = "For successfully participating in the IEEE Expert Talk on Novel SiC Devices for Next Generation Power Electronic Applications."


def office_available(cfg: Config) -> bool:
    import shlex
    return shutil.which(shlex.split(cfg.soffice_bin)[0]) is not None and shutil.which(cfg.pdftoppm_bin) is not None


@pytest.fixture
def cfg(tmp_path) -> Config:
    c = Config(
        bot_token="TEST-TOKEN-NOT-REAL", admin_ids=[111],
        template_path=TEMPLATE, output_dir=tmp_path / "output", temp_dir=tmp_path / "temp",
        fonts_dir=BASE_DIR / "fonts", db_path=tmp_path / "test.db", uploads_dir=tmp_path / "uploads",
        soffice_bin=os.getenv("SOFFICE_BIN", "soffice"), png_dpi=60,
    )
    c.ensure_dirs()
    return c


@pytest.fixture
def need_template():
    if not TEMPLATE.exists():
        pytest.skip("templates/certificate_template.pptx missing")


@pytest.fixture
def need_office(cfg):
    if not office_available(cfg):
        pytest.skip("LibreOffice / pdftoppm not installed")


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "t.db")
    d.sync_admins([111])
    return d


# ---- fakes for handler tests (no Telegram network) -----------------------
class FakeMessage:
    def __init__(self, text="", chat_id=1):
        self.text, self.replies, self.markups, self.chat_id = text, [], [], chat_id

    async def reply_text(self, text, reply_markup=None, **kw):
        self.replies.append(text)
        self.markups.append(reply_markup)


class FakeBot:
    def __init__(self):
        self.messages, self.documents, self.fail_documents, self.files = [], [], False, {}

    async def send_message(self, chat_id, text, reply_markup=None, **kw):
        self.messages.append(text)

    async def get_file(self, file_id):
        data = self.files[file_id]

        class _F:
            async def download_to_drive(_s, custom_path=None):
                Path(custom_path).write_bytes(data)
        return _F()

    async def send_document(self, chat_id, document, filename=None, **kw):
        if self.fail_documents:
            from telegram.error import TelegramError
            raise TelegramError("Request Entity Too Large")
        self.documents.append((filename, document.read()))


class FakeQuery:
    def __init__(self, data, text="review"):
        self.data, self.answers = data, []
        self.message = types.SimpleNamespace(text=text)
        self.edits = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append(text)

    async def edit_message_text(self, text, reply_markup=None):
        self.edits.append(text)

    async def edit_message_reply_markup(self, reply_markup=None):
        pass


def make_update(user_id=111, text="", chat_type="private", query=None, document=None, photo=None):
    msg = FakeMessage(text)
    msg.document, msg.photo = document, photo
    return types.SimpleNamespace(
        effective_user=types.SimpleNamespace(id=user_id),
        effective_chat=types.SimpleNamespace(type=chat_type, id=user_id),
        message=msg, effective_message=msg, callback_query=query,
    )


class FakeGenerator:
    """Stands in for the LibreOffice pipeline: writes tiny PNGs."""

    def __init__(self):
        self.calls = []

    def preflight(self, template=None):
        self.preflights = getattr(self, 'preflights', []) + [template]

    def generate(self, names, description, work_dir, progress=None, cancelled=None, template=None):
        self.calls.append((list(names), description))
        self.templates = getattr(self, 'templates', []) + [template]
        out = Path(work_dir) / "png"
        out.mkdir(parents=True, exist_ok=True)
        used, results = set(), []
        for n in names:
            fn = unique_filename(n, used)
            Image.new("RGB", (20, 10), "white").save(out / fn)
            results.append(CertResult(n, fn, out / fn))
        if progress:
            progress(len(names), len(names))
        return results


@pytest.fixture
def harness(cfg, db):
    from bot import App
    gen = FakeGenerator()
    app = App(cfg, db, SessionManager(900, cfg.temp_dir), gen)
    db.sync_admins([111, 222])
    bot = FakeBot()
    context = types.SimpleNamespace(application=types.SimpleNamespace(bot_data={"app": app}), bot=bot)
    return types.SimpleNamespace(app=app, bot=bot, ctx=context, gen=gen)


def run(coro):
    return asyncio.run(coro)
