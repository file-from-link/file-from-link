"""Sponsor block (2026-12-21): owner-managed sponsors in every
caption + under failure messages, open blockquote, auto-expiry."""
import json, os, sqlite3, sys, tempfile, time, types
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
from app.donations import active_sponsors, build_caption, sponsor_block
from app.i18n import LANGUAGES

def _reset():
    con = sqlite3.connect(os.environ["DATABASE_PATH"])
    con.execute("DELETE FROM kv"); con.commit(); con.close()

def _set(items):
    db.set_kv("sponsors", json.dumps(items, ensure_ascii=False))

def test_no_sponsor_no_block():
    _reset()
    assert sponsor_block("fa") is None
    assert "اسپانسرهای ما" not in build_caption("Video", "fa")

def test_block_format_design2():
    _reset()
    _set([{"name": "برنامه‌نویسی", "tagline": "اینجاییم تا با هم از برنامه‌نویسی بیشتر لذت ببریم",
           "handle": "@barnamenevisichannel", "until": time.time() + 86400},
          {"name": "دوم", "tagline": "", "handle": "@s2", "until": time.time() + 86400}])
    block = sponsor_block("fa")
    assert block.startswith("🤝 <b>اسپانسرهای ما</b>")
    assert "<blockquote>" not in block and "➖" in block
    assert "🔹 <b>برنامه‌نویسی</b> — اینجاییم" in block
    assert block.rstrip().endswith("@ai_ba_reza_tg")
    assert "@barnamenevisichannel" in block and "@s2" in block
    cap = build_caption("Video", "fa")
    assert "حمایت کاربراش" not in cap  # donation block removed 2026-12-21

def test_expired_sponsor_hidden():
    _reset()
    _set([{"name": "قدیمی", "tagline": "x", "handle": "@old", "until": time.time() - 10}])
    assert active_sponsors() == []
    assert sponsor_block("fa") is None

def test_sponsor_text_escaped():
    _reset()
    _set([{"name": "<b>x</b>", "tagline": "<script>", "handle": "@h", "until": time.time() + 86400}])
    block = sponsor_block("en")
    assert "<b>x</b>" not in block and "&lt;b&gt;" in block

def test_header_all_languages():
    _reset()
    _set([{"name": "N", "tagline": "T", "handle": "@h", "until": time.time() + 86400}])
    for lang in LANGUAGES:
        assert sponsor_block(lang), lang
