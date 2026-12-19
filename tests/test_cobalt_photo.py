"""Instagram photo-instead-of-video bug (2026-11-27): reels requested
as VIDEO were sometimes delivered as a PHOTO (the cover image).
Cobalt's picker returns the cover photo first, and the IG-API path
fell back to a slide's cover image when no video was present.
Covers the Cobalt picker/tunnel guards, the IG-API media selection
and ordering, and the media-info 429 retry."""
import os, sys, tempfile, time as _time, types

_tmp = tempfile.mkdtemp()
os.environ["DATABASE_PATH"] = os.path.join(_tmp, "jobs.db")
os.environ["DOWNLOAD_DIR"] = os.path.join(_tmp, "downloads")
os.environ["PUBLIC_DIR"] = os.path.join(_tmp, "public")
os.environ.setdefault("BOT_TOKEN", "dummy")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# httpx is not installed in the test venv (and must never touch the
# network here) — fake the module the way test_file_cache does. The
# fake is scriptable per test: _POST_QUEUE feeds Client.post,
# _GET_QUEUE feeds httpx.get, _STREAM maps a URL to its bytes.
_POST_QUEUE = []
_GET_QUEUE = []
_STREAM = {}
_FETCHED = []


class _FakeResponse:
    def __init__(self, status_code=200, json_data=None, content=b"", headers=None):
        self.status_code = status_code
        self._json = json_data
        self.content = content
        self.headers = headers if headers is not None else {}
        self.text = content.decode("utf-8", "ignore") if isinstance(content, bytes) else ""

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_bytes(self, chunk_size=65536):
        for i in range(0, len(self.content), chunk_size):
            yield self.content[i:i + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeClient:
    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def post(self, url, json=None, headers=None):
        return _POST_QUEUE.pop(0)

    def stream(self, method, url, timeout=None, headers=None):
        _FETCHED.append(url)
        content = _STREAM.get(url, b"X" * 4096)
        return _FakeResponse(200, content=content,
                             headers={"content-length": str(len(content))})


def _fake_get(url, headers=None, timeout=None, follow_redirects=None, params=None, **kwargs):
    return _GET_QUEUE.pop(0)


_fake_httpx = types.ModuleType("httpx")
_fake_httpx.Client = _FakeClient
_fake_httpx.get = _fake_get
sys.modules.setdefault("httpx", _fake_httpx)

import yt_dlp  # noqa: F401  (app.downloader imports it)
from app.utils import is_video_choice
from app.cobalt import cobalt_download, CobaltError
from app.downloader import _pick_ig_media, _ig_api_download, _ig_media_info_get, DownloadError

PHOTO_URL = "https://cdn.example.com/cover.jpg"
VIDEO_URL = "https://cdn.example.com/clip.mp4"


def _reset_fake():
    _POST_QUEUE.clear()
    _GET_QUEUE.clear()
    _STREAM.clear()
    _FETCHED.clear()


def _cobalt_post(status, **kw):
    _POST_QUEUE.append(_FakeResponse(200, json_data={"status": status, **kw}))


def _expect_error(fn, err_type):
    try:
        fn()
    except err_type:
        return
    raise AssertionError(f"expected {err_type.__name__}")


# --- is_video_choice -------------------------------------------------------

def test_is_video_choice():
    for choice in ("best", "720", "480", "1080", "h720", "h1080", "h480", "gif", "togif"):
        assert is_video_choice(choice), choice
    for choice in ("photo", "img720", "img1080", "audio", "audiohq", "audiolow",
                   "audioorig", "ghfile", "gplay", "", "???"):
        assert not is_video_choice(choice), choice


# --- Cobalt picker ---------------------------------------------------------

def test_cobalt_picker_photo_first_video_choice_returns_video():
    _reset_fake()
    _STREAM[PHOTO_URL] = b"P" * 4096
    _STREAM[VIDEO_URL] = b"V" * 4096
    _cobalt_post("picker", picker=[
        {"type": "photo", "url": PHOTO_URL},
        {"type": "video", "url": VIDEO_URL},
    ])
    path, meta = cobalt_download("https://www.instagram.com/reel/ABC123/", "720", "job1")
    assert path.suffix == ".mp4"
    assert path.read_bytes() == b"V" * 4096
    assert PHOTO_URL not in _FETCHED  # the cover was never downloaded
    assert meta["files"] == [str(path)]


def test_cobalt_picker_photo_only_video_choice_raises():
    _reset_fake()
    _cobalt_post("picker", picker=[{"type": "photo", "url": PHOTO_URL}])
    _expect_error(lambda: cobalt_download("https://www.instagram.com/reel/ABC123/", "720", "job2"),
                  CobaltError)


def test_cobalt_picker_photo_only_photo_choice_returns_photo():
    _reset_fake()
    _STREAM[PHOTO_URL] = b"P" * 4096
    _cobalt_post("picker", picker=[{"type": "photo", "url": PHOTO_URL}])
    path, meta = cobalt_download("https://www.instagram.com/p/ABC123/", "photo", "job3")
    assert path.suffix == ".jpg"
    assert path.read_bytes() == b"P" * 4096


def test_cobalt_picker_photo_first_photo_choice_unchanged():
    _reset_fake()
    _STREAM[PHOTO_URL] = b"P" * 4096
    _STREAM[VIDEO_URL] = b"V" * 4096
    _cobalt_post("picker", picker=[
        {"type": "photo", "url": PHOTO_URL},
        {"type": "video", "url": VIDEO_URL},
    ])
    path, meta = cobalt_download("https://www.instagram.com/p/ABC123/", "photo", "job4")
    assert path.suffix == ".jpg"  # a photo choice still takes the first item


def test_cobalt_picker_gif_kept_for_video_choice():
    _reset_fake()
    gif_url = "https://cdn.example.com/anim.gif"
    _STREAM[PHOTO_URL] = b"P" * 4096
    _STREAM[gif_url] = b"G" * 4096
    _cobalt_post("picker", picker=[
        {"type": "photo", "url": PHOTO_URL},
        {"type": "gif", "url": gif_url},
    ])
    path, meta = cobalt_download("https://www.instagram.com/reel/ABC123/", "best", "job5")
    assert path.suffix == ".gif"
    assert PHOTO_URL not in _FETCHED


# --- Cobalt tunnel / redirect ----------------------------------------------

def test_cobalt_tunnel_jpg_filename_video_choice_raises():
    _reset_fake()
    _cobalt_post("tunnel", url="https://cdn.example.com/dl/abc123", filename="instagram_ABC123.jpg")
    _expect_error(lambda: cobalt_download("https://www.instagram.com/reel/ABC123/", "best", "job6"),
                  CobaltError)


def test_cobalt_tunnel_jpg_url_video_choice_raises():
    _reset_fake()
    _cobalt_post("tunnel", url="https://cdn.example.com/dl/abc123.jpg?token=1", filename=None)
    _expect_error(lambda: cobalt_download("https://www.instagram.com/reel/ABC123/", "720", "job7"),
                  CobaltError)


def test_cobalt_tunnel_mp4_video_choice_returns_video():
    _reset_fake()
    _STREAM[VIDEO_URL] = b"V" * 4096
    _cobalt_post("tunnel", url=VIDEO_URL, filename="instagram_ABC123.mp4")
    path, meta = cobalt_download("https://www.instagram.com/reel/ABC123/", "best", "job8")
    assert path.suffix == ".mp4"
    assert path.read_bytes() == b"V" * 4096


def test_cobalt_tunnel_jpg_photo_choice_returns_photo():
    _reset_fake()
    _STREAM[PHOTO_URL] = b"P" * 4096
    _cobalt_post("tunnel", url=PHOTO_URL, filename="instagram_ABC123.jpg")
    path, meta = cobalt_download("https://www.instagram.com/p/ABC123/", "photo", "job9")
    assert path.suffix == ".jpg"


# --- IG-API media selection -------------------------------------------------

def _video_slide(url, height=1080):
    return {"video_versions": [{"url": url, "width": 1080, "height": height}]}


def _image_slide(url, height=1080):
    return {"image_versions2": {"candidates": [{"url": url, "width": 1080, "height": height}]}}


def _ig_item(carousel):
    return {"caption": {"text": "cap"}, "user": {"username": "someone"},
            "carousel_media": carousel}


def test_pick_ig_media_video_first_for_video_choice():
    item = _ig_item([_image_slide("https://cdn.example.com/s1.jpg"),
                     _video_slide("https://cdn.example.com/s2.mp4")])
    media = _pick_ig_media(item, "720")
    assert media[0] == ("video", "https://cdn.example.com/s2.mp4")
    assert media[1] == ("image", "https://cdn.example.com/s1.jpg")


def test_pick_ig_media_no_video_video_choice_raises():
    item = _ig_item([_image_slide("https://cdn.example.com/s1.jpg")])
    try:
        _pick_ig_media(item, "720")
    except DownloadError as e:
        assert "only a photo" in str(e)
    else:
        raise AssertionError("expected DownloadError")


def test_pick_ig_media_no_video_photo_choice_ok():
    item = _ig_item([_image_slide("https://cdn.example.com/s1.jpg")])
    assert _pick_ig_media(item, "photo") == [("image", "https://cdn.example.com/s1.jpg")]


def test_pick_ig_media_height_pick():
    item = _ig_item([{"video_versions": [
        {"url": "https://cdn.example.com/v1080.mp4", "width": 1920, "height": 1080},
        {"url": "https://cdn.example.com/v720.mp4", "width": 1280, "height": 720},
    ]}])
    assert _pick_ig_media(item, "720") == [("video", "https://cdn.example.com/v720.mp4")]
    assert _pick_ig_media(item, "best") == [("video", "https://cdn.example.com/v1080.mp4")]


def test_pick_ig_media_single_video_item():
    item = {"caption": {}, "user": {"username": "u"},
            "video_versions": [{"url": VIDEO_URL, "width": 1080, "height": 1080}]}
    assert _pick_ig_media(item, "720") == [("video", VIDEO_URL)]


# --- IG-API download end to end ---------------------------------------------

def _ig_api_response(item):
    return _FakeResponse(200, json_data={"items": [item]})


def test_ig_api_download_video_first():
    _reset_fake()
    item = _ig_item([_image_slide("https://cdn.example.com/s1.jpg"),
                     _video_slide("https://cdn.example.com/s2.mp4")])
    _GET_QUEUE.append(_ig_api_response(item))
    _STREAM["https://cdn.example.com/s2.mp4"] = b"V" * 2048
    _STREAM["https://cdn.example.com/s1.jpg"] = b"P" * 2048
    path, meta = _ig_api_download("https://www.instagram.com/reel/ABC123/", "720", "job10")
    assert path.suffix == ".mp4"
    assert path.name == "slide_01.mp4"  # the video slide is delivered first
    assert len(meta["files"]) == 2


def test_ig_api_download_no_video_video_choice_raises():
    _reset_fake()
    item = _ig_item([_image_slide("https://cdn.example.com/s1.jpg")])
    _GET_QUEUE.append(_ig_api_response(item))
    try:
        _ig_api_download("https://www.instagram.com/reel/ABC123/", "720", "job11")
    except DownloadError as e:
        assert "only a photo" in str(e)
    else:
        raise AssertionError("expected DownloadError")


def test_ig_api_download_photo_choice_returns_photo():
    _reset_fake()
    item = _ig_item([_image_slide("https://cdn.example.com/s1.jpg")])
    _GET_QUEUE.append(_ig_api_response(item))
    _STREAM["https://cdn.example.com/s1.jpg"] = b"P" * 2048
    path, meta = _ig_api_download("https://www.instagram.com/p/ABC123/", "photo", "job12")
    assert path.suffix == ".jpg"


# --- media-info retry ---------------------------------------------------------

def _patched_sleep():
    sleeps = []
    orig = _time.sleep
    _time.sleep = lambda s: sleeps.append(s)
    return sleeps, orig


def test_ig_media_info_get_retries_429_then_200():
    _reset_fake()
    _GET_QUEUE.extend([
        _FakeResponse(429, json_data={}),
        _FakeResponse(429, json_data={}),
        _FakeResponse(200, json_data={"items": []}),
    ])
    sleeps, orig = _patched_sleep()
    try:
        r = _ig_media_info_get("https://i.instagram.com/api/v1/media/1/info/", {})
    finally:
        _time.sleep = orig
    assert r.status_code == 200
    assert sleeps == [2, 5]
    assert _GET_QUEUE == []  # all three attempts were used


def test_ig_media_info_get_gives_up_after_three_429():
    _reset_fake()
    _GET_QUEUE.extend([_FakeResponse(429, json_data={}) for _ in range(3)])
    sleeps, orig = _patched_sleep()
    try:
        r = _ig_media_info_get("https://i.instagram.com/api/v1/media/1/info/", {})
    finally:
        _time.sleep = orig
    assert r.status_code == 429
    assert sleeps == [2, 5]
    assert _GET_QUEUE == []


def test_ig_media_info_get_no_retry_on_404():
    _reset_fake()
    _GET_QUEUE.append(_FakeResponse(404, json_data={}))
    sleeps, orig = _patched_sleep()
    try:
        r = _ig_media_info_get("https://i.instagram.com/api/v1/media/1/info/", {})
    finally:
        _time.sleep = orig
    assert r.status_code == 404
    assert sleeps == []  # returned immediately, no retry
    assert _GET_QUEUE == []
