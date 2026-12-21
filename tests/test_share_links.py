"""Share links in delivered-file captions (2026-12-18, Reza's idea):
every file caption carries t.me/FileFromLinkBot?start=s_<token> with an
explanation; opening it re-sends the same file by file_id. Rows live
30 days. Covers token mint/attach/lookup/expiry/clicks and the caption
section in all 5 languages within the parsed-length budget."""
import html, os, re, sqlite3, sys, tempfile, time, types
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

from app import db
from app.donations import build_caption, share_button, share_url
from app.i18n import LANGUAGES, t

def _reset():
    con = sqlite3.connect(os.environ["DATABASE_PATH"])
    con.execute("DELETE FROM share_links")
    con.execute("DELETE FROM kv")
    con.commit(); con.close()

def _parsed(caption):
    return html.unescape(re.sub(r"<[^>]+>", "", caption))

def test_token_format_and_roundtrip():
    _reset()
    token = db.create_share_link("https://example.com/v", "720", "My Video", "fa")
    assert token.startswith("s_") and len(token) == 18
    assert re.fullmatch(r"[A-Za-z0-9_-]+", token)  # valid /start payload
    db.attach_share_file(token, "FILEID123", "video")
    row = db.lookup_share_link(token)
    assert row["file_id"] == "FILEID123" and row["kind"] == "video"
    assert row["url"] == "https://example.com/v" and row["title"] == "My Video"
    assert row["clicks"] == 1
    db.lookup_share_link(token)
    con = sqlite3.connect(os.environ["DATABASE_PATH"])
    assert con.execute("SELECT clicks FROM share_links WHERE token=?",
                       (token,)).fetchone()[0] == 2
    con.close()

def test_expiry_30_days():
    _reset()
    token = db.create_share_link("https://example.com/v", "best", "T", "en")
    con = sqlite3.connect(os.environ["DATABASE_PATH"])
    created, expires = con.execute(
        "SELECT created, expires FROM share_links WHERE token=?", (token,)).fetchone()
    assert abs((expires - created) - 30 * 86400) < 5
    con.execute("UPDATE share_links SET expires=? WHERE token=?",
                (time.time() - 1, token))
    con.commit(); con.close()
    assert db.lookup_share_link(token) is None
    assert db.expired_share_url(token) == "https://example.com/v"
    assert db.expired_share_url("s_doesnotexist00") is None

def test_share_is_green_button_not_caption():
    _reset()
    token = db.create_share_link("https://example.com/v", "best", "My Video", "fa")
    cap = build_caption("My Video", "fa", share_token=token)
    assert share_url(token) not in cap  # link lives on the button now
    btn = share_button("fa", token)
    b = btn["inline_keyboard"][0][0]
    assert b["url"].startswith("https://t.me/share/url?url=") and b["style"] == "success"
    assert "اشتراک‌گذاری" in b["text"]
    assert share_button("fa", None) is None
    assert len(_parsed(cap)) <= 1000

def test_caption_without_token_unchanged():
    _reset()
    cap = build_caption("My Video", "fa")
    assert "start=s_" not in cap

def test_caption_all_languages_with_share():
    _reset()
    token = db.create_share_link("https://example.com/v", "best", "T", "en")
    for lang in LANGUAGES:
        cap = build_caption("x" * 2000, lang, share_token=token)
        assert share_url(token) not in cap, lang
        assert share_button(lang, token)["inline_keyboard"][0][0]["url"].startswith("https://t.me/share/url?url=")
        assert len(_parsed(cap)) <= 1000, (lang, len(_parsed(cap)))

def test_i18n_keys_all_languages():
    for lang in LANGUAGES:
        for key in ("share_line", "share_expired", "share_not_found"):
            assert t(lang, key, url="U"), (lang, key)
