"""SITE_PROXY routing: Instagram + adult hosts via proxy, others direct."""
import os
os.environ.setdefault("BOT_TOKEN", "dummy")
os.environ["SITE_PROXY"] = "http://user:pass@proxy.example:8080"

from app import downloader


def test_proxy_hosts():
    for url in (
        "https://www.instagram.com/reel/ABC/",
        "https://i.instagram.com/api/v1/media/1/info/",
        "https://www.pornhub.com/view_video.php?viewkey=x",
        "https://xhamster.com/videos/x",
        "https://www.xnxx.com/video-x",
    ):
        assert downloader._proxy_for(url) == "http://user:pass@proxy.example:8080", url


def test_direct_hosts():
    for url in (
        "https://www.youtube.com/watch?v=x",
        "https://x.com/user/status/1",
        "https://www.tiktok.com/@u/video/1",
        "https://example.com/file.mp4",
        "https://notinstagram.com/reel/ABC/",
    ):
        assert downloader._proxy_for(url) == downloader.PROXY, url


def test_build_opts_proxy():
    opts = downloader._build_opts("720p", "job1", None, None,
                                  "https://www.instagram.com/reel/ABC/")
    assert opts.get("proxy") == "http://user:pass@proxy.example:8080"
    opts = downloader._build_opts("720p", "job1", None, None,
                                  "https://www.youtube.com/watch?v=x")
    assert "proxy" not in opts or opts["proxy"] == downloader.PROXY


def test_proxy_retry_for_other_sites():
    calls = []
    orig = downloader._download_ytdlp_once
    def fake(url, choice, job_id, on_progress=None, force_best=False, proxy_override=None, no_cookie=False):
        calls.append((proxy_override, no_cookie))
        if proxy_override is None:
            raise downloader.DownloadError("HTTP Error 403")
        return ("path", {"title": "ok"})
    downloader._download_ytdlp_once = fake
    try:
        path, meta = downloader._download_ytdlp(
            "https://example.com/video", "720p", "job1")
        assert meta["title"] == "ok"
        assert calls == [(None, False), ("http://user:pass@proxy.example:8080", False)]
        # Instagram: one cookie-less retry (dead session poisons yt-dlp)
        calls.clear()
        try:
            downloader._download_ytdlp(
                "https://www.instagram.com/reel/ABC/", "720p", "job1")
        except downloader.DownloadError:
            pass
        assert calls == [(None, False), (None, True)]
    finally:
        downloader._download_ytdlp_once = orig
