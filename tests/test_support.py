"""Support inbox (2026-11-27, same design as FontStory): users message
the owner through a persistent reply-keyboard button; the owner answers
by replying to the forwarded message in the bot chat. Since 2026-11-29
the message is held as a draft and shown back for confirmation before
anything reaches the owner. Covers the DB layer (pending + draft +
map), the composed message format and its numeric-id fallback, the
button lists, the keyboards, the confirm/cancel callback flow, and the
new i18n keys."""
import asyncio, os, sqlite3, sys, tempfile, types
from types import SimpleNamespace
_tmp = tempfile.mkdtemp()
os.environ["DATABASE_PATH"] = os.path.join(_tmp, "jobs.db")
os.environ["DOWNLOAD_DIR"] = os.path.join(_tmp, "downloads")
os.environ["PUBLIC_DIR"] = os.path.join(_tmp, "public")
os.environ.setdefault("BOT_TOKEN", "dummy")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

_fake_httpx = types.ModuleType("httpx")
class _FakeClient:
    def __init__(self, *a, **k): pass
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def post(self, *a, **k): raise RuntimeError("no network in tests")
_fake_httpx.Client = _FakeClient
sys.modules.setdefault("httpx", _fake_httpx)

# python-telegram-bot is not installed in the test venv, and neither are
# redis/rq — fake the three modules the same way test_file_cache fakes
# httpx. The fakes only need to exist at import time and record what
# the keyboard helpers pass them; main() (which builds real handlers)
# never runs in tests.
class _FakeButton:
    def __init__(self, *a, **k):
        self.args, self.kwargs = a, k
        self.text = a[0] if a else k.get("text")
        self.callback_data = k.get("callback_data")
class _FakeMarkup:
    def __init__(self, *a, **k):
        self.args, self.kwargs = a, k
        self.keyboard = a[0] if a else k.get("keyboard")
        self.inline_keyboard = a[0] if a else k.get("inline_keyboard")
        self.resize_keyboard = k.get("resize_keyboard")
        self.is_persistent = k.get("is_persistent")
_fake_telegram = types.ModuleType("telegram")
_fake_telegram.Update = _FakeButton
_fake_telegram.InlineKeyboardButton = _FakeButton
_fake_telegram.InlineKeyboardMarkup = _FakeMarkup
_fake_telegram.ReplyKeyboardMarkup = _FakeMarkup
_fake_telegram.ReplyKeyboardRemove = _FakeButton
_fake_telegram.InputFile = _FakeButton
_fake_telegram.InlineQueryResultsButton = _FakeButton
sys.modules.setdefault("telegram", _fake_telegram)
_fake_ext = types.ModuleType("telegram.ext")
class _FakeContextTypes:
    DEFAULT_TYPE = object()
_fake_ext.Application = _FakeButton
_fake_ext.CommandHandler = _FakeButton
_fake_ext.MessageHandler = _FakeButton
_fake_ext.CallbackQueryHandler = _FakeButton
_fake_ext.InlineQueryHandler = _FakeButton
_fake_ext.ContextTypes = _FakeContextTypes
_fake_ext.filters = _FakeButton()
_fake_ext.TypeHandler = _FakeButton
_fake_ext.ApplicationHandlerStop = type("ApplicationHandlerStop", (Exception,), {})
sys.modules.setdefault("telegram.ext", _fake_ext)
_fake_request = types.ModuleType("telegram.request")
_fake_request.HTTPXRequest = _FakeButton
sys.modules.setdefault("telegram.request", _fake_request)
_fake_redis = types.ModuleType("redis")
_fake_redis.Redis = _FakeButton
sys.modules.setdefault("redis", _fake_redis)
_fake_rq = types.ModuleType("rq")
_fake_rq.Queue = _FakeButton
sys.modules.setdefault("rq", _fake_rq)

import yt_dlp  # noqa: F401  (app.downloader imports it)
from app import db
from app.bot import SUPPORT_BUTTONS, CANCEL_BUTTONS, main_keyboard, cancel_keyboard, format_support_message, parse_user_id, on_message, on_support_confirm
from app.config import OWNER_ID
from app.i18n import LANGUAGES, STRINGS, t

NEW_KEYS = ("support_button", "support_prompt", "support_cancel", "support_sent",
            "support_cancelled", "support_reply_prefix", "support_hint",
            "support_confirm", "support_confirm_send")
USER = SimpleNamespace(first_name="Reza", username="rezashakeri", id=7688899559)


def _reset():
    con = sqlite3.connect(os.environ["DATABASE_PATH"])
    con.execute("DELETE FROM support_pending")
    con.execute("DELETE FROM support_draft")
    con.execute("DELETE FROM support_map")
    con.commit(); con.close()


def test_support_tables_exist():
    cols_p = [r[1] for r in sqlite3.connect(os.environ["DATABASE_PATH"]).execute("PRAGMA table_info(support_pending)")]
    cols_m = [r[1] for r in sqlite3.connect(os.environ["DATABASE_PATH"]).execute("PRAGMA table_info(support_map)")]
    assert cols_p == ["user_id", "created"], cols_p
    assert cols_m == ["owner_msg_id", "user_id", "created"], cols_m


def test_pending_set_is_clear():
    _reset()
    assert not db.is_support_pending(111)
    db.set_support_pending(111)
    assert db.is_support_pending(111)
    db.set_support_pending(111)  # idempotent: no duplicate row
    assert db.is_support_pending(111)
    db.clear_support_pending(111)
    assert not db.is_support_pending(111)
    db.clear_support_pending(111)  # clearing twice is harmless
    assert not db.is_support_pending(111)


def test_pending_is_per_user():
    _reset()
    db.set_support_pending(111)
    assert db.is_support_pending(111)
    assert not db.is_support_pending(222)


def test_support_draft_table_exists():
    cols = [r[1] for r in sqlite3.connect(os.environ["DATABASE_PATH"]).execute("PRAGMA table_info(support_draft)")]
    assert cols == ["user_id", "text", "created"], cols


def test_draft_set_get_clear():
    _reset()
    assert db.get_support_draft(111) is None
    db.set_support_draft(111, "hello")
    assert db.get_support_draft(111) == "hello"
    db.set_support_draft(111, "replaced")  # upsert replaces the draft
    assert db.get_support_draft(111) == "replaced"
    assert db.get_support_draft(222) is None  # per user
    db.clear_support_draft(111)
    assert db.get_support_draft(111) is None
    db.clear_support_draft(111)  # clearing twice is harmless
    assert db.get_support_draft(111) is None


def test_map_store_lookup():
    _reset()
    assert db.lookup_support_user(999) is None
    db.map_support_message(999, 111)
    assert db.lookup_support_user(999) == 111
    assert db.lookup_support_user(1000) is None
    db.map_support_message(999, 222)  # re-map replaces the row
    assert db.lookup_support_user(999) == 222


def test_format_support_message_full():
    msg = format_support_message(USER, "سلام، لینک خرابه")
    assert msg.startswith("📩 پیام پشتیبانی\n\n")
    assert "👤 Reza (@rezashakeri) — 7688899559" in msg
    assert "سلام، لینک خرابه" in msg
    assert msg.endswith("— برای پاسخ، روی همین پیام Reply بزن.")


def test_format_support_message_no_username():
    user = SimpleNamespace(first_name="Ali", username=None, id=42)
    msg = format_support_message(user, "hi")
    assert "👤 Ali — 42" in msg
    assert "(@" not in msg


def test_format_support_message_truncates_body():
    msg = format_support_message(USER, "x" * 5000)
    assert msg.count("x") == 3800, msg.count("x")


def test_parse_user_id_found():
    msg = format_support_message(USER, "hello")
    assert parse_user_id(msg) == 7688899559


def test_parse_user_id_missing():
    assert parse_user_id("hello world") is None
    assert parse_user_id("— 123 without newline") is None
    assert parse_user_id("") is None
    assert parse_user_id(None) is None


def test_new_i18n_keys_in_all_languages():
    for key in NEW_KEYS:
        for lang in LANGUAGES:
            value = STRINGS[lang].get(key)
            assert value and value.strip(), (lang, key)


def test_button_lists_cover_all_languages():
    assert len(SUPPORT_BUTTONS) == 5 and len(set(SUPPORT_BUTTONS)) == 5
    assert len(CANCEL_BUTTONS) == 5 and len(set(CANCEL_BUTTONS)) == 5
    for lang in LANGUAGES:
        assert t(lang, "support_button") in SUPPORT_BUTTONS, lang
        assert t(lang, "support_cancel") in CANCEL_BUTTONS, lang


def test_keyboards_carry_the_right_label():
    kb = main_keyboard("fa")
    assert kb.keyboard == [[t("fa", "support_button"), t("fa", "donate_button")]], kb.keyboard
    assert kb.resize_keyboard is True and kb.is_persistent is True
    ck = cancel_keyboard("en")
    assert ck.keyboard == [[t("en", "support_cancel")]], ck.keyboard
    assert ck.resize_keyboard is True and ck.is_persistent is True


class _FakeMessage:
    """Minimal stand-in for a telegram Message: only what on_message
    and on_support_confirm touch (text, reply_to_message, reply_text,
    edit_message_text)."""

    def __init__(self, text):
        self.text = text
        self.reply_to_message = None
        self.replies = []
        self.markups = []
        self.edits = []
        self.chat = SimpleNamespace(type="private")

    async def reply_text(self, text, reply_markup=None):
        self.replies.append(text)
        self.markups.append(reply_markup)
        return SimpleNamespace(message_id=1)

    async def edit_message_text(self, text, reply_markup=None):
        self.edits.append(text)
        return SimpleNamespace(message_id=1)


class _FakeCallbackQuery:
    """Minimal stand-in for a telegram CallbackQuery: data, from_user,
    message, answer(), edit_message_text()."""

    def __init__(self, data, user_id, message):
        self.data = data
        self.from_user = SimpleNamespace(id=user_id, first_name="Ali", username="ali")
        self.message = message
        self.answered = False
        self.edits = []

    async def answer(self, *a, **k):
        self.answered = True

    async def edit_message_text(self, text, reply_markup=None):
        self.edits.append(text)
        return SimpleNamespace(message_id=1)


def _make_callback_update(user_id, data, message):
    q = _FakeCallbackQuery(data, user_id, message)
    return SimpleNamespace(
        callback_query=q,
        effective_user=SimpleNamespace(id=user_id, first_name="Ali", username="ali"),
        effective_chat=SimpleNamespace(id=user_id),
        effective_message=message,
        message=message,
    )


class _FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text):
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=777)


def _make_update(user_id, text):
    msg = _FakeMessage(text)
    return SimpleNamespace(
        message=msg,
        effective_user=SimpleNamespace(id=user_id, first_name="Ali", username="ali"),
        effective_chat=SimpleNamespace(id=user_id),
        effective_message=msg,
    )


def test_pending_link_goes_to_support():
    """2026-11-29: a link sent while awaiting support is now held as
    a draft for confirmation — nothing reaches the owner yet."""
    _reset()
    user_id = 111
    db.set_support_pending(user_id)
    bot = _FakeBot()
    update = _make_update(user_id, "سلام، این لینک دانلود نمیشه https://youtu.be/dQw4w9WgXcQ")
    asyncio.run(on_message(update, SimpleNamespace(bot=bot)))
    assert bot.sent == []  # nothing forwarded yet
    assert db.get_support_draft(user_id) == "سلام، این لینک دانلود نمیشه https://youtu.be/dQw4w9WgXcQ"
    assert db.is_support_pending(user_id)  # still pending until confirm/cancel
    assert "https://youtu.be/dQw4w9WgXcQ" in update.message.replies[-1]
    markup = update.message.markups[-1]
    rows = markup.inline_keyboard
    assert len(rows) == 1 and len(rows[0]) == 2, rows
    assert rows[0][0].callback_data == "support:send"
    assert rows[0][1].callback_data == "support:cancel"
    assert db.stats()["jobs"] == 0  # no download was queued


def test_pending_link_only_goes_to_support():
    """Link-only message while pending: same draft + confirmation."""
    _reset()
    user_id = 222
    db.set_support_pending(user_id)
    bot = _FakeBot()
    update = _make_update(user_id, "https://x.com/some/status/123")
    asyncio.run(on_message(update, SimpleNamespace(bot=bot)))
    assert bot.sent == []
    assert db.get_support_draft(user_id) == "https://x.com/some/status/123"
    assert "https://x.com/some/status/123" in update.message.replies[-1]
    assert db.stats()["jobs"] == 0


def _draft_via_message(user_id, text, bot=None):
    """Pending user sends a message; returns the update (draft stored,
    confirmation shown, owner still untouched)."""
    db.set_support_pending(user_id)
    bot = bot if bot is not None else _FakeBot()
    update = _make_update(user_id, text)
    asyncio.run(on_message(update, SimpleNamespace(bot=bot)))
    assert bot.sent == []
    assert db.get_support_draft(user_id) == text
    return update, bot


def test_confirm_sends_to_owner():
    _reset()
    user_id = 111
    update, bot = _draft_via_message(user_id, "سلام، لینک خرابه https://youtu.be/dQw4w9WgXcQ")
    cb = _make_callback_update(user_id, "support:send", update.message)
    asyncio.run(on_support_confirm(cb, SimpleNamespace(bot=bot)))
    assert len(bot.sent) == 1, bot.sent
    chat_id, body = bot.sent[0]
    assert chat_id == OWNER_ID
    assert "https://youtu.be/dQw4w9WgXcQ" in body
    assert "👤 Ali (@ali) — 111" in body
    assert db.get_support_draft(user_id) is None
    assert not db.is_support_pending(user_id)
    assert db.lookup_support_user(777) == user_id
    assert cb.callback_query.answered
    assert t("fa", "support_sent") in cb.callback_query.edits
    assert t("fa", "support_sent") in update.message.replies
    assert update.message.markups[-1].keyboard == [[t("fa", "support_button"), t("fa", "donate_button")]]


def test_cancel_discards_draft():
    _reset()
    user_id = 111
    update, bot = _draft_via_message(user_id, "اشتباهی فرستادم")
    cb = _make_callback_update(user_id, "support:cancel", update.message)
    asyncio.run(on_support_confirm(cb, SimpleNamespace(bot=bot)))
    assert bot.sent == []
    assert db.get_support_draft(user_id) is None
    assert not db.is_support_pending(user_id)
    assert cb.callback_query.answered
    assert t("fa", "support_cancelled") in cb.callback_query.edits
    assert t("fa", "support_cancelled") in update.message.replies
    assert update.message.markups[-1].keyboard == [[t("fa", "support_button"), t("fa", "donate_button")]]


def test_confirm_without_draft_sends_nothing():
    _reset()
    bot = _FakeBot()
    msg = _FakeMessage("old confirmation")
    cb = _make_callback_update(111, "support:send", msg)
    asyncio.run(on_support_confirm(cb, SimpleNamespace(bot=bot)))
    assert bot.sent == []
    assert cb.callback_query.answered
    assert t("fa", "support_cancelled") in cb.callback_query.edits


def test_double_confirm_sends_once():
    _reset()
    user_id = 111
    update, bot = _draft_via_message(user_id, "یک پیام")
    cb1 = _make_callback_update(user_id, "support:send", update.message)
    asyncio.run(on_support_confirm(cb1, SimpleNamespace(bot=bot)))
    cb2 = _make_callback_update(user_id, "support:send", update.message)
    asyncio.run(on_support_confirm(cb2, SimpleNamespace(bot=bot)))
    assert len(bot.sent) == 1, bot.sent


def test_new_message_replaces_draft():
    _reset()
    user_id = 111
    bot = _FakeBot()
    u1 = _make_update(user_id, "متن اول اشتباه")
    db.set_support_pending(user_id)
    asyncio.run(on_message(u1, SimpleNamespace(bot=bot)))
    assert db.get_support_draft(user_id) == "متن اول اشتباه"
    u2 = _make_update(user_id, "متن دوم درست")
    asyncio.run(on_message(u2, SimpleNamespace(bot=bot)))
    assert db.get_support_draft(user_id) == "متن دوم درست"
    assert bot.sent == []
    assert "متن دوم درست" in u2.message.replies[-1]
    cb = _make_callback_update(user_id, "support:send", u2.message)
    asyncio.run(on_support_confirm(cb, SimpleNamespace(bot=bot)))
    assert len(bot.sent) == 1, bot.sent
    assert "متن دوم درست" in bot.sent[0][1]
    assert "متن اول اشتباه" not in bot.sent[0][1]


def test_support_button_clears_draft():
    _reset()
    user_id = 111
    db.set_support_pending(user_id)
    db.set_support_draft(user_id, "پیش‌نویس قدیمی")
    update = _make_update(user_id, t("fa", "support_button"))
    asyncio.run(on_message(update, SimpleNamespace(bot=SimpleNamespace())))
    assert db.get_support_draft(user_id) is None
    assert db.is_support_pending(user_id)
    assert t("fa", "support_prompt") in update.message.replies


def test_reply_keyboard_cancel_clears_draft():
    _reset()
    user_id = 111
    db.set_support_pending(user_id)
    db.set_support_draft(user_id, "پیش‌نویس")
    update = _make_update(user_id, t("fa", "support_cancel"))
    asyncio.run(on_message(update, SimpleNamespace(bot=SimpleNamespace())))
    assert db.get_support_draft(user_id) is None
    assert not db.is_support_pending(user_id)
    assert t("fa", "support_cancelled") in update.message.replies
    assert update.message.markups[-1].keyboard == [[t("fa", "support_button"), t("fa", "donate_button")]]
