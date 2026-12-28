"""Donation payment methods + the support block appended to every
delivered file's caption (2026-12-16).

The block sits under the footer: a visible header line, an optional
collective-funding progress line, then a collapsed Telegram
expandable blockquote with all 9 payment addresses in <code> for
tap-to-copy. It travels with forwards, so every shared file carries
the support ask. The owner sets the progress with /setprogress;
with no goal set, the progress line is omitted.

NOTE: app/i18n.py's donate_text (the /donate message) mirrors these
same addresses in prose form — keep the two in sync when an address
changes."""
import html, json, re, time
from . import db
from .i18n import t as tr

# (label, address) — short ticker labels only, so all 9 fit the
# 1024-char caption limit alongside the title and footer. The bank
# card is last; its label is localized (support_card_label), hence
# None here.
PAYMENT_METHODS = [
    ("TON", "UQBF_lHUaChxVW1ALJOXAAxTezTh0wdnDpPPfYeHxghbaHir"),
    ("EVM", "0x07b52D276215E77962F3C994B1C5c5E829D88231"),
    ("SOL", "DcKQymDJstLBWZjLNrdFibtmGgax4YkJM52pmM2Si42G"),
    ("BTC", "bc1plw30ju7p042yevgrdrjf27apskfpyczmf2g743u7e53wgurk4xhsjwczk3"),
    ("LTC", "ltc1pq3gp6fsf7v4spph3dkz8jlml0cvw2g4l699qwzvsxkqmh4twm0lqc8yszu"),
    ("BCH", "qp09n7y2564urmc6ucrf80hvr8gv668gwckp0xxuq7"),
    ("DOGE", "DBnhm3h44wDZCpMvBHULbwG87iMi2uf7gt"),
    ("TRX", "TGn5EoNHrLDdG57VvxH99V9HX6iQesbQac"),
    (None, "6219 8618 0808 5970"),
]

CAPTION_LIMIT = 1000  # parsed chars; Telegram's caption cap is 1024

def progress_line(lang):
    """The collective-funding line, or None when no goal is set.
    Read from kv at call time so workers pick up /setprogress
    changes without a restart."""
    try:
        goal = int(db.get_kv("support_goal") or 0)
        raised = int(db.get_kv("support_raised") or 0)
    except (TypeError, ValueError):
        return None
    if goal <= 0:
        return None
    return tr(lang, "support_progress", raised=f"{raised:,}", goal=f"{goal:,}")

def active_sponsors():
    """Unexpired sponsors from kv `sponsors` (JSON list of
    {name, tagline, handle, until}). Owner-managed via /addsponsor;
    read at call time so workers pick changes up without a restart,
    and expired entries hide themselves so a trial cannot overrun."""
    try:
        items = json.loads(db.get_kv("sponsors") or "[]")
    except (TypeError, ValueError):
        return []
    now = time.time()
    return [s for s in items if isinstance(s, dict) and s.get("name")
            and s.get("handle") and float(s.get("until") or 0) > now]

def sponsor_block(lang):
    """Sponsor block (HTML, design 2 chosen by Reza 2026-12-28):
    bold header + subtitle, divider lines, one 🔹 entry per sponsor
    (bold name — tagline / @handle or link), contact line last.
    None when no sponsor is active. Sponsor text is owner-entered
    but still escaped."""
    sponsors = active_sponsors()
    if not sponsors:
        return None
    rows = []
    for s in sponsors:
        head = "🔹 <b>" + html.escape(s["name"]) + "</b>"
        if s.get("tagline"):
            head += " — " + html.escape(s["tagline"])
        handle = s["handle"]
        if handle.startswith(("http://", "https://")):
            # Sponsor gave a link instead of an @id (2026-12-21):
            # show it as a tappable link.
            rows.append(head + "\n" + f'<a href="{html.escape(handle, quote=True)}">'
                        + html.escape(handle) + "</a>")
        else:
            rows.append(head + "\n" + html.escape(handle))
    divider = "➖" * 8
    return (tr(lang, "sponsor_header") + "\n" + divider + "\n"
            + "\n\n".join(rows) + "\n" + divider + "\n"
            + tr(lang, "sponsor_contact"))

def support_block(lang):
    """Header + optional progress + collapsed address list (HTML).
    Everything here is ours (i18n strings, fixed addresses) — no
    user-controlled text, safe under HTML parse mode."""
    lines = [tr(lang, "support_block_header")]
    progress = progress_line(lang)
    if progress:
        lines.append(progress)
    rows = [f"{label or tr(lang, 'support_card_label')}\n<code>{addr}</code>"
            for label, addr in PAYMENT_METHODS]
    lines.append("<blockquote expandable>" + "\n\n".join(rows) + "</blockquote>")
    return "\n".join(lines)

def _parsed_len(html_text):
    """Length Telegram counts against the caption cap: tags stripped,
    entities unescaped."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", html_text)))

def share_url(token):
    return f"https://t.me/FileFromLinkBot?start={token}"

def build_caption(title, lang, share_token=None):
    """HTML caption for a delivered file: title, footer, optional
    share-link section, support block. The title is the only
    user-controlled part and is escaped; it is truncated (never the
    footer, share line or block) so the parsed length stays within
    CAPTION_LIMIT."""
    # 2026-12-21 (Reza): no footer line and no share link in the
    # caption — sharing is a green inline button under the file.
    # 2026-12-21 (Reza): donation block removed from the caption so
    # sponsors stand out; /donate and the support button remain.
    tail = sponsor_block(lang) or ""
    title = (title or "").strip()
    if re.fullmatch(r"Video by .+", title):
        title = ""  # X extractor placeholder title, not a real title
    if not title:
        return tail
    if not tail:
        budget = CAPTION_LIMIT
        if len(title) > budget:
            title = title[:budget - 1].rstrip() + "…"
        return html.escape(title)
    budget = CAPTION_LIMIT - _parsed_len(tail) - 2  # blank line after title
    if len(title) > budget:
        title = title[:max(0, budget - 1)].rstrip() + "…"
    return f"{html.escape(title)}\n\n{tail}"


def share_button(lang, token):
    """Green inline share button (Bot API style=success) carrying the
    share link, attached under the delivered file."""
    if not token:
        return None
    # t.me/share/url opens Telegram's native share picker (choose a
    # chat/person) instead of restarting the bot in the same chat.
    import urllib.parse
    link = share_url(token)
    text = tr(lang, "share_text")
    url = ("https://t.me/share/url?url=" + urllib.parse.quote(link, safe="")
           + "&text=" + urllib.parse.quote(text, safe=""))
    return {"inline_keyboard": [[{
        "text": tr(lang, "share_button"),
        "url": url,
        "style": "success",
    }]]}
