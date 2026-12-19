import os
from pathlib import Path
BOT_TOKEN = os.environ["BOT_TOKEN"]
API_SECRET = os.environ.get("API_SECRET","change-me")
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL","").rstrip("/")
REDIS_URL = os.environ.get("REDIS_URL","redis://localhost:6379/0")
DATABASE_PATH = Path(os.environ.get("DATABASE_PATH","./jobs.db"))
DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR","./downloads"))
PUBLIC_DIR = Path(os.environ.get("PUBLIC_DIR","./public"))
BOT_API_BASE_URL = os.environ.get("BOT_API_BASE_URL", "").rstrip("/")
# Local Bot API server (telegram-bot-api --local) raises the bot send
# limit to 2000MB; the cloud API caps at 50MB. The default threshold
# follows the configured endpoint; TELEGRAM_UPLOAD_LIMIT_MB still
# overrides either way. Empty BOT_API_BASE_URL = cloud default.
TELEGRAM_LIMIT = int(os.environ.get("TELEGRAM_UPLOAD_LIMIT_MB", "2000" if BOT_API_BASE_URL else "49"))*1024*1024
MAX_JOBS_PER_USER = int(os.environ.get("MAX_JOBS_PER_USER","3"))
# 1200 -> 1800 -> 3600: with a local Bot API server the send step alone may take
# minutes for a 1GB file (upload to Telegram DCs), so the job envelope
# grows to match. 2026-11-11: slow sources (per-IP ~10MB/s) need the extra
# headroom — a bigger envelope saves slow-but-progressing jobs, it does not
# make the download faster. Still env-overridable via JOB_TIMEOUT_SECONDS.
JOB_TIMEOUT = int(os.environ.get("JOB_TIMEOUT_SECONDS","3600"))
FILE_TTL_HOURS = int(os.environ.get("FILE_TTL_HOURS","24"))
# file_id cache (2026-11-20): a Telegram file_id already sent for a given
# (url, fmt) can be re-sent with zero download and zero upload. Entries
# older than this are treated as expired and pruned on the next store.
FILE_CACHE_TTL_SECONDS = int(os.environ.get("FILE_CACHE_TTL_SECONDS", str(30*86400)))
S3_BUCKET = os.environ.get("S3_BUCKET","")
AWS_REGION = os.environ.get("AWS_REGION","eu-central-1")
COOKIES_FILE = os.environ.get("YTDLP_COOKIES_FILE","")
# YouTube cookies, round-robin (2026-11-15): five burner-account exports
# in YT_COOKIES_DIR as yt-1..5.txt, one per request, cycling in order.
# Empty/missing directory = the single COOKIES_FILE fallback as before.
YT_COOKIES_DIR = os.environ.get("YT_COOKIES_DIR", "/data/yt_cookies")
IG_COOKIES_FILE = os.environ.get("IG_COOKIES_FILE","")
X_COOKIES_FILE = os.environ.get("X_COOKIES_FILE","")
MAX_FILE_BYTES = int(os.environ.get("MAX_FILE_BYTES", str(1900*1000*1000)))  # 1.9GB cap (Reza, 2026-10-28): Telegram local-API ceiling is 2000MB, this leaves margin
OWNER_ID = int(os.environ.get("OWNER_ID", "0"))  # only this Telegram user may use /stats
POT_BASE_URL = os.environ.get("POT_BASE_URL", "http://pot-provider:4416")
PROXY = os.environ.get("YTDLP_PROXY", "")
# Per-site proxy (2026-12-19): the Paris server IP is rate-limited by
# Instagram and geo-blocked by adult sites (France age-verification law).
# SITE_PROXY (http://user:pass@host:port) carries ONLY these hosts;
# everything else stays direct so healthy services keep full speed and
# the proxy's bandwidth is spent where it is needed.
SITE_PROXY = os.environ.get("SITE_PROXY", "")
PROXY_HOSTS = (
    "instagram.com", "cdninstagram.com",
    "pornhub.com", "pornhub.org", "xhamster.com", "xnxx.com",
    "xvideos.com", "redtube.com", "spankbang.com", "youporn.com",
    "tube8.com", "eporner.com", "beeg.com", "hqporner.com",
)
COBALT_API_URL = os.environ.get("COBALT_API_URL", "https://api.cobalt.tools")
COBALT_API_KEY = os.environ.get("COBALT_API_KEY", "")
for d in (DOWNLOAD_DIR, PUBLIC_DIR): d.mkdir(parents=True, exist_ok=True)
DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
