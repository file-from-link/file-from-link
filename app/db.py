import sqlite3, time, uuid, json
from .config import DATABASE_PATH, FILE_CACHE_TTL_SECONDS
def _c():
    con = sqlite3.connect(DATABASE_PATH); con.row_factory = sqlite3.Row; return con
def init():
    with _c() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS jobs(
          id TEXT PRIMARY KEY, chat_id INTEGER, user_id INTEGER, url TEXT,
          fmt TEXT, status TEXT, title TEXT, filepath TEXT, filesize INTEGER,
          error TEXT, created REAL, updated REAL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS users(
          user_id INTEGER PRIMARY KEY, lang TEXT, updated REAL)""")
        cols = [r[1] for r in con.execute("PRAGMA table_info(jobs)")]
        if "lang" not in cols:
            con.execute("ALTER TABLE jobs ADD COLUMN lang TEXT DEFAULT 'en'")
        if "status_message_id" not in cols:
            con.execute("ALTER TABLE jobs ADD COLUMN status_message_id INTEGER")
        if "status_kind" not in cols:
            con.execute("ALTER TABLE jobs ADD COLUMN status_kind TEXT DEFAULT 'text'")
        if "cache_hit" not in cols:
            con.execute("ALTER TABLE jobs ADD COLUMN cache_hit INTEGER NOT NULL DEFAULT 0")
        ucols = [r[1] for r in con.execute("PRAGMA table_info(users)")]
        if "default_fmt" not in ucols:
            con.execute("ALTER TABLE users ADD COLUMN default_fmt TEXT")
        con.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON jobs(status, created)")
        con.execute("""CREATE TABLE IF NOT EXISTS inline_tokens(
          token TEXT PRIMARY KEY, url TEXT, created REAL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS file_cache(
          url TEXT, fmt TEXT, file_id TEXT, kind TEXT,
          filesize INTEGER, title TEXT, description TEXT,
          has_video INTEGER DEFAULT 0, duration REAL,
          created REAL, updated REAL,
          PRIMARY KEY (url, fmt))""")
        # Support inbox (2026-11-27, same design as FontStory): a user
        # who taps "message to support" is marked pending until their
        # next text message, which is forwarded to the owner; the
        # owner's copy is mapped back to the user so the owner's reply
        # to that message finds its way back.
        con.execute("""CREATE TABLE IF NOT EXISTS support_pending(
          user_id INTEGER PRIMARY KEY, created REAL)""")
        con.execute("""CREATE TABLE IF NOT EXISTS support_map(
          owner_msg_id INTEGER PRIMARY KEY, user_id INTEGER, created REAL)""")
        # Support draft (2026-11-29): the user's message is held for
        # confirmation before it is forwarded to the owner, so an
        # accidental tap on the support button plus a stray link never
        # reaches the owner without an explicit confirm.
        con.execute("""CREATE TABLE IF NOT EXISTS support_draft(
          user_id INTEGER PRIMARY KEY, text TEXT NOT NULL, created REAL)""")
        # Key-value store (2026-12-16): small owner-set values that
        # workers read at send time — currently the collective-funding
        # progress (support_raised / support_goal, Toman ints) shown
        # in every delivered file's caption.
        con.execute("""CREATE TABLE IF NOT EXISTS kv(
          key TEXT PRIMARY KEY, value TEXT)""")
        # Share links (2026-12-18, Reza's idea): every delivered file's
        # caption carries t.me/FileFromLinkBot?start=s_<token>. Whoever
        # opens it lands in the bot and gets the same file re-sent by
        # file_id — no download, no egress. Rows live 30 days, matching
        # the file_id cache TTL; clicks counts opens for stats.
        con.execute("""CREATE TABLE IF NOT EXISTS share_links(
          token TEXT PRIMARY KEY, url TEXT, fmt TEXT, file_id TEXT,
          kind TEXT, title TEXT, lang TEXT, created REAL, expires REAL,
          clicks INTEGER NOT NULL DEFAULT 0)""")
init()
def create_job(chat_id, user_id, url, fmt, lang="en", status_message_id=None, status_kind="text"):
    jid = uuid.uuid4().hex[:12]; now = time.time()
    with _c() as con:
        con.execute("INSERT INTO jobs (id,chat_id,user_id,url,fmt,status,created,updated,lang,status_message_id,status_kind) VALUES (?,?,?,?,?,'queued',?,?,?,?,?)",
                    (jid, chat_id, user_id, url, fmt, now, now, lang, status_message_id, status_kind))
    return jid
def get_lang(user_id):
    with _c() as con:
        r = con.execute("SELECT lang FROM users WHERE user_id=?", (user_id,)).fetchone()
    return r["lang"] if r and r["lang"] else None
def set_lang(user_id, lang):
    with _c() as con:
        con.execute("INSERT INTO users (user_id, lang, updated) VALUES (?,?,?) "
                    "ON CONFLICT(user_id) DO UPDATE SET lang=excluded.lang, updated=excluded.updated",
                    (user_id, lang, time.time()))
def get_default_fmt(user_id):
    """The user's saved default quality (None = ask every time)."""
    with _c() as con:
        r = con.execute("SELECT default_fmt FROM users WHERE user_id=?", (user_id,)).fetchone()
    return r["default_fmt"] if r and r["default_fmt"] else None
def set_default_fmt(user_id, fmt):
    with _c() as con:
        con.execute("INSERT INTO users (user_id, default_fmt, updated) VALUES (?,?,?) "
                    "ON CONFLICT(user_id) DO UPDATE SET default_fmt=excluded.default_fmt, updated=excluded.updated",
                    (user_id, fmt, time.time()))
def update_job(jid, **kw):
    kw["updated"] = time.time()
    cols = ", ".join(f"{k}=?" for k in kw)
    with _c() as con: con.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*kw.values(), jid))
def get_job(jid):
    with _c() as con:
        r = con.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    return dict(r) if r else None
def active_jobs_for_user(user_id):
    with _c() as con:
        return con.execute("SELECT COUNT(*) c FROM jobs WHERE user_id=? AND status IN ('queued','downloading','uploading')",
                           (user_id,)).fetchone()["c"]
def queue_position(jid):
    with _c() as con:
        r = con.execute("SELECT created FROM jobs WHERE id=?", (jid,)).fetchone()
        if not r: return None
        return con.execute("SELECT COUNT(*) c FROM jobs WHERE status='queued' AND created<=?", (r["created"],)).fetchone()["c"]
def queued_jobs_with_status_msg():
    """Jobs still waiting whose queue message can be live-updated."""
    with _c() as con:
        rows = con.execute("SELECT id, chat_id, lang, status_message_id, status_kind FROM jobs WHERE status='queued' AND status_message_id IS NOT NULL").fetchall()
    return [dict(r) for r in rows]
def stale_active_jobs(max_age_seconds):
    """Jobs stuck in downloading/uploading whose last update is older than max_age."""
    cutoff = time.time() - max_age_seconds
    with _c() as con:
        rows = con.execute("SELECT * FROM jobs WHERE status IN ('downloading','uploading') AND updated<?",
                           (cutoff,)).fetchall()
    return [dict(r) for r in rows]
def all_user_ids():
    with _c() as con:
        rows = con.execute("SELECT user_id FROM users UNION SELECT user_id FROM jobs").fetchall()
    return [r[0] for r in rows]
def stats():
    import time as _t
    day_start = _t.time() - (_t.time() % 86400)
    with _c() as con:
        users = con.execute("SELECT COUNT(DISTINCT user_id) c FROM (SELECT user_id FROM users UNION SELECT user_id FROM jobs)").fetchone()["c"]
        jobs = con.execute("SELECT COUNT(*) c FROM jobs").fetchone()["c"]
        done = con.execute("SELECT COUNT(*) c FROM jobs WHERE status='done'").fetchone()["c"]
        failed = con.execute("SELECT COUNT(*) c FROM jobs WHERE status='failed'").fetchone()["c"]
        today = con.execute("SELECT COUNT(*) c FROM jobs WHERE created>=?", (day_start,)).fetchone()["c"]
    return {"users": users, "jobs": jobs, "done": done, "failed": failed, "today": today}
def first_user_id():
    with _c() as con:
        r = con.execute("SELECT user_id FROM jobs ORDER BY created ASC LIMIT 1").fetchone()
    return r["user_id"] if r else None
INLINE_TOKEN_TTL = 3600
def save_inline_token(token, url):
    """Inline handoff: a switch-to-PM button can only carry 64 chars, so
    the link itself lives here for an hour under a short random token.
    Expired rows are swept on every save; the row is deleted on redeem."""
    now = time.time()
    with _c() as con:
        con.execute("DELETE FROM inline_tokens WHERE created<?", (now - INLINE_TOKEN_TTL,))
        con.execute("INSERT INTO inline_tokens (token, url, created) VALUES (?,?,?)", (token, url, now))
def take_inline_token(token):
    with _c() as con:
        r = con.execute("SELECT url FROM inline_tokens WHERE token=?", (token,)).fetchone()
        if r: con.execute("DELETE FROM inline_tokens WHERE token=?", (token,))
    return r["url"] if r else None

# --- file_id cache (2026-11-20) -------------------------------------------
# A file already delivered to Telegram for a given (url, fmt) can be
# re-sent by file_id: no download, no upload, no egress. The key is the
# *effective* URL actually downloaded (Spotify/Apple links resolve to a
# YouTube URL first) plus the exact quality/format, since a different
# fmt is a different file. A send that fails with a bad-file_id error
# must delete the row so the next request re-downloads instead of
# looping on the dead id (see tasks._is_bad_file_id).
def lookup_file_cache(url, fmt):
    """The cached row for (url, fmt), or None on miss/expiry."""
    cutoff = time.time() - FILE_CACHE_TTL_SECONDS
    with _c() as con:
        r = con.execute("SELECT * FROM file_cache WHERE url=? AND fmt=? AND created>?",
                        (url, fmt, cutoff)).fetchone()
    return dict(r) if r else None
def store_file_cache(url, fmt, file_id, kind, filesize, title, description, has_video, duration):
    """Insert or replace the (url, fmt) row; expired rows are swept here."""
    now = time.time()
    with _c() as con:
        con.execute("DELETE FROM file_cache WHERE created<?", (now - FILE_CACHE_TTL_SECONDS,))
        con.execute("INSERT OR REPLACE INTO file_cache "
                    "(url, fmt, file_id, kind, filesize, title, description, has_video, duration, created, updated) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (url, fmt, file_id, kind, filesize, title, description,
                     1 if has_video else 0, duration, now, now))
def delete_file_cache(url, fmt):
    with _c() as con:
        con.execute("DELETE FROM file_cache WHERE url=? AND fmt=?", (url, fmt))

# --- support inbox ---------------------------------------------------------
def set_support_pending(user_id):
    """Mark the user as awaiting their support message (idempotent)."""
    with _c() as con:
        con.execute("INSERT OR IGNORE INTO support_pending (user_id, created) VALUES (?,?)",
                    (user_id, time.time()))
def is_support_pending(user_id):
    with _c() as con:
        r = con.execute("SELECT 1 FROM support_pending WHERE user_id=?", (user_id,)).fetchone()
    return bool(r)
def clear_support_pending(user_id):
    with _c() as con:
        con.execute("DELETE FROM support_pending WHERE user_id=?", (user_id,))
def map_support_message(owner_msg_id, user_id):
    """Remember which owner-side message belongs to which user, so the
    owner's reply to it is delivered back to them."""
    with _c() as con:
        con.execute("INSERT OR REPLACE INTO support_map (owner_msg_id, user_id, created) VALUES (?,?,?)",
                    (owner_msg_id, user_id, time.time()))
def lookup_support_user(owner_msg_id):
    with _c() as con:
        r = con.execute("SELECT user_id FROM support_map WHERE owner_msg_id=?", (owner_msg_id,)).fetchone()
    return r["user_id"] if r else None
def set_support_draft(user_id, text):
    """Store (or replace) the user's unconfirmed support message."""
    with _c() as con:
        con.execute("INSERT OR REPLACE INTO support_draft (user_id, text, created) VALUES (?,?,?)",
                    (user_id, text, time.time()))
def get_support_draft(user_id):
    """The user's unconfirmed support message, or None."""
    with _c() as con:
        r = con.execute("SELECT text FROM support_draft WHERE user_id=?", (user_id,)).fetchone()
    return r["text"] if r else None
def clear_support_draft(user_id):
    with _c() as con:
        con.execute("DELETE FROM support_draft WHERE user_id=?", (user_id,))

# --- key-value store -------------------------------------------------------
def get_kv(key, default=None):
    with _c() as con:
        r = con.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default
def set_kv(key, value):
    with _c() as con:
        con.execute("INSERT OR REPLACE INTO kv (key, value) VALUES (?,?)", (key, str(value)))
def delete_kv(key):
    with _c() as con:
        con.execute("DELETE FROM kv WHERE key=?", (key,))

# --- share links -----------------------------------------------------------
SHARE_TTL_SECONDS = 30 * 86400
def create_share_link(url, fmt, title, lang):
    """Mint a share token for a file about to be delivered. The row is
    created BEFORE the send (the caption carries the link); file_id and
    kind are attached after Telegram accepts the upload. Expired rows
    are swept here, like the file_id cache."""
    token = "s_" + uuid.uuid4().hex[:16]
    now = time.time()
    with _c() as con:
        con.execute("DELETE FROM share_links WHERE expires<?", (now,))
        con.execute("INSERT INTO share_links (token,url,fmt,title,lang,created,expires) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (token, url, fmt, title or "", lang, now, now + SHARE_TTL_SECONDS))
    return token
def attach_share_file(token, file_id, kind):
    with _c() as con:
        con.execute("UPDATE share_links SET file_id=?, kind=? WHERE token=?",
                    (file_id, kind, token))
def lookup_share_link(token):
    """The share row, or None when unknown/expired. A live row's click
    counter is bumped — the open that found it counts."""
    now = time.time()
    with _c() as con:
        r = con.execute("SELECT * FROM share_links WHERE token=? AND expires>?",
                        (token, now)).fetchone()
        if r:
            con.execute("UPDATE share_links SET clicks=clicks+1 WHERE token=?", (token,))
    if not r:
        return None
    row = dict(r); row["clicks"] += 1
    return row
def expired_share_url(token):
    """Original URL of an expired share row (for the 'send it again'
    hint), or None when the token never existed / was swept."""
    with _c() as con:
        r = con.execute("SELECT url FROM share_links WHERE token=?", (token,)).fetchone()
    return r["url"] if r else None
