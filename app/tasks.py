import json
import logging
import shutil
from pathlib import Path
from . import db
from .downloader import download, DownloadError, get_direct_url, resolve_stream_match
from .sender import deliver, send_text, edit_text, edit_caption, send_document_file, copy_message, send_animation, send_file_id, result_file_id, tg
from .donations import build_caption, sponsor_block, share_button
from .widget import set_status
from .gif import to_animation, to_gif, probe_video, CONVERT_MAX_SECONDS
from .config import DOWNLOAD_DIR, TELEGRAM_LIMIT, JOB_TIMEOUT
from .i18n import t as tr
from .utils import is_spotify, is_apple_music
from .cleanup import sweep_public
log = logging.getLogger(__name__)
def _err_text(e: BaseException) -> str:
    """Error text for the DB and the user message. Some exceptions carry
    no message at all (str(e) == '' — e.g. a bare DownloadError('')), and
    those were being recorded as a blank failure nobody could diagnose
    (2026-11-15: ~4,720 empty-error failures). Fall back to the exception
    type name so a failure is never blank."""
    s = str(e)
    return s if s else f"{type(e).__name__} (no message)"
def _is_bad_file_id(e: BaseException) -> bool:
    """True when Telegram rejected a cached file_id (its file is gone or
    the id was never valid). The description lives in the HTTP error's
    JSON body, not in str(e), so both are checked. A match means the
    cache row is dead: delete it and re-download instead of failing
    the user for a stale id."""
    text = str(e)
    resp = getattr(e, "response", None)
    if resp is not None:
        try: text += " " + str((resp.json() or {}).get("description") or "")
        except Exception: pass
    t = text.lower()
    return any(m in t for m in ("file identifier", "file_id_invalid", "wrong file id", "invalid file id"))
def process_job(job_id: str, status_message_id: int | None = None):
    sweep_public()
    job = db.get_job(job_id)
    if not job: return
    chat_id, fmt = job["chat_id"], job["fmt"]; lang = job.get("lang") or "en"
    status_message_id = status_message_id or job.get("status_message_id")
    kind = job.get("status_kind") or "text"
    try:
        db.update_job(job_id, status="downloading")
        last = {"pct": -10}
        def prog(done, total):
            if total:
                pct = int(done*100/total)
                if pct - last["pct"] >= 10:
                    last["pct"] = pct
                    if status_message_id: set_status(chat_id, status_message_id, kind, "downloading", tr(lang, "downloading", pct=pct), pct)
        url = job["url"]
        if is_spotify(url) or is_apple_music(url):
            if status_message_id: set_status(chat_id, status_message_id, kind, "downloading", tr(lang, "matching"))
            url = resolve_stream_match(url)
        # file_id cache (2026-11-20): a repeat of an already-delivered
        # (url, fmt) is re-sent by file_id — no download, no upload.
        # The key is the *effective* URL resolved above, not job["url"].
        cached = db.lookup_file_cache(url, fmt)
        path = None
        meta = None
        has_video, dur = False, None
        if cached is not None:
            try:
                db.update_job(job_id, status="uploading", title=cached["title"] or "", filesize=cached["filesize"])
                if status_message_id: set_status(chat_id, status_message_id, kind, "uploading", tr(lang, "uploading"))
                token = None
                try:
                    token = db.create_share_link(url, fmt, cached["title"] or "", lang)
                    db.attach_share_file(token, cached["file_id"], cached["kind"])
                except Exception:
                    token = None  # never fail a delivery over the share link
                send_file_id(chat_id, cached["kind"], cached["file_id"],
                             build_caption(cached["title"] or "", lang, share_token=token),
                             parse_mode="HTML", reply_markup=share_button(lang, token))
                # Served from the file_id cache: record it so the
                # dashboard can show a daily cache-hit rate. Set only
                # here, after the send succeeded — a dead file_id takes
                # the _is_bad_file_id path below and re-downloads, so
                # its flag stays 0.
                db.update_job(job_id, cache_hit=1)
                meta = {"title": cached["title"] or "", "description": cached.get("description") or "",
                        "subtitles": [], "files": []}
                has_video, dur = bool(cached["has_video"]), cached["duration"]
            except Exception as e:
                if _is_bad_file_id(e):
                    log.warning("cached file_id dead for %s [%s], re-downloading", url, fmt)
                    db.delete_file_cache(url, fmt)
                    cached = None
                else:
                    raise
        if cached is None:
            path, meta = download(url, fmt, job_id, prog, lang)
            if fmt == "gif":
                try: path = to_animation(path, job_id)
                except Exception: log.exception("gif animation conversion failed for job %s", job_id)  # fall back to the original video
            elif fmt == "togif":
                path = to_gif(path, job_id)  # no fallback: a failed conversion must fail the job, not silently deliver a video
            db.update_job(job_id, status="uploading", title=meta.get("title",""), filepath=str(path), filesize=path.stat().st_size)
            if status_message_id: set_status(chat_id, status_message_id, kind, "uploading", tr(lang, "uploading"))
            send_kind, file_id = None, None
            if fmt in ("gif", "togif") and path.suffix.lower() in (".mp4", ".gif") and path.stat().st_size <= TELEGRAM_LIMIT:
                token = None
                try: token = db.create_share_link(url, fmt, meta.get("title", ""), lang)
                except Exception: token = None
                resp = send_animation(chat_id, path,
                                      build_caption(meta.get("title", ""), lang, share_token=token),
                                      parse_mode="HTML", reply_markup=share_button(lang, token))
                send_kind, file_id = "animation", result_file_id(resp, "animation")
                if token and file_id:
                    try: db.attach_share_file(token, file_id, send_kind)
                    except Exception: pass
            else:
                direct = None
                if path.stat().st_size > TELEGRAM_LIMIT:
                    try: direct = get_direct_url(job["url"], fmt)
                    except Exception: direct = None
                send_kind, file_id = deliver(chat_id, path, meta.get("title",""), lang, direct,
                                             share=(url, fmt))
            if path.stat().st_size <= TELEGRAM_LIMIT:
                has_video, dur = probe_video(path)
            if file_id and send_kind in ("video", "audio", "document", "animation"):
                try:
                    db.store_file_cache(url, fmt, file_id, send_kind, path.stat().st_size,
                                        meta.get("title", ""), meta.get("description") or "",
                                        has_video, dur)
                except Exception:
                    log.exception("file_id cache store failed for job %s", job_id)  # never fail a delivered job over the cache
        for extra in (meta.get("files") or [])[1:]:
            try: deliver(chat_id, Path(extra), "", lang, None)
            except Exception: pass
        if fmt not in ("gif", "togif"): _deliver_extras(chat_id, job_id, meta, lang)
        db.update_job(job_id, status="done")
        buttons = [[{"text": tr(lang, "settings_button"), "callback_data": "set:open"}, {"text": tr(lang, "language_button"), "callback_data": "langmenu"}]]
        if fmt != "togif":
            size_ok = (path.stat().st_size <= TELEGRAM_LIMIT) if path is not None else (cached["filesize"] <= TELEGRAM_LIMIT)
            if size_ok and has_video and dur is not None and dur < CONVERT_MAX_SECONDS:
                buttons.append([{"text": tr(lang, "convert_to_gif"), "callback_data": f"togif:{job_id}"}])
        if status_message_id:
            if kind == "widget":
                # The done widget is header + green bar only: no status
                # line, no filename, and the URL caption (which identified
                # the job while it was downloading) is cleared, so the
                # finished view is clean. The buttons ride on the same
                # message via editMessageReplyMarkup (a widget message
                # keeps its markup separate from its chat state).
                set_status(chat_id, status_message_id, kind, "done", tr(lang, "done_widget"), 100)
                edit_caption(chat_id, status_message_id, "")
                try: tg("editMessageReplyMarkup", chat_id=chat_id, message_id=status_message_id, reply_markup=json.dumps({"inline_keyboard": buttons}))
                except Exception: pass
            else:
                edit_text(chat_id, status_message_id, tr(lang, "done", title=meta.get("title","")), reply_markup={"inline_keyboard": buttons})
    except DownloadError as e:
        log.error("job %s failed (DownloadError): %r", job_id, e)
        err = _err_text(e)
        db.update_job(job_id, status="failed", error=err)
        if status_message_id and kind == "widget": set_status(chat_id, status_message_id, kind, "failed", tr(lang, "failed", error=err))
        _t, _pm = _fail_text(lang, tr(lang, "failed", error=err)); send_text(chat_id, _t, parse_mode=_pm)
    except Exception as e:
        log.error("job %s failed (%s): %r", job_id, type(e).__name__, e)
        db.update_job(job_id, status="failed", error=_err_text(e)[:500])
        if status_message_id and kind == "widget": set_status(chat_id, status_message_id, kind, "failed", tr(lang, "failed_generic"))
        _t, _pm = _fail_text(lang, tr(lang, "failed_generic")); send_text(chat_id, _t, parse_mode=_pm)
    finally:
        shutil.rmtree(DOWNLOAD_DIR/job_id, ignore_errors=True)

def _fail_and_notify(job, reason):
    try: db.update_job(job["id"], status="failed", error=reason[:500])
    except Exception: pass
    try:
        mid, kind = job.get("status_message_id"), job.get("status_kind") or "text"
        if mid and kind == "widget":
            set_status(job["chat_id"], mid, kind, "failed", tr(job.get("lang") or "en", "failed_generic"))
    except Exception: pass
    try: send_text(job["chat_id"], tr(job.get("lang") or "en", "failed_generic"))
    except Exception: pass
    shutil.rmtree(DOWNLOAD_DIR/job["id"], ignore_errors=True)

def on_job_failure(rq_job, connection, exc_type, exc_value, tb):
    """RQ failure callback: fires when a job crashes or hits JOB_TIMEOUT.
    Without it, a timeout-killed job left the DB row in 'downloading'
    forever and the user was never told — the bot looked frozen."""
    try:
        jid = rq_job.args[0]
        job = db.get_job(jid)
        if job and job["status"] not in ("done", "failed"):
            reason = "timeout" if exc_type and "Timeout" in getattr(exc_type, "__name__", "") else (str(exc_value) or getattr(exc_type, "__name__", "") or "worker error")
            log.error("rq job %s failed: %s: %r", jid, getattr(exc_type, "__name__", "?"), exc_value)
            _fail_and_notify(job, reason or "worker error")
    except Exception:
        pass

def reconcile_stale() -> int:
    """Watchdog entrypoint: fail jobs stuck active beyond timeout + grace."""
    stale = db.stale_active_jobs(JOB_TIMEOUT + 300)
    for job in stale:
        _fail_and_notify(job, "timeout (watchdog)")
    return len(stale)

def _deliver_extras(chat_id, job_id, meta, lang):
    """User-requested extras: the video's full description and its
    subtitles (fa/en incl. auto-captions), sent after the file itself.
    Best-effort only — a failure here never fails the job."""
    desc = (meta.get("description") or "").strip()
    if len(desc) > 30:
        try:
            header = tr(lang, "description")
            if len(desc) <= 3500:
                send_text(chat_id, f"{header}\n\n{desc}")
            else:
                f = Path(DOWNLOAD_DIR) / job_id / "description.txt"
                f.write_text(desc, encoding="utf-8")
                send_document_file(chat_id, f, header)
        except Exception:
            pass
    for sub in meta.get("subtitles") or []:
        try:
            send_document_file(chat_id, Path(sub), "")
        except Exception:
            pass

def _fail_text(lang, text):
    """Failure message + sponsor block (HTML) when a sponsor is
    active — failed downloads count as sponsor impressions too
    (Reza 2026-12-20). Returns (text, parse_mode)."""
    block = sponsor_block(lang)
    if not block:
        return text, None
    import html as _html
    return _html.escape(text) + "\n\n" + block, "HTML"

def broadcast_job(owner_chat_id, from_chat_id, message_id, status_message_id, lang="en"):
    """Owner broadcast: copy one message to every known user.
    Paced (~15/s) to stay under Telegram flood limits; a 429 pauses the
    loop briefly. Reports progress + a final tally to the owner."""
    import time as _time
    ids = db.all_user_ids()
    ok = blocked = failed = 0
    for i, uid in enumerate(ids):
        if uid == owner_chat_id:
            continue
        try:
            copy_message(uid, from_chat_id, message_id); ok += 1
        except Exception as e:
            s = str(e).lower()
            if "forbidden" in s or "blocked" in s: blocked += 1
            elif "429" in s or "too many" in s:
                _time.sleep(5)
                try: copy_message(uid, from_chat_id, message_id); ok += 1
                except Exception: failed += 1
            else: failed += 1
        if (i + 1) % 300 == 0 and status_message_id:
            try: edit_text(owner_chat_id, status_message_id,
                           tr(lang, "broadcast_progress", ok=ok, blocked=blocked, failed=failed, n=len(ids)))
            except Exception: pass
        _time.sleep(0.07)
    send_text(owner_chat_id, tr(lang, "broadcast_done", ok=ok, blocked=blocked, failed=failed))
