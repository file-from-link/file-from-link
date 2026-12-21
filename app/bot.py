"""Mode A (default): the bot runs ON EC2 via long-polling. No Serverless needed.
Language flow: a new user first picks a language with inline glass buttons
(English / فارسی / Русский / العربية); the choice is stored and EVERY message
after that — welcome, quality picker, queue position, progress, delivery —
uses it. Change it anytime with /language."""
import asyncio, io, logging, re
import secrets
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, ReplyKeyboardRemove, InputFile, InlineQueryResultsButton
from telegram.ext import Application, CommandHandler, MessageHandler, CallbackQueryHandler, InlineQueryHandler, ContextTypes, filters, TypeHandler, ApplicationHandlerStop
import json as _json
from telegram.request import HTTPXRequest
import time as _time
from .config import BOT_TOKEN, OWNER_ID, PUBLIC_DIR, BOT_API_BASE_URL
from .utils import extract_urls, FORMAT_ORDER, ig_profile_username, is_ig_story, is_spotify, is_apple_music, classify_url
from .queue import enqueue, QueueFull, enqueue_broadcast
from . import db
from . import github as _github
from . import gplay as _gplay
from .i18n import LANGUAGES, t, fmt_label
from .donations import progress_line, build_caption, sponsor_block, active_sponsors, share_button
from .sender import send_file_id
from .position_updates import position_loop
from .downloader import probe_media
from .widget import encode_state, send_widget, update_widget
from .ig import fetch_profile_pic
logging.basicConfig(level=logging.INFO)
PENDING: dict[int, str] = {}
def _is_youtube(url: str) -> bool:
    return "youtube.com" in url or "youtu.be" in url
def _is_x(url: str) -> bool:
    return "x.com" in url or "twitter.com" in url
async def _enqueue_direct(q, chat_id, user_id, url, lang, fmt="best"):
    """Non-YouTube links skip the picker: straight to the download."""
    st = await _status_from_query(q, lang, url, "direct_start")
    try:
        jid, pos = enqueue(chat_id, user_id, url, fmt, st.message_id, lang, status_kind=st.kind)
        await st.set_queued(lang, pos, jid)
    except QueueFull:
        await st.set_text(lang, "queue_full")
async def _direct_message(u, url, lang, fmt="best"):
    st = await _status_reply(u.message, lang, url, "direct_start")
    try:
        jid, pos = enqueue(u.effective_chat.id, u.effective_user.id, url, fmt, st.message_id, lang, status_kind=st.kind)
        await st.set_queued(lang, pos, jid)
    except QueueFull:
        await st.set_text(lang, "queue_full")
class _Status:
    """A job's status display: a live widget in private chats, the plain
    text message everywhere else (or when the widget send fails).

    Created BEFORE enqueue (the widget with an "adding" state, or the
    text placeholder); ``set_queued`` then fills in the real position.
    ``kind`` is stored on the job row so the worker and the position
    loop update the same display."""
    def __init__(self, chat_id, message_id, kind, ptb_msg=None):
        self.chat_id = chat_id
        self.message_id = message_id
        self.kind = kind
        self._ptb_msg = ptb_msg
    async def set_queued(self, lang, pos, jid):
        text = t(lang, "queued", pos=pos, jid=jid)
        if self.kind == "widget":
            update_widget(self.chat_id, self.message_id, encode_state("queued", text))
        elif self._ptb_msg is not None:
            await self._ptb_msg.edit_text(text)
    async def set_text(self, lang, key, **kw):
        text = t(lang, key, **kw)
        if self.kind == "widget":
            update_widget(self.chat_id, self.message_id, encode_state("failed", text))
        elif self._ptb_msg is not None:
            await self._ptb_msg.edit_text(text)
async def _status_from_query(q, lang, url, placeholder="queued_adding"):
    """Status display for a callback flow, where the picker message is the
    current display. Private chat: send the widget and delete the picker
    on success. Otherwise (or on any failure): edit the picker to the
    placeholder text, exactly like before."""
    line = t(lang, placeholder)
    if q.message.chat.type == "private":
        mid = send_widget(q.message.chat_id, encode_state("adding", line), caption=url)
        if mid:
            try: await q.delete_message()
            except Exception: pass
            return _Status(q.message.chat_id, mid, "widget")
    msg = await q.edit_message_text(line)
    return _Status(q.message.chat_id, msg.message_id, "text", q.message)
async def _status_reply(msg, lang, url, placeholder="queued_adding"):
    """Status display as a new reply to ``msg``. Private chat: the widget
    as a reply to that message; otherwise the classic text reply."""
    line = t(lang, placeholder)
    if msg.chat.type == "private":
        mid = send_widget(msg.chat_id, encode_state("adding", line), caption=url, reply_to=msg.message_id)
        if mid:
            return _Status(msg.chat_id, mid, "widget")
    m = await msg.reply_text(line)
    return _Status(msg.chat_id, m.message_id, "text", m)
async def _send_profile_pic(u, username, lang):
    msg = await u.message.reply_text(t(lang, "fetching_pic"))
    try:
        pic = await asyncio.to_thread(fetch_profile_pic, username)
        await u.message.reply_document(document=InputFile(io.BytesIO(pic), filename=f"{username}.jpg"), caption=f"@{username}")
        await msg.delete()
    except Exception:
        await msg.edit_text(t(lang, "pic_failed"))

def lang_markup():
    items = list(LANGUAGES.items())
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=f"lang:{code}") for code, label in items[i:i + 2]]
         for i in range(0, len(items), 2)])
def quality_markup(lang, show_gif=False):
    rows = [[InlineKeyboardButton(fmt_label(lang, k), callback_data=f"dl:{k}")]
            for k in FORMAT_ORDER]
    if show_gif: rows.append([InlineKeyboardButton("🎞 GIF", callback_data="dl:gif")])
    return InlineKeyboardMarkup(rows)
def dynamic_markup(lang, qualities, show_gif=False):
    rows = []
    for q in qualities[:8]:
        label = f"📹 {q['height']}p" + (f" · ~{q['mb']:.0f} MB" if q.get("mb") else "")
        rows.append([InlineKeyboardButton(label, callback_data=f"dl:h{q['height']}")])
    for a in ("audiohq", "audio", "audiolow"):
        rows.append([InlineKeyboardButton(fmt_label(lang, a), callback_data=f"dl:{a}")])
    if show_gif: rows.append([InlineKeyboardButton("🎞 GIF", callback_data="dl:gif")])
    return InlineKeyboardMarkup(rows)
def photo_markup(lang, images):
    """Photo rows: one per real size the source offers (largest first).
    A source with a single size gets exactly one row — never the video
    qualities 720/1080."""
    rows = []
    for (w, h) in (images or [])[:4]:
        label = f"🖼 {w}×{h}" if w else f"🖼 {h}p"
        rows.append([InlineKeyboardButton(label, callback_data=f"dl:img{h}")])
    if not rows:
        rows.append([InlineKeyboardButton(t(lang, "photo_original"), callback_data="dl:photo")])
    return InlineKeyboardMarkup(rows)
def audio_markup(lang):
    """Audio rows: the mp3 tiers plus the original file, no video rows."""
    rows = [[InlineKeyboardButton(fmt_label(lang, a), callback_data=f"dl:{a}")]
            for a in ("audiohq", "audio", "audiolow")]
    rows.append([InlineKeyboardButton(t(lang, "fmt_audioorig"), callback_data="dl:audioorig")])
    return InlineKeyboardMarkup(rows)
async def probe_markup(lang, url):
    """Buttons from the media's REAL kind. Video gets heights (+ audio
    tiers); a photo gets its real sizes; audio gets the mp3 tiers +
    the original file; a direct file link gets no picker at all (the
    caller enqueues it directly). Unknown media keeps the static list."""
    try:
        media = await asyncio.wait_for(asyncio.to_thread(probe_media, url), timeout=25)
    except Exception:
        media = {"kind": "unknown", "heights": [], "images": [], "has_audio": False}
    kind = media.get("kind") or "unknown"
    if kind == "file":
        return None
    if kind == "photo":
        return photo_markup(lang, media.get("images") or [])
    if kind == "audio":
        return audio_markup(lang)
    if kind == "video" and media.get("heights"):
        return dynamic_markup(lang, media["heights"], _is_x(url))
    return quality_markup(lang, _is_x(url))
def lang_of(u: Update):
    return db.get_lang(u.effective_user.id)

# --- Support inbox (2026-11-27) -------------------------------------------
# Same design as FontStory: users message the owner through a persistent
# reply-keyboard button; the owner answers by replying to the forwarded
# message in the bot chat. Button labels depend on the user's language,
# so matching an incoming tap checks every language's variant (robust
# to a stale keyboard after a language change).
SUPPORT_BUTTONS = [t(lang, "support_button") for lang in LANGUAGES]
CANCEL_BUTTONS = [t(lang, "support_cancel") for lang in LANGUAGES]
DONATE_BUTTONS = [t(lang, "donate_button") for lang in LANGUAGES]
def main_keyboard(lang):
    """Persistent reply keyboard shown to users (never the owner)."""
    return ReplyKeyboardMarkup([[t(lang, "support_button"), t(lang, "donate_button")]], resize_keyboard=True, is_persistent=True)
def cancel_keyboard(lang):
    return ReplyKeyboardMarkup([[t(lang, "support_cancel")]], resize_keyboard=True, is_persistent=True)
def format_support_message(from_user, text):
    """The owner's copy: name, handle, numeric id, then the body. The
    id line is the fallback that lets the owner's reply find its way
    back even if the support_map row is gone."""
    name = from_user.first_name or "کاربر"
    handle = f" (@{from_user.username})" if getattr(from_user, "username", None) else ""
    body = (text or "")[:3800]
    return ("📩 پیام پشتیبانی\n\n"
            f"👤 {name}{handle} — {from_user.id}\n\n"
            f"{body}\n\n"
            "— برای پاسخ، روی همین پیام Reply بزن.")
def parse_user_id(text):
    """The sender's numeric id from the «👤 … — <id>» line, or None."""
    m = re.search(r"— (\d+)\n", text or "")
    return int(m.group(1)) if m else None

async def start(u: Update, c: ContextTypes.DEFAULT_TYPE):
    if c.args and c.args[0].startswith("s_"):
        # Share link (2026-12-18): the caption of every delivered file
        # carries one; opening it re-sends the same file by file_id.
        # The caption keeps the same share link, so sharing chains.
        row = db.lookup_share_link(c.args[0])
        known_lang = lang_of(u)
        lang = known_lang or (row or {}).get("lang") or "en"
        if row and row.get("file_id"):
            try:
                await asyncio.to_thread(
                    send_file_id, u.effective_chat.id, row["kind"], row["file_id"],
                    build_caption(row.get("title") or "", lang, share_token=c.args[0]),
                    parse_mode="HTML", reply_markup=share_button(lang, c.args[0]))
                if not known_lang and not _is_owner(u):
                    # First contact via a share link: register the new
                    # user (so broadcasts/stats include them) and send
                    # the welcome + main keyboard after the file.
                    db.set_lang(u.effective_user.id, lang)
                    await u.message.reply_text(t(lang, "welcome"),
                        reply_markup=main_keyboard(lang))
                return
            except Exception:
                logging.exception("share link send failed")
        orig = db.expired_share_url(c.args[0])
        if orig:
            await u.message.reply_text(t(lang, "share_expired", url=orig))
        else:
            await u.message.reply_text(t(lang, "share_not_found"))
        return
    if c.args:
        url = db.take_inline_token(c.args[0])
        if url:
            await on_message(u, c, url); return
        if len(c.args[0]) == 16 and all(ch in "0123456789abcdef" for ch in c.args[0]):
            # Consumed inline token: stay silent. The button only exists in
            # the live inline results panel, so a consumed token is always
            # a second tap on the same button (or a duplicate delivery of
            # the first tap) — and the first tap already produced the
            # picker/queue flow. Any message here is pure noise, and
            # silence also keeps a repeat tap from ever duplicating a job.
            return
    lang = lang_of(u)
    if not lang:
        await u.message.reply_text(t("en", "choose_language"), reply_markup=lang_markup())
    else:
        await u.message.reply_text(t(lang, "welcome"),
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(t(lang, "language_button"), callback_data="langmenu"),
                                                InlineKeyboardButton(t(lang, "settings_button"), callback_data="set:open")]]))
        if not _is_owner(u):
            await u.message.reply_text(t(lang, "support_hint"), reply_markup=main_keyboard(lang))
async def donate_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    lang = lang_of(u)
    await u.message.reply_text(t(lang or "fa", "donate_text"), reply_markup=main_keyboard(lang or "fa"), parse_mode="HTML")
BC_STATE: dict[int, dict] = {}
def _admin_markup(lang):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(t(lang, "btn_stats"), callback_data="adm:stats")],
        [InlineKeyboardButton(t(lang, "btn_broadcast"), callback_data="adm:bcast")]])
def _is_owner(u: Update) -> bool:
    return bool(OWNER_ID) and u.effective_user and u.effective_user.id == OWNER_ID
async def admin_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    if not _is_owner(u): return
    lang = lang_of(u) or "fa"
    ADMIN_STATE[u.effective_chat.id] = {"stage": "menu"}
    await u.message.reply_text(t(lang, "admin_panel"), reply_markup=_admin_kb(lang))
async def on_admin(u: Update, c: ContextTypes.DEFAULT_TYPE):
    q = u.callback_query; await q.answer()
    if not _is_owner(u): return
    lang = lang_of(u) or "fa"
    chat = u.effective_chat.id
    action = q.data.split(":", 1)[1]
    if action == "stats":
        await q.edit_message_text(await _admin_stats_text(lang), reply_markup=_admin_markup(lang))
    elif action == "menu":
        BC_STATE.pop(chat, None)
        await q.edit_message_text(t(lang, "admin_panel"), reply_markup=_admin_markup(lang))
    elif action == "bcast":
        BC_STATE[chat] = {"stage": "await_msg"}
        await q.edit_message_text(t(lang, "broadcast_prompt"),
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(t(lang, "btn_cancel"), callback_data="adm:cancel")]]))
    elif action.startswith("delsponsor:"):
        handle = action.split(":", 1)[1]
        sponsors = [s for s in _load_sponsors() if s.get("handle") != handle]
        db.set_kv("sponsors", _json.dumps(sponsors, ensure_ascii=False))
        await q.edit_message_text(f"✅ اسپانسر {handle} حذف شد.")
    elif action == "cancel":
        BC_STATE.pop(chat, None)
        await q.edit_message_text(t(lang, "cancelled"), reply_markup=_admin_markup(lang))
    elif action == "go":
        st = BC_STATE.pop(chat, None)
        if not st or "message_id" not in st:
            await q.edit_message_text(t(lang, "expired"), reply_markup=_admin_markup(lang)); return
        n = len(db.all_user_ids())
        msg = await q.edit_message_text(t(lang, "broadcast_started", n=n))
        enqueue_broadcast(chat, st["from_chat"], st["message_id"], msg.message_id, lang)
ADMIN_STATE: dict[int, dict] = {}
def _admin_kb(lang):
    return ReplyKeyboardMarkup([
        [t(lang, "btn_stats")],
        [t(lang, "btn_broadcast")],
        [t(lang, "btn_sponsors")],
        [t(lang, "btn_exit_admin")]], resize_keyboard=True)
def _admin_back_kb(lang):
    return ReplyKeyboardMarkup([[t(lang, "btn_back")]], resize_keyboard=True)
def _admin_confirm_kb(lang):
    return ReplyKeyboardMarkup([[t(lang, "btn_send_all")], [t(lang, "btn_back")]], resize_keyboard=True)
async def _admin_stats_text(lang):
    s = db.stats()
    total = 0
    try:
        for r, _dirs, files in __import__("os").walk(PUBLIC_DIR):
            for f in files:
                try: total += __import__("os").path.getsize(__import__("os").path.join(r, f))
                except OSError: pass
    except Exception:
        pass
    storage = f"{total/1073741824:.1f} GB" if total >= 1073741824 else f"{total//1048576} MB"
    return t(lang, "stats", storage=storage, **s)
async def _admin_keyboard(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """Group -1: the ONLY group -1 handler (2026-10-27 bug: two group -1
    handlers meant the first one's filters matched every non-command
    message, so this one never ran and admin button taps fell through
    to on_message's no_url reply). It serves both admin flows:
    (a) the legacy inline broadcast capture (BC_STATE), and
    (b) the reply-keyboard admin panel (ADMIN_STATE).
    Only active while the owner is inside an admin flow; any other
    message falls through to the normal handlers, so the owner can
    still use the bot while the keyboard is up. Back buttons abandon
    the current step and return to the admin menu; Exit removes the
    keyboard entirely. The old inline admin callbacks above keep
    working for messages sent before this change."""
    if not _is_owner(u) or not u.effective_message: return
    chat = u.effective_chat.id
    lang = lang_of(u) or "fa"
    text = u.effective_message.text or ""
    # (a) Legacy inline broadcast capture.
    bcs = BC_STATE.get(chat)
    if bcs and bcs.get("stage") == "await_msg":
        BC_STATE[chat] = {"stage": "await_confirm", "from_chat": chat, "message_id": u.effective_message.message_id}
        n = len(db.all_user_ids())
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton(t(lang, "btn_send_all"), callback_data="adm:go"),
            InlineKeyboardButton(t(lang, "btn_cancel"), callback_data="adm:cancel")]])
        await u.effective_message.reply_text(t(lang, "broadcast_confirm", n=n), reply_markup=markup)
        raise ApplicationHandlerStop
    # (b) Reply-keyboard panel. If the keyboard outlived a bot restart
    # (keyboards persist client-side, ADMIN_STATE does not), an admin
    # button tap re-enters the menu instead of falling through.
    st = ADMIN_STATE.get(chat)
    if not st:
        if text in (t(lang, "btn_stats"), t(lang, "btn_broadcast"), t(lang, "btn_sponsors"), t(lang, "btn_exit_admin")):
            ADMIN_STATE[chat] = {"stage": "menu"}
            st = ADMIN_STATE[chat]
        else:
            return
    stage = st.get("stage")
    if stage == "menu":
        if text == t(lang, "btn_stats"):
            await u.effective_message.reply_text(await _admin_stats_text(lang), reply_markup=_admin_kb(lang))
            raise ApplicationHandlerStop
        if text == t(lang, "btn_broadcast"):
            ADMIN_STATE[chat] = {"stage": "await_msg"}
            await u.effective_message.reply_text(t(lang, "broadcast_prompt"), reply_markup=_admin_back_kb(lang))
            raise ApplicationHandlerStop
        if text == t(lang, "btn_sponsors"):
            block = sponsor_block(lang)
            if block:
                rows = [[InlineKeyboardButton(f"🗑 حذف {s['handle']}",
                          callback_data=f"adm:delsponsor:{s['handle']}")]
                        for s in active_sponsors()]
                await u.effective_message.reply_text(block, parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(rows) if rows else None)
            ADMIN_STATE[chat] = {"stage": "sponsor_name"}
            await u.effective_message.reply_text(
                "اسم کانال اسپانسر رو بفرست:", reply_markup=_admin_back_kb(lang))
            raise ApplicationHandlerStop
        if text == t(lang, "btn_exit_admin"):
            ADMIN_STATE.pop(chat, None)
            await u.effective_message.reply_text(t(lang, "admin_exited"), reply_markup=ReplyKeyboardRemove())
            raise ApplicationHandlerStop
        return
    if stage == "await_msg":
        if text == t(lang, "btn_back"):
            ADMIN_STATE[chat] = {"stage": "menu"}
            await u.effective_message.reply_text(t(lang, "admin_panel"), reply_markup=_admin_kb(lang))
            raise ApplicationHandlerStop
        ADMIN_STATE[chat] = {"stage": "await_confirm", "from_chat": chat, "message_id": u.effective_message.message_id}
        n = len(db.all_user_ids())
        await u.effective_message.reply_text(t(lang, "broadcast_confirm", n=n), reply_markup=_admin_confirm_kb(lang))
        raise ApplicationHandlerStop
    if stage == "await_confirm":
        if text == t(lang, "btn_send_all"):
            st = ADMIN_STATE.pop(chat, None)
            if not st or "message_id" not in st:
                ADMIN_STATE[chat] = {"stage": "menu"}
                await u.effective_message.reply_text(t(lang, "expired"), reply_markup=_admin_kb(lang))
                raise ApplicationHandlerStop
            n = len(db.all_user_ids())
            msg = await u.effective_message.reply_text(t(lang, "broadcast_started", n=n), reply_markup=_admin_kb(lang))
            ADMIN_STATE[chat] = {"stage": "menu"}
            enqueue_broadcast(chat, st["from_chat"], st["message_id"], msg.message_id, lang)
            raise ApplicationHandlerStop
        if text == t(lang, "btn_back"):
            ADMIN_STATE[chat] = {"stage": "menu"}
            await u.effective_message.reply_text(t(lang, "admin_panel"), reply_markup=_admin_kb(lang))
            raise ApplicationHandlerStop
        await u.effective_message.reply_text(t(lang, "broadcast_confirm", n=len(db.all_user_ids())), reply_markup=_admin_confirm_kb(lang))
        raise ApplicationHandlerStop
    if stage and stage.startswith("sponsor_"):
        if text == t(lang, "btn_back"):
            ADMIN_STATE[chat] = {"stage": "menu"}
            await u.effective_message.reply_text(t(lang, "admin_panel"), reply_markup=_admin_kb(lang))
            raise ApplicationHandlerStop
        data = st.get("data") or {}
        if stage == "sponsor_name":
            if not text.strip():
                await u.effective_message.reply_text("اسم کانال رو بفرست:", reply_markup=_admin_back_kb(lang))
                raise ApplicationHandlerStop
            data["name"] = text.strip()[:60]
            ADMIN_STATE[chat] = {"stage": "sponsor_tagline", "data": data}
            await u.effective_message.reply_text("توضیحات (پیام سفارشی) رو بفرست:", reply_markup=_admin_back_kb(lang))
            raise ApplicationHandlerStop
        if stage == "sponsor_tagline":
            data["tagline"] = text.strip()[:120]
            ADMIN_STATE[chat] = {"stage": "sponsor_handle", "data": data}
            await u.effective_message.reply_text("آیدی کانال یا لینک رو بفرست (مثل @barnamenevisichannel یا https://t.me/...):", reply_markup=_admin_back_kb(lang))
            raise ApplicationHandlerStop
        if stage == "sponsor_handle":
            handle = text.strip()
            if " " in handle or not handle.startswith(("@", "http://", "https://")):
                await u.effective_message.reply_text("آیدی باید با @ شروع بشه یا لینک کامل باشه (https://...) و فاصله نداشته باشه. دوباره بفرست:", reply_markup=_admin_back_kb(lang))
                raise ApplicationHandlerStop
            data["handle"] = handle
            ADMIN_STATE[chat] = {"stage": "sponsor_days", "data": data}
            await u.effective_message.reply_text("زمان به روز رو بفرست (مثلاً 30):", reply_markup=_admin_back_kb(lang))
            raise ApplicationHandlerStop
        if stage == "sponsor_days":
            try:
                days = int(text.strip().replace(",", ""))
                if days <= 0: raise ValueError
            except ValueError:
                await u.effective_message.reply_text("فقط عدد روز رو بفرست (مثلاً 30):", reply_markup=_admin_back_kb(lang))
                raise ApplicationHandlerStop
            sponsors = [s for s in _load_sponsors() if s.get("handle") != data["handle"]]
            sponsors.append({"name": data["name"], "tagline": data.get("tagline", ""),
                             "handle": data["handle"],
                             "until": _time.time() + days * 86400})
            db.set_kv("sponsors", _json.dumps(sponsors, ensure_ascii=False))
            ADMIN_STATE[chat] = {"stage": "menu"}
            await u.effective_message.reply_text(f"✅ اسپانسر برای {days} روز فعال شد:", reply_markup=_admin_kb(lang))
            block = sponsor_block(lang)
            if block:
                await u.effective_message.reply_text(block, parse_mode="HTML", reply_markup=_admin_kb(lang))
            raise ApplicationHandlerStop
async def stats_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    if not OWNER_ID or u.effective_user.id != OWNER_ID:
        return  # owner-only: silent for everyone else
    s = db.stats()
    total = 0
    try:
        for r, _dirs, files in __import__("os").walk(PUBLIC_DIR):
            for f in files:
                try: total += __import__("os").path.getsize(__import__("os").path.join(r, f))
                except OSError: pass
    except Exception:
        pass
    storage = f"{total/1073741824:.1f} GB" if total >= 1073741824 else f"{total//1048576} MB"
    await u.message.reply_text(t(lang_of(u) or "fa", "stats", storage=storage, **s))
async def setprogress_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """Owner-only: set the collective-funding progress shown in every
    delivered file's caption. /setprogress <raised> <goal> (Toman),
    or /setprogress off to hide the line."""
    if not _is_owner(u): return
    lang = lang_of(u) or "fa"
    args = [a.replace(",", "").replace("٬", "") for a in (c.args or [])]
    if args == ["off"]:
        db.delete_kv("support_raised"); db.delete_kv("support_goal")
        await u.message.reply_text("✅ خط پیشرفت از کپشن‌ها حذف شد.")
        return
    try:
        raised, goal = int(args[0]), int(args[1])
        if raised < 0 or goal <= 0: raise ValueError
    except (IndexError, ValueError):
        await u.message.reply_text("استفاده: /setprogress <جمع‌شده> <هدف> (تومان) یا /setprogress off")
        return
    db.set_kv("support_raised", raised); db.set_kv("support_goal", goal)
    await u.message.reply_text("✅ " + (progress_line(lang) or ""))
def _load_sponsors():
    try:
        items = _json.loads(db.get_kv("sponsors") or "[]")
    except (TypeError, ValueError):
        items = []
    return [s for s in items if isinstance(s, dict)]

async def addsponsor_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """Owner-only: /addsponsor <days> @handle <name> | <tagline>.
    Sponsor shows in every caption + under failure messages until
    <days> pass, then hides itself."""
    if not _is_owner(u): return
    raw = (u.message.text or "").split(None, 1)
    parts = raw[1].split("|") if len(raw) > 1 else []
    try:
        head = parts[0].split()
        days = int(head[0]); handle = head[1]; name = " ".join(head[2:]).strip()
        tagline = parts[1].strip() if len(parts) > 1 else ""
        if days <= 0 or not handle.startswith("@") or not name: raise ValueError
    except (IndexError, ValueError):
        await u.message.reply_text("استفاده: /addsponsor <روز> @آیدی <اسم> | <پیام سفارشی>")
        return
    sponsors = [s for s in _load_sponsors() if s.get("handle") != handle]
    sponsors.append({"name": name[:60], "tagline": tagline[:120],
                     "handle": handle, "until": _time.time() + days * 86400})
    db.set_kv("sponsors", _json.dumps(sponsors, ensure_ascii=False))
    await u.message.reply_text(f"✅ اسپانسر برای {days} روز فعال شد:", parse_mode=None)
    block = sponsor_block("fa")
    if block:
        await u.message.reply_text(block, parse_mode="HTML")

async def delsponsor_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """Owner-only: /delsponsor @handle"""
    if not _is_owner(u): return
    handle = (c.args or [""])[0]
    sponsors = [s for s in _load_sponsors() if s.get("handle") != handle]
    db.set_kv("sponsors", _json.dumps(sponsors, ensure_ascii=False))
    await u.message.reply_text("✅ حذف شد." if handle else "استفاده: /delsponsor @آیدی")

async def sponsors_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """Owner-only: list active sponsors as users see them."""
    if not _is_owner(u): return
    block = sponsor_block("fa")
    if not block:
        await u.message.reply_text("اسپانسر فعالی نیست.")
        return
    await u.message.reply_text(block, parse_mode="HTML")

async def language_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    lang = lang_of(u) or "en"
    await u.message.reply_text(t(lang, "choose_language"), reply_markup=lang_markup())
SETTINGS_CHOICES = ("best", "720", "480", "audio")
def _settings_markup(lang):
    rows = [[InlineKeyboardButton(fmt_label(lang, k), callback_data=f"set:{k}") for k in ("best", "720")],
            [InlineKeyboardButton(fmt_label(lang, k), callback_data=f"set:{k}") for k in ("480", "audio")],
            [InlineKeyboardButton(t(lang, "settings_clear"), callback_data="set:clear")]]
    return InlineKeyboardMarkup(rows)
def _settings_text(lang, current):
    if current:
        return t(lang, "settings_title") + "\n" + t(lang, "settings_current", fmt=fmt_label(lang, current))
    return t(lang, "settings_title") + "\n" + t(lang, "settings_none")
async def settings_cmd(u: Update, c: ContextTypes.DEFAULT_TYPE):
    lang = lang_of(u) or "en"
    await u.message.reply_text(_settings_text(lang, db.get_default_fmt(u.effective_user.id)), reply_markup=_settings_markup(lang))
async def on_settings(u: Update, c: ContextTypes.DEFAULT_TYPE):
    q = u.callback_query; await q.answer()
    lang = lang_of(u) or "en"
    action = q.data.split(":", 1)[1]
    if action == "open":
        await q.edit_message_text(_settings_text(lang, db.get_default_fmt(u.effective_user.id)), reply_markup=_settings_markup(lang))
    elif action == "clear":
        db.set_default_fmt(u.effective_user.id, None)
        await q.edit_message_text(t(lang, "settings_cleared"))
    else:
        if action not in SETTINGS_CHOICES: action = "best"
        db.set_default_fmt(u.effective_user.id, action)
        await q.edit_message_text(t(lang, "settings_saved", fmt=fmt_label(lang, action)))
async def on_lang_menu(u: Update, c: ContextTypes.DEFAULT_TYPE):
    q = u.callback_query; await q.answer()
    lang = lang_of(u) or "en"
    await q.edit_message_text(t(lang, "choose_language"), reply_markup=lang_markup())
async def on_lang_pick(u: Update, c: ContextTypes.DEFAULT_TYPE):
    q = u.callback_query; await q.answer()
    lang = q.data.split(":", 1)[1]
    if lang not in LANGUAGES: lang = "en"
    db.set_lang(u.effective_user.id, lang)
    url = PENDING.pop(u.effective_chat.id, None)
    if url and _github.is_github(url):
        kind = _github.parse_github_url(url).get("kind")
        if kind in ("asset", "archive", "raw", "blob"):
            await _enqueue_direct(q, u.effective_chat.id, u.effective_user.id, url, lang, "ghfile"); return
        if kind in ("repo", "releases", "release"):
            await q.edit_message_text(t(lang, "probing"))
            if kind == "release":
                parsed = _github.parse_github_url(url)
                await _github_show_assets(q.edit_message_text, u.effective_chat.id, parsed["owner"], parsed["repo"], parsed["tag"], lang)
            else:
                await _github_show_releases(q.edit_message_text, u.effective_chat.id, url, lang)
            return
    if url and _gplay.is_play_store(url):
        if _gplay.extract_package(url):
            await _enqueue_direct(q, u.effective_chat.id, u.effective_user.id, url, lang, "gplay"); return
        await q.edit_message_text(t(lang, "gplay_not_found")); return
    if url and classify_url(url) == "file":
        await _enqueue_direct(q, u.effective_chat.id, u.effective_user.id, url, lang, "best"); return
    if url and not is_spotify(url) and not is_apple_music(url) and not ig_profile_username(url) and not is_ig_story(url):
        default_fmt = db.get_default_fmt(u.effective_user.id)
        if default_fmt:
            st = await _status_from_query(q, lang, url)
            try:
                jid, pos = enqueue(u.effective_chat.id, u.effective_user.id, url, default_fmt, st.message_id, lang, status_kind=st.kind)
                await st.set_queued(lang, pos, jid)
            except QueueFull:
                await st.set_text(lang, "queue_full")
        else:
            PENDING[u.effective_chat.id] = url
            await q.edit_message_text(t(lang, "probing"))
            markup = await probe_markup(lang, url)
            if markup is None:
                await _enqueue_direct(q, u.effective_chat.id, u.effective_user.id, url, lang, "best"); return
            await q.edit_message_text(t(lang, "quality_question", url=url), reply_markup=markup)
    elif url:
        username = ig_profile_username(url)
        if username:
            await q.edit_message_text(t(lang, "fetching_pic"))
            try:
                pic = await asyncio.to_thread(fetch_profile_pic, username)
                await c.bot.send_document(u.effective_chat.id, document=InputFile(io.BytesIO(pic), filename=f"{username}.jpg"), caption=f"@{username}")
                await q.edit_message_text(t(lang, "language_set"))
            except Exception:
                await q.edit_message_text(t(lang, "pic_failed"))
        elif is_spotify(url) or is_apple_music(url):
            await _enqueue_direct(q, u.effective_chat.id, u.effective_user.id, url, lang, "audio")
        else:
            await _enqueue_direct(q, u.effective_chat.id, u.effective_user.id, url, lang)
    else:
        await q.edit_message_text(t(lang, "language_set") + "\n\n" + t(lang, "welcome"))
        if not _is_owner(u):
            await c.bot.send_message(u.effective_chat.id, t(lang, "support_hint"), reply_markup=main_keyboard(lang))
GH_STATE: dict[int, dict] = {}
def _gh_error_key(e) -> str:
    msg = str(e).lower()
    if "not found" in msg: return "gh_not_found"
    if "rate" in msg: return "gh_rate_limited"
    return "failed_generic"
async def _github_show_releases(send, chat_id, url, lang):
    """Releases picker for a repo / releases URL. `send` is a bound
    reply_text / edit_message_text."""
    parsed = _github.parse_github_url(url)
    try:
        releases = await asyncio.to_thread(_github.list_releases, parsed["owner"], parsed["repo"])
    except _github.GitHubError as e:
        await send(t(lang, _gh_error_key(e))); return
    if not releases:
        await send(t(lang, "gh_no_releases")); return
    GH_STATE[chat_id] = {"owner": parsed["owner"], "repo": parsed["repo"], "releases": releases}
    rows = []
    for i, rel in enumerate(releases[:10]):
        tag = rel["tag"]
        label = f"⭐ {tag} · {t(lang, 'gh_latest')}" if i == 0 else f"📦 {tag}"
        rows.append([InlineKeyboardButton(label, callback_data=f"gh:rel:{i}")])
    await send(t(lang, "gh_releases", repo=f"{parsed['owner']}/{parsed['repo']}"),
               reply_markup=InlineKeyboardMarkup(rows))
async def _github_show_assets(send, chat_id, owner, repo, tag, lang):
    """Asset picker for one release."""
    try:
        rel = await asyncio.to_thread(_github.get_release, owner, repo, tag)
    except _github.GitHubError as e:
        await send(t(lang, _gh_error_key(e))); return
    assets = rel.get("assets") or []
    if not assets:
        await send(t(lang, "gh_no_assets")); return
    GH_STATE[chat_id] = {"owner": owner, "repo": repo, "tag": tag, "assets": assets}
    rows = []
    for i, a in enumerate(assets):
        label = f"📦 {a['name']}"
        if a.get("size"): label += f" · {a['size'] // 1048576} MB"
        rows.append([InlineKeyboardButton(label, callback_data=f"gh:asset:{i}")])
    await send(t(lang, "gh_assets", tag=tag), reply_markup=InlineKeyboardMarkup(rows))
async def on_gh_release(u: Update, c: ContextTypes.DEFAULT_TYPE):
    q = u.callback_query; await q.answer()
    lang = lang_of(u) or "en"
    st = GH_STATE.get(u.effective_chat.id)
    if not st or "releases" not in st:
        await q.edit_message_text(t(lang, "expired")); return
    try: idx = int(q.data.split(":", 2)[2])
    except Exception:
        await q.edit_message_text(t(lang, "expired")); return
    if idx < 0 or idx >= len(st["releases"]):
        await q.edit_message_text(t(lang, "expired")); return
    rel = st["releases"][idx]
    await _github_show_assets(q.edit_message_text, u.effective_chat.id,
                              st["owner"], st["repo"], rel["tag"], lang)
async def on_gh_asset(u: Update, c: ContextTypes.DEFAULT_TYPE):
    q = u.callback_query; await q.answer()
    lang = lang_of(u) or "en"
    st = GH_STATE.pop(u.effective_chat.id, None)
    if not st or "assets" not in st:
        await q.edit_message_text(t(lang, "expired")); return
    try: idx = int(q.data.split(":", 2)[2])
    except Exception:
        await q.edit_message_text(t(lang, "expired")); return
    if idx < 0 or idx >= len(st["assets"]):
        await q.edit_message_text(t(lang, "expired")); return
    asset = st["assets"][idx]
    st = await _status_from_query(q, lang, asset["url"])
    try:
        jid, pos = enqueue(u.effective_chat.id, u.effective_user.id, asset["url"], "ghfile", st.message_id, lang, status_kind=st.kind)
        await st.set_queued(lang, pos, jid)
    except QueueFull:
        await st.set_text(lang, "queue_full")
async def on_message(u: Update, c: ContextTypes.DEFAULT_TYPE, _url=None):
    text = u.message.text or ""
    lang = lang_of(u)
    urls = [_url] if _url else extract_urls(text)
    # --- Support inbox ---------------------------------------------------
    # (a) Owner reply to a forwarded support message: the reply text is
    # delivered to the original user, prefixed in THEIR language. The
    # map lookup runs first; the numeric id in the message text is the
    # fallback when the map row is gone. No target found: fall through
    # to the normal flow. (Group -1 _admin_keyboard runs before this
    # handler and consumes owner messages while a broadcast/admin
    # capture is active, so a capture in progress wins.)
    if _is_owner(u) and u.message.reply_to_message:
        target = db.lookup_support_user(u.message.reply_to_message.message_id)
        if target is None:
            target = parse_user_id(u.message.reply_to_message.text or "")
        if target is not None and text:
            target_lang = db.get_lang(target) or "fa"
            await c.bot.send_message(target, t(target_lang, "support_reply_prefix") + "\n\n" + text)
            return
    # (b) Support button tap: mark pending, ask for the message. A
    # tap while a draft awaits starts over (the old draft is dropped).
    if text in SUPPORT_BUTTONS:
        db.clear_support_draft(u.effective_user.id)
        db.set_support_pending(u.effective_user.id)
        await u.message.reply_text(t(lang or "fa", "support_prompt"), reply_markup=cancel_keyboard(lang or "fa"))
        return
    # (b2) Donate button tap: show the donation addresses (tap an
    # address to copy it). No state change — the user just reads.
    # Placed before the pending-support capture below so the tap is
    # never swallowed as a support draft.
    if text in DONATE_BUTTONS:
        await u.message.reply_text(t(lang or "fa", "donate_text"), reply_markup=main_keyboard(lang or "fa"), parse_mode="HTML")
        return
    # (c) Cancel tap while pending: drop the draft, back to the main
    # keyboard. A stray cancel tap with nothing pending is ignored.
    if text in CANCEL_BUTTONS and db.is_support_pending(u.effective_user.id):
        db.clear_support_draft(u.effective_user.id)
        db.clear_support_pending(u.effective_user.id)
        await u.message.reply_text(t(lang or "fa", "support_cancelled"), reply_markup=main_keyboard(lang or "fa"))
        return
    # (d) Pending capture: the next text message is stored as a draft
    # and shown back for confirmation — it is NOT forwarded yet.
    # (2026-11-29: an accidental tap plus a stray link used to reach
    # the owner immediately; now nothing reaches the owner without an
    # explicit confirm.) Pending stays set while the draft awaits, so
    # another message simply replaces the draft with a fresh
    # confirmation. The cancel reply-keyboard stays active meanwhile.
    if db.is_support_pending(u.effective_user.id):
        db.set_support_draft(u.effective_user.id, text)
        preview = text if len(text) <= 1000 else text[:1000] + "…"
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton(t(lang or "fa", "support_confirm_send"), callback_data="support:send"),
            InlineKeyboardButton(t(lang or "fa", "support_cancel"), callback_data="support:cancel")]])
        await u.message.reply_text(t(lang or "fa", "support_confirm", text=preview), reply_markup=markup)
        return
    if not urls:
        await u.message.reply_text(t(lang or "en", "no_url")); return
    url = urls[0]
    if not lang:
        PENDING[u.effective_chat.id] = url
        await u.message.reply_text(t("en", "choose_language"), reply_markup=lang_markup()); return
    username = ig_profile_username(url)
    if username:
        await _send_profile_pic(u, username, lang); return
    if is_spotify(url) or is_apple_music(url):
        await _direct_message(u, url, lang, "audio"); return
    if is_ig_story(url):
        await _direct_message(u, url, lang); return
    if _github.is_github(url):
        kind = _github.parse_github_url(url).get("kind")
        if kind in ("asset", "archive", "raw", "blob"):
            await _direct_message(u, url, lang, "ghfile"); return
        if kind in ("repo", "releases", "release"):
            msg = await u.message.reply_text(t(lang, "probing"))
            if kind == "release":
                parsed = _github.parse_github_url(url)
                await _github_show_assets(msg.edit_text, u.effective_chat.id, parsed["owner"], parsed["repo"], parsed["tag"], lang)
            else:
                await _github_show_releases(msg.edit_text, u.effective_chat.id, url, lang)
            return
    if _gplay.is_play_store(url):
        if _gplay.extract_package(url):
            await _direct_message(u, url, lang, "gplay"); return
        await u.message.reply_text(t(lang, "gplay_not_found")); return
    if classify_url(url) == "file":
        await _direct_message(u, url, lang, "best"); return
    default_fmt = db.get_default_fmt(u.effective_user.id)
    if default_fmt:
        st = await _status_reply(u.message, lang, url)
        try:
            jid, pos = enqueue(u.effective_chat.id, u.effective_user.id, url, default_fmt, st.message_id, lang, status_kind=st.kind)
            await st.set_queued(lang, pos, jid)
        except QueueFull:
            await st.set_text(lang, "queue_full")
        return
    PENDING[u.effective_chat.id] = url
    msg = await u.message.reply_text(t(lang, "probing"))
    markup = await probe_markup(lang, url)
    if markup is None:
        await _direct_message(u, url, lang, "best"); return
    await msg.edit_text(t(lang, "quality_question", url=url), reply_markup=markup)
async def on_support_confirm(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """Confirm / cancel a pending support draft (inline buttons on the
    confirmation message). Confirm forwards the FULL draft text to the
    owner exactly once; cancel discards it. Every edit/reply is
    guarded so a stale message never crashes the handler or blocks
    the state cleanup."""
    q = u.callback_query
    try: await q.answer()
    except Exception: pass
    user = q.from_user or u.effective_user
    lang = lang_of(u) or "fa"
    action = (q.data or "").split(":", 1)[1] if ":" in (q.data or "") else ""
    if action == "send":
        draft = db.get_support_draft(user.id)
        if draft is None:
            # Restart, already handled, or double-tap: nothing to
            # forward (never forward twice).
            try: await q.edit_message_text(t(lang, "support_cancelled"))
            except Exception: pass
            return
        sent = None
        try:
            sent = await c.bot.send_message(OWNER_ID, format_support_message(user, draft))
        except Exception:
            sent = None
        db.clear_support_draft(user.id)
        db.clear_support_pending(user.id)
        if sent is None:
            try: await q.edit_message_text(t(lang, "failed_generic"))
            except Exception: pass
            try: await q.message.reply_text(t(lang, "failed_generic"), reply_markup=main_keyboard(lang))
            except Exception: pass
        else:
            db.map_support_message(sent.message_id, user.id)
            try: await q.edit_message_text(t(lang, "support_sent"))
            except Exception: pass
            try: await q.message.reply_text(t(lang, "support_sent"), reply_markup=main_keyboard(lang))
            except Exception: pass
    elif action == "cancel":
        db.clear_support_draft(user.id)
        db.clear_support_pending(user.id)
        try: await q.edit_message_text(t(lang, "support_cancelled"))
        except Exception: pass
        try: await q.message.reply_text(t(lang, "support_cancelled"), reply_markup=main_keyboard(lang))
        except Exception: pass
async def on_pick(u: Update, c: ContextTypes.DEFAULT_TYPE):
    q = u.callback_query; await q.answer()
    lang = lang_of(u) or "en"
    url = PENDING.pop(u.effective_chat.id, None)
    if not url: await q.edit_message_text(t(lang, "expired")); return
    fmt = q.data.split(":", 1)[1]
    st = await _status_from_query(q, lang, url)
    try:
        jid, pos = enqueue(u.effective_chat.id, u.effective_user.id, url, fmt, st.message_id, lang, status_kind=st.kind)
        await st.set_queued(lang, pos, jid)
    except QueueFull:
        await st.set_text(lang, "queue_full")
async def on_inline_query(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """Inline funnel: answer fast with a button that opens the bot, never a
    download. Telegram only waits seconds for an inline answer and a
    download takes minutes (longer with a queue), so the button carries
    a one-hour token for the link; /start redeems it into the normal
    flow. Empty results + button = nothing junk posted in the
    chat the query came from. Language: the user's stored language, else
    their Telegram language code, else English. PTB 22 replaced the old
    switch_pm_text/switch_pm_parameter with InlineQueryResultsButton."""
    q = u.inline_query
    lang = db.get_lang(q.from_user.id)
    if not lang:
        code = (q.from_user.language_code or "en")[:2]
        lang = code if code in LANGUAGES else "en"
    urls = extract_urls(q.query or "")
    if urls:
        token = secrets.token_hex(8)
        db.save_inline_token(token, urls[0])
        await q.answer([], button=InlineQueryResultsButton(text=t(lang, "inline_download"), start_parameter=token), cache_time=0)
    else:
        await q.answer([], button=InlineQueryResultsButton(text=t(lang, "inline_open"), start_parameter="inline"), cache_time=0)
async def on_togif(u: Update, c: ContextTypes.DEFAULT_TYPE):
    """Done-message 'Convert to GIF': re-queue the same URL as a real-.gif
    job. The done message keeps its settings/language buttons; only the
    convert button is removed so a double-tap cannot double-queue."""
    q = u.callback_query
    lang = lang_of(u) or "en"
    job_id = q.data.split(":", 1)[1]
    job = db.get_job(job_id)
    if not job or job.get("user_id") != u.effective_user.id:
        await q.answer(t(lang, "failed_generic")); return
    await q.answer()
    try:
        await q.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(t(lang, "settings_button"), callback_data="set:open"), InlineKeyboardButton(t(lang, "language_button"), callback_data="langmenu")]]))
    except Exception:
        pass
    st = await _status_reply(q.message, lang, job["url"])
    try:
        jid, pos = enqueue(u.effective_chat.id, u.effective_user.id, job["url"], "togif", st.message_id, lang, status_kind=st.kind)
        await st.set_queued(lang, pos, jid)
    except QueueFull:
        await st.set_text(lang, "queue_full")
DEBUG_LOG = "/data/updates.log"
def _dbg(rec):
    try:
        with open(DEBUG_LOG, "a") as f: f.write(_json.dumps(rec) + "\n")
    except Exception:
        pass
async def _error_handler(u, c):
    _dbg({"kind": "error", "err": str(c.error)[:300]})
HEARTBEAT_PATH = "/data/bot_heartbeat"
async def _heartbeat_loop():
    """Touch a heartbeat file every 60s so the host watchdog can tell a
    live event loop from a dead one."""
    while True:
        try:
            with open(HEARTBEAT_PATH, "w") as f: f.write(str(int(_time.time())))
        except Exception:
            pass
        await asyncio.sleep(60)
async def _post_init(app):
    asyncio.create_task(_heartbeat_loop())
    asyncio.create_task(position_loop(app.bot))
def main():
    # Hardened polling: the 2026-10-22 stall was a silently hung long-poll
    # (container Up, zero errors, no updates for 40+ min). Explicit HTTP
    # timeouts make a half-open connection RAISE instead of hanging, and
    # bootstrap_retries=-1 makes the updater retry forever on its own.
    # Local Bot API server: route PTB through it too (polling + messages)
    # and give writes room for large sends; unset = cloud defaults.
    write_timeout = 1800 if BOT_API_BASE_URL else 30
    req = HTTPXRequest(connect_timeout=10, read_timeout=30, write_timeout=write_timeout, pool_timeout=10)
    gu_req = HTTPXRequest(connect_timeout=10, read_timeout=45, write_timeout=30, pool_timeout=10)
    # concurrent_updates is THE fix for the promo-day freezes: PTB processes
    # updates SEQUENTIALLY by default, so one user's 30-90s quality probe
    # queued every other user's reply behind it (~1 min freeze, then a burst).
    # With concurrency on, each update runs in its own task and the ack goes
    # out immediately; heavy work stays in the workers regardless.
    builder = Application.builder().token(BOT_TOKEN).concurrent_updates(True).request(req)
    if BOT_API_BASE_URL:
        base_file = (BOT_API_BASE_URL[:-len("/bot")] + "/file/bot" if BOT_API_BASE_URL.endswith("/bot")
                     else BOT_API_BASE_URL + "/file/bot")
        builder = builder.base_url(BOT_API_BASE_URL).base_file_url(base_file)
    app = builder.get_updates_request(gu_req).post_init(_post_init).build()
    app.add_error_handler(_error_handler)
    app.add_handler(CommandHandler("start", start)); app.add_handler(CommandHandler("help", start))
    app.add_handler(CommandHandler("donate", donate_cmd))
    app.add_handler(CommandHandler("language", language_cmd))
    app.add_handler(CommandHandler("settings", settings_cmd))
    app.add_handler(CallbackQueryHandler(on_settings, pattern=r"^set:"))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_handler(CommandHandler("setprogress", setprogress_cmd))
    app.add_handler(CommandHandler("addsponsor", addsponsor_cmd))
    app.add_handler(CommandHandler("delsponsor", delsponsor_cmd))
    app.add_handler(CommandHandler("sponsors", sponsors_cmd))
    app.add_handler(CallbackQueryHandler(on_admin, pattern=r"^adm:"))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, _admin_keyboard), group=-1)
    app.add_handler(CallbackQueryHandler(on_lang_pick, pattern=r"^lang:"))
    app.add_handler(CallbackQueryHandler(on_lang_menu, pattern=r"^langmenu$"))
    app.add_handler(CallbackQueryHandler(on_pick, pattern=r"^dl:"))
    app.add_handler(CallbackQueryHandler(on_gh_release, pattern=r"^gh:rel:"))
    app.add_handler(CallbackQueryHandler(on_gh_asset, pattern=r"^gh:asset:"))
    app.add_handler(CallbackQueryHandler(on_togif, pattern=r"^togif:"))
    app.add_handler(CallbackQueryHandler(on_support_confirm, pattern=r"^support:(send|cancel)$"))
    app.add_handler(InlineQueryHandler(on_inline_query))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))
    app.run_polling(drop_pending_updates=False, timeout=30, bootstrap_retries=-1)  # False: never eat user messages across a restart (2026-10-22: the owner's /stats sent during a stall were silently discarded by True)
if __name__ == "__main__": main()
