"""Support block in delivered-file captions (2026-12-16): every file
caption carries the footer, a support header, an optional
collective-funding progress line (owner-set via /setprogress, stored
in kv), and a collapsed expandable blockquote with all 9 donation
payment methods. Covers the caption builder (addresses, escaping,
length budget, progress on/off), the kv store, and all 5 languages."""
import html, os, re, sqlite3, sys, tempfile, types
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
from app.donations import PAYMENT_METHODS, build_caption, progress_line, support_block
from app.i18n import LANGUAGES, t

def _reset():
    con = sqlite3.connect(os.environ["DATABASE_PATH"])
    con.execute("DELETE FROM kv")
    con.commit(); con.close()

def _parsed(caption):
    """What Telegram counts: tags stripped, entities unescaped."""
    return html.unescape(re.sub(r"<[^>]+>", "", caption))

def test_all_nine_addresses_present():
    _reset()
    cap = build_caption("Some Video", "fa")
    assert len(PAYMENT_METHODS) == 9
    for label, addr in PAYMENT_METHODS:
        assert f"<code>{addr}</code>" in cap, addr
    # card is last, after every wallet
    assert cap.index(PAYMENT_METHODS[-1][1]) > cap.index(PAYMENT_METHODS[-2][1])

def test_addresses_match_donate_text():
    # donations.py is the source of truth; i18n donate_text mirrors it.
    # Every address must appear verbatim in the /donate message.
    for lang in LANGUAGES:
        text = t(lang, "donate_text")
        for label, addr in PAYMENT_METHODS:
            assert addr in text, (lang, addr)

def test_expandable_blockquote_and_structure():
    _reset()
    cap = build_caption("My Title", "en")
    lines = cap.split("\n")
    assert lines[0] == "My Title"
    assert lines[1] == ""  # blank line between title and support block
    assert lines[2] == t("en", "support_block_header")
    assert t("en", "footer") not in cap  # footer removed 2026-12-21
    assert "<blockquote expandable>" in cap and cap.rstrip().endswith("</blockquote>")
    # header stays OUTSIDE (above) the collapsed quote
    assert cap.index(t("en", "support_block_header")) < cap.index("<blockquote expandable>")

def test_long_title_truncated_block_intact():
    _reset()
    db.set_kv("support_raised", 1800000); db.set_kv("support_goal", 3000000)
    cap = build_caption("x" * 2000, "fa")
    assert len(_parsed(cap)) <= 1000, len(_parsed(cap))
    assert "…" in cap.split("\n")[0]
    for label, addr in PAYMENT_METHODS:
        assert addr in cap, addr
    assert t("fa", "footer") not in cap
    assert "1,800,000" in cap and "3,000,000" in cap

def test_title_html_is_escaped():
    _reset()
    cap = build_caption('<script>alert("x")</script> & <b>bold</b>', "en")
    assert "<script>" not in cap and "<b>bold</b>" not in cap
    assert "&lt;script&gt;" in cap and "&amp;" in cap
    # the only real tags are ours
    tags = set(re.findall(r"</?([a-z]+)", cap))
    assert tags <= {"blockquote", "code"}, tags

def test_progress_line_on_off():
    _reset()
    assert progress_line("fa") is None
    assert "تومان" not in build_caption("T", "fa").split("\n")[2]
    db.set_kv("support_raised", 1800000); db.set_kv("support_goal", 3000000)
    line = progress_line("fa")
    assert line == "هزینه‌ی این ماه: 1,800,000 از 3,000,000 تومان جمع شده", line
    assert line in build_caption("T", "fa")
    # /setprogress off path: both keys deleted
    db.delete_kv("support_raised"); db.delete_kv("support_goal")
    assert progress_line("fa") is None
    assert "1,800,000" not in build_caption("T", "fa")

def test_progress_needs_positive_goal():
    _reset()
    db.set_kv("support_raised", 500000)  # raised without a goal
    assert progress_line("en") is None
    db.set_kv("support_goal", 0)
    assert progress_line("en") is None
    db.set_kv("support_goal", "not-a-number")
    assert progress_line("en") is None

def test_kv_roundtrip():
    _reset()
    assert db.get_kv("missing") is None
    assert db.get_kv("missing", "fallback") == "fallback"
    db.set_kv("k", 42)
    assert db.get_kv("k") == "42"
    db.set_kv("k", "new")
    assert db.get_kv("k") == "new"
    db.delete_kv("k")
    assert db.get_kv("k") is None
    db.delete_kv("k")  # deleting a missing key is fine

def test_caption_all_languages():
    _reset()
    db.set_kv("support_raised", 1800000); db.set_kv("support_goal", 3000000)
    for lang in LANGUAGES:
        cap = build_caption("Title", lang)
        assert t(lang, "footer") not in cap, lang
        assert t(lang, "support_block_header") in cap, lang
        assert t(lang, "support_card_label") in cap, lang
        assert "1,800,000" in cap and "3,000,000" in cap, lang
        assert len(_parsed(cap)) <= 1000, lang
        for label, addr in PAYMENT_METHODS:
            assert addr in cap, (lang, addr)

def test_empty_title_omits_title_line():
    _reset()
    cap = build_caption("", "en")
    assert cap.split("\n")[0] == t("en", "support_block_header")
    cap = build_caption(None, "en")
    assert cap.split("\n")[0] == t("en", "support_block_header")
    cap = build_caption("Video by @someone", "en")
    assert "Video by" not in cap  # X placeholder title dropped

def test_support_block_has_no_user_text():
    # The block is header + progress + fixed addresses only; with no
    # progress set it must not contain the progress wording.
    _reset()
    block = support_block("en")
    assert "Toman raised" not in block
    assert block.startswith(t("en", "support_block_header"))
