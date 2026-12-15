# VENDORED COPY of discord_cards.py (public-safe: private defaults removed). This repo uses route="webhook" only.
# Don't edit here: change the source, run its tests, then re-copy with the private defaults stripped.
# Switch: CARD_MODE=card|embed in the collector env file; log: STATE_DIR/cards.log.
"""discord_cards.py: send Discord *cards* (Components V2) instead of legacy embeds.

DISCORD_CARDS_VERSION = "1.0.0"  (vendored copies in ~/projects carry this header; keep them in sync)


Two routes:
  "ernest"   post as Ernest's bot through the OpenClaw gateway (`openclaw gateway call message.action`)
             with Discord-native components. Gives Ernest's identity *and* accent colour.
             (`presentation.tone` is ignored by the Discord plugin, so plain presentation has no colour.)
  "webhook"  post Components V2 straight to a Discord webhook (flags=32768, ?with_components=true).

Typical use from a sender script:

    import discord_cards as dc
    cards = dc.embed_to_cards(embed, image="/tmp/chart.png")       # or dc.build_cards(...)
    res = dc.send_or_fallback("portfolio-context", cards,
                              fallback=lambda: old_embed_send(embed))

`send_or_fallback` reads the per-sender switch (card_mode.json next to this file, default "embed"):
  embed → calls `fallback()` only (today's behaviour);
  card  → sends cards; on a *definite* failure before anything was posted, calls `fallback()` once.
          On an *ambiguous* failure (timeout after submit) it does NOT fall back, to avoid double posts.

Stdlib only. Never logs webhook URLs (see `redact`).
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

DISCORD_CARDS_VERSION = "1.0.0"

# ---------------------------------------------------------------- constants
TONES = {  # same values as the old embed colours in send_embed.py
    "danger": 0xE74C3C,
    "warning": 0xF1C40F,
    "success": 0x2ECC71,
    "info": 0x3498DB,
    "neutral": 0x95A5A6,
}
CARD_TEXT_BUDGET = 3500   # Discord rejected ~3,980 chars in one card, accepted ~3,600 (spike 2026-12-15)
TEXT_BLOCK_LIMIT = 1900   # one text display; Discord's hard cap is 2,000 (OpenClaw allows 1,997)
MAX_COMPONENTS = 40       # Discord cap per message, nested components included

ERNEST_ACCOUNT = "ernest"
ERNEST_CHAT = ""   # default target for the gateway route; unused in this repo (webhook route only)
ERNEST_WORKSPACE = Path(os.path.expanduser("~/.openclaw/workspace-ernest"))
MEDIA_STAGING = ERNEST_WORKSPACE / "tmp" / "cards"   # gateway only attaches files under the agent workspace
LOG_FILE = ERNEST_WORKSPACE / "data" / "cards" / "cards.log"
MODE_FILE = Path(__file__).with_name("card_mode.json")
UA = "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"  # Cloudflare blocks urllib's UA

_WEBHOOK_RE = re.compile(r"https://(?:\w+\.)?discord(?:app)?\.com/api/webhooks/\S+")


def redact(text) -> str:
    """Remove webhook URLs (credentials) from any text before it is logged or raised."""
    return _WEBHOOK_RE.sub("[webhook-redacted]", str(text))


# ---------------------------------------------------------------- model
@dataclass
class Card:
    title: str
    color: int = TONES["neutral"]
    blocks: list = field(default_factory=list)   # {"type":"text","text":..} | {"type":"separator"} | {"type":"link","label":..,"url":..}
    footer: str | None = None
    image: str | None = None                      # local file path (attached) or http(s) URL
    more_images: list = field(default_factory=list)  # webhook route only: extra gallery items (local paths or URLs)

    def text_size(self) -> int:
        n = len(self.title) + len(self.footer or "")
        for b in self.blocks:
            n += len(b.get("text", "")) + len(b.get("label", ""))
        return n


def tone_color(tone) -> int:
    """'danger' / 0xE74C3C / '#E74C3C' → int colour. Unknown names fall back to neutral."""
    if isinstance(tone, int):
        return tone
    if isinstance(tone, str) and tone.startswith("#"):
        return int(tone[1:], 16)
    return TONES.get(str(tone).lower(), TONES["neutral"])


def _split_text(text: str, limit: int = TEXT_BLOCK_LIMIT) -> list[str]:
    """Split text into chunks ≤ limit, preferring line breaks, never dropping characters."""
    if len(text) <= limit:
        return [text]
    out, cur = [], ""
    for line in text.split("\n"):
        while len(line) > limit:             # a single very long line: hard-split
            if cur:
                out.append(cur)
                cur = ""
            out.append(line[:limit])
            line = line[limit:]
        cand = f"{cur}\n{line}" if cur else line
        if len(cand) > limit:
            out.append(cur)
            cur = line
        else:
            cur = cand
    if cur:
        out.append(cur)
    return out


def build_cards(title: str, tone="neutral", *, sections=(), footer=None, image=None, links=()) -> list[Card]:
    """Build one or more cards. `sections` are strings (text blocks) or None (a divider).

    Splits into several cards when the text exceeds CARD_TEXT_BUDGET. The title repeats with "(2/3)" etc.;
    the image goes on the first card, links and footer on the last.
    """
    color = tone_color(tone)
    blocks: list[dict] = []
    for s in sections:
        if s is None:
            blocks.append({"type": "separator"})
        elif str(s).strip():
            blocks.extend({"type": "text", "text": t} for t in _split_text(str(s)))
    link_blocks = [{"type": "link", "label": l[0], "url": l[1]} for l in links]

    reserve = len(title) + 8 + len(footer or "") + sum(len(l["label"]) for l in link_blocks)
    pages: list[list[dict]] = [[]]
    used = 0
    for b in blocks:
        size = len(b.get("text", ""))
        if pages[-1] and (used + size + reserve > CARD_TEXT_BUDGET or len(pages[-1]) >= MAX_COMPONENTS - 8):
            pages.append([])
            used = 0
        pages[-1].append(b)
        used += size
    # drop separators left dangling at page edges
    pages = [[b for i, b in enumerate(p) if not (b["type"] == "separator" and (i == 0 or i == len(p) - 1))] for p in pages]

    n = len(pages)
    cards = []
    for i, p in enumerate(pages):
        cards.append(Card(
            title=title if n == 1 else f"{title} ({i + 1}/{n})",
            color=color,
            blocks=p + (link_blocks if i == n - 1 else []),
            footer=footer if i == n - 1 else None,
            image=image if i == 0 else None,
        ))
    return cards


# ---------------------------------------------------------------- embed → card
def _footer_from_embed(embed: dict) -> str | None:
    parts = []
    ft = (embed.get("footer") or {}).get("text")
    if ft:
        parts.append(ft)
    ts = embed.get("timestamp")
    if ts:
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            parts.append(f"<t:{int(dt.timestamp())}:f>")
        except ValueError:
            parts.append(str(ts))
    return " · ".join(parts) or None


def embed_to_cards(embed: dict, *, image: str | None = None) -> list[Card]:
    """Convert one legacy embed dict into card(s) (mapping table in the migration plan).

    title → title; url → link button; description → text; fields → "**name:** value" lines
    (inline runs packed into one block); footer + timestamp → small footer line; color → accent;
    image.url → image (unless `image` given: a local chart path); author → small line above; thumbnail → dropped.
    """
    sections: list = []
    author = (embed.get("author") or {}).get("name")
    if author:
        sections.append(f"-# {author}")
    if embed.get("description"):
        sections.append(embed["description"])
    fields = embed.get("fields") or []
    if fields:
        if sections:
            sections.append(None)
        run: list[str] = []
        for f in fields:
            name, value = str(f.get("name", "")).strip(), str(f.get("value", "")).strip()
            if f.get("inline") and "\n" not in value:
                run.append(f"**{name}:** {value}" if name and name != "​" else value)
            else:
                if run:
                    sections.append("\n".join(run))
                    run = []
                sections.append(f"**{name}**\n{value}" if name and name != "​" else value)
        if run:
            sections.append("\n".join(run))
    img = image
    if not img:
        url = (embed.get("image") or {}).get("url")
        if url and not url.startswith("attachment://"):
            img = url
    links = [("Open", embed["url"])] if embed.get("url") else []
    color = embed.get("color")
    return build_cards(
        embed.get("title") or "Update",
        color if isinstance(color, int) else "neutral",
        sections=sections, footer=_footer_from_embed(embed), image=img, links=links,
    )


# ---------------------------------------------------------------- renderers
def _is_url(s: str | None) -> bool:
    return bool(s) and s.startswith(("http://", "https://"))


def to_openclaw_components(card: Card, attachment_name: str | None = None) -> dict:
    """OpenClaw Discord `components` spec (used by the gateway `message.action` route)."""
    blocks: list[dict] = []
    links = []
    for b in card.blocks:
        if b["type"] == "text":
            blocks.append({"type": "text", "text": b["text"]})
        elif b["type"] == "separator":
            blocks.append({"type": "separator", "divider": True})
        elif b["type"] == "link":
            links.append({"label": b["label"], "url": b["url"]})
    if card.image:  # chart below the text, above links/footer
        url = card.image if _is_url(card.image) else f"attachment://{attachment_name or Path(card.image).name}"
        blocks.append({"type": "media-gallery", "items": [{"url": url}]})
    if links:
        blocks.append({"type": "actions", "buttons": links[:5]})
    if card.footer:
        blocks.append({"type": "separator", "divider": True})
        blocks.append({"type": "text", "text": f"-# {card.footer}"})
    return {"text": f"## {card.title}", "container": {"accentColor": f"#{card.color:06X}"}, "blocks": blocks}


def to_webhook_payload(card: Card, attachment_name: str | None = None, username: str | None = None) -> dict:
    """Raw Discord Components V2 message body for a webhook POST."""
    inner: list[dict] = [{"type": 10, "content": f"## {card.title}"}]
    links = []
    for b in card.blocks:
        if b["type"] == "text":
            inner.append({"type": 10, "content": b["text"]})
        elif b["type"] == "separator":
            inner.append({"type": 14, "divider": True, "spacing": 1})
        elif b["type"] == "link":
            links.append({"type": 2, "style": 5, "label": b["label"][:80], "url": b["url"]})
    imgs = _webhook_images(card, attachment_name)
    if imgs:  # chart(s) below the text, one gallery
        inner.append({"type": 12, "items": [{"media": {"url": u if _is_url(u) else f"attachment://{n}"}} for u, n in imgs]})
    if links:
        inner.append({"type": 1, "components": links[:5]})
    if card.footer:
        inner.append({"type": 14, "divider": True, "spacing": 1})
        inner.append({"type": 10, "content": f"-# {card.footer}"})
    body = {"flags": 32768, "components": [{"type": 17, "accent_color": card.color, "components": inner}]}
    if username:
        body["username"] = username
    local = [n for u, n in imgs if not _is_url(u)]
    if local:
        body["attachments"] = [{"id": i, "filename": n} for i, n in enumerate(local)]
    return body


def _webhook_images(card: Card, attachment_name: str | None = None) -> list[tuple[str, str]]:
    """[(path_or_url, attachment filename)] for the webhook route; local names made unique."""
    out, seen = [], set()
    for i, img in enumerate([card.image, *card.more_images]):
        if not img:
            continue
        name = (attachment_name if i == 0 and attachment_name else Path(img).name) if not _is_url(img) else img
        if not _is_url(img):
            base, n = name, 2
            while name in seen:
                name = f"{Path(base).stem}_{n}{Path(base).suffix}"
                n += 1
            seen.add(name)
        out.append((img, name))
    return out


# ---------------------------------------------------------------- results
class CardSendError(Exception):
    """definite=True: nothing was posted (safe to fall back). False: outcome unknown (don't fall back)."""

    def __init__(self, msg, *, definite: bool, sent_ids=()):
        super().__init__(redact(msg))
        self.definite = definite
        self.sent_ids = list(sent_ids)


_AMBIGUOUS = re.compile(r"time(?:d)?\s*out|timeout|ambigu|unknown whether|ETIMEDOUT|socket hang up", re.I)


# ---------------------------------------------------------------- route: ernest (gateway)
def _openclaw_bin() -> str:
    return shutil.which("openclaw") or os.path.expanduser("~/.npm-global/bin/openclaw")


def _stage_media(path: str) -> Path:
    """Copy a chart into the workspace (gateway refuses /tmp). Prunes stagings older than 7 days."""
    MEDIA_STAGING.mkdir(parents=True, exist_ok=True)
    cutoff = time.time() - 7 * 86400
    for d in MEDIA_STAGING.iterdir():
        try:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d)
        except OSError:
            pass
    dest_dir = MEDIA_STAGING / uuid.uuid4().hex[:12]
    dest_dir.mkdir()
    dest = dest_dir / Path(path).name
    shutil.copy2(path, dest)
    _shrink_if_needed(dest)
    return dest


MAX_IMAGE_SIDE = 2000  # OpenClaw re-encodes images >2048px (PNG→JPEG), which breaks the attachment:// name → Discord 400


def _image_size(path: Path):
    """(width, height) for PNG/JPEG from the header, stdlib only; None if unknown."""
    try:
        with open(path, "rb") as f:
            head = f.read(26)
            if head[:8] == b"\x89PNG\r\n\x1a\n":
                return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
            if head[:2] == b"\xff\xd8":
                f.seek(2)
                while True:
                    marker = f.read(2)
                    if len(marker) < 2 or marker[0] != 0xFF:
                        return None
                    seg_len = int.from_bytes(f.read(2), "big")
                    if marker[1] in (0xC0, 0xC1, 0xC2):
                        f.read(1)
                        h, w = int.from_bytes(f.read(2), "big"), int.from_bytes(f.read(2), "big")
                        return w, h
                    f.seek(seg_len - 2, 1)
    except OSError:
        return None
    return None


def _shrink_if_needed(path: Path) -> None:
    """Downscale a staged image in place so its longest side is ≤ MAX_IMAGE_SIDE (same format and name).
    Uses Pillow if this interpreter has it, else the system python3 (which has Pillow)."""
    size = _image_size(path)
    if not size or max(size) <= MAX_IMAGE_SIDE:
        return
    code = ("import sys; from PIL import Image; p=sys.argv[1]; m=int(sys.argv[2]); im=Image.open(p); "
            "im.thumbnail((m, m), Image.LANCZOS); im.save(p, format=im.format or 'PNG')")
    try:
        import PIL  # noqa: F401
        exe = sys.executable
    except ImportError:
        exe = "/usr/bin/python3"
    try:
        subprocess.run([exe, "-E", "-P", "-c", code, str(path), str(MAX_IMAGE_SIDE)], check=True, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        raise CardSendError(f"image {path.name} is {size[0]}x{size[1]} and could not be downscaled: {e}", definite=True)


def _gateway_send(card: Card, *, target: str, account: str, idem: str, runner=subprocess.run) -> str:
    params = {"to": target, "message": card.title}
    attach = None
    if card.image and not _is_url(card.image):
        staged = _stage_media(card.image)
        params["mediaUrl"] = str(staged)
        attach = staged.name
    params["components"] = to_openclaw_components(card, attach)
    req = {
        "channel": "discord", "action": "send", "accountId": account, "agentId": account,
        "sessionKey": f"agent:{account}:main", "idempotencyKey": idem, "params": params,
    }
    cmd = [_openclaw_bin(), "gateway", "call", "message.action", "--json", "--timeout", "60000",
           "--params", json.dumps(req)]
    try:
        proc = runner(cmd, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        raise CardSendError("gateway call timed out after 90s", definite=False)
    except OSError as e:
        raise CardSendError(f"cannot run openclaw: {e}", definite=True)
    out = (proc.stdout or "").strip()
    try:
        data = json.loads(out) if out else {}
    except json.JSONDecodeError:
        data = {}
    msg_id = _find_message_id(data)
    if msg_id:
        return msg_id
    err = (data.get("error") or {}).get("message") if isinstance(data.get("error"), dict) else data.get("error")
    err = err or (proc.stderr or "").strip()[-400:] or f"exit {proc.returncode}, no message id"
    raise CardSendError(f"gateway send failed: {err}", definite=not _AMBIGUOUS.search(str(err)))


def _find_message_id(data) -> str | None:
    if isinstance(data, dict):
        for k in ("messageId", "primaryPlatformMessageId"):
            v = data.get(k)
            if isinstance(v, str) and v.isdigit():
                return v
        for v in data.values():
            r = _find_message_id(v)
            if r:
                return r
    elif isinstance(data, list):
        for v in data:
            r = _find_message_id(v)
            if r:
                return r
    return None


# ---------------------------------------------------------------- route: webhook
def _multipart(payload: dict, files: list[tuple[str, str]]) -> tuple[bytes, str]:
    """files: [(local path, attachment filename)] → files[0], files[1], …"""
    b = "----cards" + uuid.uuid4().hex
    body = bytearray()
    body += f"--{b}\r\nContent-Disposition: form-data; name=\"payload_json\"\r\nContent-Type: application/json\r\n\r\n".encode()
    body += json.dumps(payload).encode() + b"\r\n"
    for i, (path, name) in enumerate(files):
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        body += f"--{b}\r\nContent-Disposition: form-data; name=\"files[{i}]\"; filename=\"{name}\"\r\nContent-Type: {mime}\r\n\r\n".encode()
        body += Path(path).read_bytes() + b"\r\n"
    body += f"--{b}--\r\n".encode()
    return bytes(body), f"multipart/form-data; boundary={b}"


def _webhook_send(card: Card, *, webhook_url: str, username=None, opener=urllib.request.urlopen) -> str:
    if not webhook_url:
        raise CardSendError("no webhook URL configured", definite=True)
    payload = to_webhook_payload(card, None, username)
    local = [(p, n) for p, n in _webhook_images(card) if not _is_url(p)]
    if local:
        data, ctype = _multipart(payload, local)
    else:
        data, ctype = json.dumps(payload).encode(), "application/json"
    sep = "&" if "?" in webhook_url else "?"
    req = urllib.request.Request(f"{webhook_url}{sep}wait=true&with_components=true", data=data,
                                 headers={"Content-Type": ctype, "User-Agent": UA}, method="POST")
    try:
        with opener(req, timeout=30) as r:
            return str(json.loads(r.read().decode() or "{}").get("id", ""))
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300] if hasattr(e, "read") else ""
        # 4xx: Discord rejected it, nothing posted. 5xx: may or may not have posted.
        raise CardSendError(f"webhook HTTP {e.code}: {body}", definite=400 <= e.code < 500)
    except urllib.error.URLError as e:
        reason = e.reason
        definite = not isinstance(reason, (socket.timeout, TimeoutError)) and not _AMBIGUOUS.search(str(reason))
        raise CardSendError(f"webhook URLError: {reason}", definite=definite)
    except (socket.timeout, TimeoutError) as e:
        raise CardSendError(f"webhook timed out: {e}", definite=False)


# ---------------------------------------------------------------- public send API
def send_cards(cards: list[Card], *, route: str = "ernest", target: str = ERNEST_CHAT,
               account: str = ERNEST_ACCOUNT, webhook_url: str | None = None, username: str | None = None,
               idempotency_prefix: str | None = None, dry_run: bool = False,
               _runner=None, _opener=None) -> list[str]:
    """Send cards in order. Returns message ids. Raises CardSendError (with .sent_ids) on failure."""
    if dry_run:
        for c in cards:
            body = to_openclaw_components(c) if route == "ernest" else to_webhook_payload(c, username=username)
            print(json.dumps(body, indent=1, ensure_ascii=False))
        return []
    # Keep keys unique per run: the gateway caches the result per key, so a reused key replays an old failure.
    prefix = f"{idempotency_prefix}-{uuid.uuid4().hex[:8]}" if idempotency_prefix else uuid.uuid4().hex
    runner = _runner or subprocess.run          # looked up at call time so tests can patch them
    opener = _opener or urllib.request.urlopen
    sent: list[str] = []
    for i, c in enumerate(cards):
        try:
            if route == "ernest":
                mid = _gateway_send(c, target=target, account=account, idem=f"{prefix}-{i}", runner=runner)
            elif route == "webhook":
                mid = _webhook_send(c, webhook_url=webhook_url, username=username, opener=opener)
            else:
                raise CardSendError(f"unknown route {route!r}", definite=True)
        except CardSendError as e:
            # once anything was posted, a fallback would duplicate: report as not definite
            raise CardSendError(str(e), definite=e.definite and not sent, sent_ids=sent)
        sent.append(mid)
    return sent


def card_mode(sender: str, *, config: dict | None = None, mode_file: Path | None = None) -> str:
    """'card' or 'embed' for this sender. Order: env CARD_MODE_<SENDER>, env CARD_MODE,
    config['CARD_MODE'] (e.g. a repo's .env dict), card_mode.json {sender: mode}. Default 'embed'."""
    key = "CARD_MODE_" + re.sub(r"\W", "_", sender).upper()
    for v in (os.environ.get(key), os.environ.get("CARD_MODE"), (config or {}).get("CARD_MODE")):
        if v in ("card", "embed"):
            return v
    path = mode_file or MODE_FILE
    try:
        v = json.loads(Path(path).read_text()).get(sender)
        if v in ("card", "embed"):
            return v
    except (OSError, ValueError, AttributeError):
        pass
    return "embed"


def log_event(sender: str, route: str, outcome: str, detail: str = "", log_file: Path | None = None) -> None:
    line = f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} sender={sender} route={route} outcome={outcome}"
    if detail:
        line += f" {redact(detail)}"
    # stderr only for problems: some cron prompts treat any stderr output as an error (portfolio-context STEP 2)
    if outcome not in ("ok", "switch=embed"):
        print(f"discord_cards: {line}", file=sys.stderr)
    path = log_file if log_file is not None else LOG_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def send_or_fallback(sender: str, cards: list[Card], *, fallback, route: str = "ernest", config: dict | None = None,
                     dry_run: bool = False, log_file: Path | None = None, **send_kw) -> dict:
    """The one call a sender script makes. Returns {"route": "card"|"embed"|"embed-fallback"|"failed", ...}.

    `fallback` is a zero-arg callable that runs the sender's existing (unchanged) embed path; its return
    value is passed through as result["fallback_result"].
    """
    mode = card_mode(sender, config=config)
    if mode == "embed":
        if dry_run:
            return {"route": "embed", "fallback_result": None}
        res = fallback()
        log_event(sender, "embed", "switch=embed", log_file=log_file)
        return {"route": "embed", "fallback_result": res}
    try:
        ids = send_cards(cards, route=route, dry_run=dry_run, **send_kw)
    except CardSendError as e:
        if e.definite:
            log_event(sender, "embed-fallback", "card-failed", str(e), log_file)
            return {"route": "embed-fallback", "error": str(e), "fallback_result": fallback()}
        log_event(sender, route, "ambiguous-no-fallback", f"{e} sent={e.sent_ids}", log_file)
        return {"route": "failed", "error": str(e), "sent_ids": e.sent_ids}
    if not dry_run:
        log_event(sender, route, "ok", "ids=" + ",".join(ids), log_file)
    return {"route": "card", "ids": ids}


def _cli() -> int:
    """Manual test: python3 discord_cards.py --title T --tone info --text "..." [--image p] [--route ernest|webhook] [--dry-run]"""
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--title", required=True)
    ap.add_argument("--tone", default="neutral")
    ap.add_argument("--text", action="append", default=[])
    ap.add_argument("--footer")
    ap.add_argument("--image")
    ap.add_argument("--route", default="ernest", choices=["ernest", "webhook"])
    ap.add_argument("--target", default=ERNEST_CHAT)
    ap.add_argument("--webhook-file", help="file containing the webhook URL (never pass the URL itself)")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    cards = build_cards(a.title, a.tone, sections=a.text, footer=a.footer, image=a.image)
    url = Path(a.webhook_file).read_text().strip() if a.webhook_file else None
    try:
        ids = send_cards(cards, route=a.route, target=a.target, webhook_url=url, dry_run=a.dry_run)
    except CardSendError as e:
        print(f"failed (definite={e.definite}, sent={e.sent_ids}): {e}", file=sys.stderr)
        return 3
    print(json.dumps({"ids": ids}))
    return 0


if __name__ == "__main__":
    sys.exit(_cli())
