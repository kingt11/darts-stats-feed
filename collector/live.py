#!/usr/bin/env python3
"""Live Discord updates for the PDC World Darts Championship.

Run every 15 minutes by a timer. Spends an API call only when a match is due or in play:
  - no schedule cached for today (UTC)          -> poll
  - a cached match has started and isn't closed -> poll
  - otherwise                                   -> skip, no call

On a poll: posts a result card for each newly completed match, a wrap-up when a session ends,
and merges the results into stats.json (commit + push), so the public feed stays current.

Config (same mode-600 env file as the collector): DISCORD_WEBHOOK_URL, plus the collector's keys.
Bets (optional, never in git): ~/.config/darts-collector/bets.json
  {"bets": [{"player": "Luke Littler", "stake": 45, "note": "outright"}, ...]}

Usage: live.py [--dry-run] [--force]
"""
import json
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests

import darts_collector as dc
import discord_cards as cards  # embeds→cards migration; switch: CARD_MODE=card|embed in the env file

cards.LOG_FILE = dc.STATE_DIR / "cards.log"

STATE = dc.STATE_DIR / "live.json"
BETS = Path(dc.os.path.expanduser("~/.config/darts-collector/bets.json"))
LIVE_CAP = 800  # stop live polling here; leaves room under the collector's 900 cap
GREEN, RED, GOLD, GREY = 0x2ECC71, 0xE74C3C, 0xF1C40F, 0x95A5A6


def load_state():
    if STATE.exists():
        return json.loads(STATE.read_text())
    return {"posted": [], "wraps": [], "schedule": {}, "warned_cap": False}


def save_state(s):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=1))
    tmp.replace(STATE)


def load_bets():
    if not BETS.exists():
        return {}
    return {dc.fold(b["player"]): b for b in json.loads(BETS.read_text()).get("bets", [])}


def should_poll(state, now):
    sched = state.get("schedule", {})
    if sched.get("date") != now.date().isoformat():
        return True, "no schedule cached for today"
    for e in sched.get("events", []):
        start = datetime.fromisoformat(e["start"])
        if start <= now and e["status"] not in dc.DONE and e["status"] not in ("cancelled", "postponed"):
            return True, "match due or in play"
    return False, "nothing in play"


def session_key(m):
    start = datetime.fromisoformat(m["start_time"].replace("Z", "+00:00"))
    return f"{start.date()} {'afternoon' if start.hour < 17 else 'evening'}"


def fmt(v, nd=2):
    if v is None:
        return "–"
    return f"{v:.{nd}f}" if isinstance(v, float) else str(v)


def highlights(m, prev_leaders):
    out = []
    best = {
        "average_3_darts": max((x["value"] for x in prev_leaders.get("highest_match_averages", [])), default=0),
        "highest_checkout": max((x["value"] for x in prev_leaders.get("highest_checkouts", [])), default=0),
    }
    sides = [(m[side], m.get(f"{side}_stats") or {}, side) for side in ("winner", "loser")]
    for key, label, fmt_v, good in (("average_3_darts", "average", lambda v: f"{v:.2f}", 100),
                                    ("highest_checkout", "checkout", str, 150)):
        vals = sorted(((s.get(key), p) for p, s, _ in sides if s.get(key)), reverse=True)
        for i, (v, p) in enumerate(vals):
            if i == 0 and v > best[key]:  # only the higher value in this match can be a record
                out.append(f"🏆 New tournament-best {label}: {p} {fmt_v(v)}")
            elif v >= good:
                out.append(("💯 " if key == "average_3_darts" else "🔥 ") + f"{p} {'averaged' if key == 'average_3_darts' else 'checked out'} {fmt_v(v)}")
    for p, s, side in sides:
        n180 = s.get("scores_180s")
        if n180 and n180 >= 8:
            out.append(f"🎯 {p} hit {n180} 180s" + (" in defeat" if side == "loser" else ""))
    return out


def bet_lines(m, bets):
    out = []
    w, l = bets.get(dc.fold(m["winner"])), bets.get(dc.fold(m["loser"]))
    if w:
        out.append(f"✅ Your bet **{m['winner']}** is through ({w.get('note', 'outright')}, ${w.get('stake', '?')})")
    if l:
        out.append(f"❌ Your bet **{m['loser']}** is out ({l.get('note', 'outright')}, ${l.get('stake', '?')})")
    return out


def card(m, bets, prev_leaders):
    mine = bet_lines(m, bets)
    color = GREY
    if mine:
        color = RED if bets.get(dc.fold(m["loser"])) else GREEN
    hl = highlights(m, prev_leaders)
    if hl and not mine:
        color = GOLD
    ws, ls = m.get("winner_stats") or {}, m.get("loser_stats") or {}
    legs = " · ".join(f"{a}-{b}" for a, b in (m.get("sets") or []))

    desc = "\n".join(mine + hl + ([f"Sets (legs, {short(m['winner'])} first): {legs}"] if legs else []))
    desc += "\n" + stat_table(m, ws, ls)
    return {
        "title": f"{m['round']} · {m['winner']} {m['score_sets']} {m['loser']}",
        "description": desc,
        "color": color,
        "footer": {"text": "Sportradar"},
    }


def short(name, width=10):
    """Surname for a column header: 'Jeffrey de Zwaan' -> 'de Zwaan'."""
    parts = name.split()
    sur = " ".join(parts[1:]) if len(parts) > 1 else name
    return sur if len(sur) <= width else sur[: width - 1] + "."


STAT_ROWS = [
    ("3-dart avg", "average_3_darts", 2),
    ("180s", "scores_180s", 0),
    ("140+", "scores_140s_plus", 0),
    ("100+", "scores_100s_plus", 0),
    ("High finish", "highest_checkout", 0),
    ("Checkout %", "checkout_percentage", 1),
    ("Ton+ finish", "checkouts_100s_plus", 0),
]


def stat_table(m, ws, ls):
    """Monospace table, one column per player, so each number sits under its player (same on phone and desktop)."""
    lw, cw = 11, 10
    lines = [f"{'':<{lw}} {short(m['winner']):>{cw}} {short(m['loser']):>{cw}}"]
    for label, key, nd in STAT_ROWS:
        a, b = ws.get(key), ls.get(key)
        if a is None and b is None:
            continue
        lines.append(f"{label:<{lw}} {fmt_n(a, nd):>{cw}} {fmt_n(b, nd):>{cw}}")
    return "```\n" + "\n".join(lines) + "\n```"


def fmt_n(v, nd):
    if v is None:
        return "–"
    return f"{v:.{nd}f}" if nd else str(int(v))


def wrap_card(key, matches, leaders):
    def best(field):
        rows = [(s.get(field), m[side]) for m in matches for side in ("winner", "loser")
                for s in [m.get(f"{side}_stats") or {}] if s.get(field) is not None]
        return max(rows) if rows else (None, None)
    a, ap = best("average_3_darts")
    h, hp = best("highest_checkout")
    n, np_ = best("scores_180s")
    total = sum((m.get(f"{side}_stats") or {}).get("scores_180s") or 0 for m in matches for side in ("winner", "loser"))
    day, part = key.split(" ")
    when = datetime.fromisoformat(day).strftime("%b %-d")
    lines = [
        f"Best average: {ap} {fmt(a)}" if a is not None else None,
        f"Best checkout: {hp} {h}" if h else None,
        f"Most 180s: {np_} ({n})" if n else None,
        f"180s this session: {total} · tournament: {leaders.get('total_180s', '–')}",
    ]
    return {
        "title": f"Session wrap · {when} {part} · {len(matches)} matches",
        "description": "\n".join(x for x in lines if x),
        "color": 0x3498DB,
    }


def post(url, embeds, dry):
    if dry:
        print(json.dumps(embeds, indent=1, ensure_ascii=False))
        return
    cfg = dc.load_env()
    if cards.card_mode("darts-live", config=cfg) == "card":
        cs = [c for e in embeds for c in cards.embed_to_cards(e)]
        res = cards.send_or_fallback("darts-live", cs, route="webhook", webhook_url=url, config=cfg,
                                     fallback=lambda: post_embed(url, embeds))
        if res["route"] == "failed":  # outcome unknown: same as a failed post, next run retries
            dc.log("discord card outcome unknown; will retry next run")
            sys.exit(dc.EXIT_API)
        return
    post_embed(url, embeds)


def post_embed(url, embeds):
    """Legacy path (unchanged): embeds via the webhook, with 429 retries. Fallback until the soak ends."""
    for _ in range(3):
        r = requests.post(url, params={"wait": "true"}, json={"embeds": embeds}, timeout=20)
        if r.status_code == 429:
            time.sleep(float(r.json().get("retry_after", 2)))
            continue
        if r.status_code >= 300:
            dc.log(f"discord post failed: HTTP {r.status_code}")  # never log the URL
            sys.exit(dc.EXIT_API)
        return
    dc.log("discord rate limited, giving up this run")
    sys.exit(dc.EXIT_API)


def main():
    dry, force = "--dry-run" in sys.argv, "--force" in sys.argv
    cfg = dc.load_env()
    url = cfg.get("DISCORD_WEBHOOK_URL")
    season = cfg.get("SEASON_ID")
    if not url or not season:
        dc.log("DISCORD_WEBHOOK_URL and SEASON_ID must be set")
        sys.exit(dc.EXIT_CONFIG)
    today_et = datetime.now(dc.ET).date()
    if not force and (today_et in dc.CHRISTMAS or today_et > dc.LAST_PLAY_DAY):
        return

    state = load_state()
    now = datetime.now(timezone.utc)
    go, why = should_poll(state, now)
    if not go and not force:
        return  # silent: runs every 15 min

    c = dc.Client(cfg)
    if c.calls_30d() >= LIVE_CAP:
        dc.log(f"live cap reached ({LIVE_CAP} calls in 30 days); live posts paused, nightly collector continues")
        if not state.get("warned_cap") and not dry:
            post(url, [{"title": "Live updates paused", "description": "API budget for live polling is used up. Nightly stats still update.", "color": GREY}], dry)
            state["warned_cap"] = True
            save_state(state)
        return

    summaries = c.get(f"/schedules/{now.date().isoformat()}/summaries.json").get("summaries", [])
    ours = [s for s in summaries
            if ((s.get("sport_event", {}).get("sport_event_context") or {}).get("season") or {}).get("id") == season]
    state["schedule"] = {
        "date": now.date().isoformat(),
        "events": [{"id": s["sport_event"]["id"], "start": s["sport_event"]["start_time"],
                    "status": s.get("sport_event_status", {}).get("status")} for s in ours],
    }

    aliases, unmatched = dc.load_aliases(), set()
    done = [m for m in (dc.normalize(s, aliases, unmatched) for s in ours) if m]
    new = [m for m in done if m["sport_event_id"] not in state["posted"]]
    new.sort(key=lambda m: m["start_time"])

    repo = Path(dc.os.path.expanduser(cfg.get("REPO_DIR", "")))
    stats_path = repo / "stats.json"
    prev = json.loads(stats_path.read_text()) if stats_path.exists() else {}
    prev_leaders = prev.get("leaders", {})
    bets = load_bets()

    for m in new:
        post(url, [card(m, bets, prev_leaders)], dry)
        # later cards in the same run compare against the updated bests
        prev_leaders = dc.leaders((prev.get("matches") or []) + [x for x in new if x["start_time"] <= m["start_time"]])
        if not dry:
            state["posted"].append(m["sport_event_id"])
            save_state(state)

    git = "no change"
    if new and not dry and (repo / ".git").exists():
        dc.write_stats(repo, done)
        git = dc.git_push(repo)

    # session wrap-ups: every match of the session closed and posted
    sessions = {}
    for s in ours:
        st = s.get("sport_event_status", {}).get("status")
        if st in ("cancelled", "postponed"):
            continue
        key = session_key({"start_time": s["sport_event"]["start_time"]})
        sessions.setdefault(key, []).append(s["sport_event"]["id"])
    by_id = {m["sport_event_id"]: m for m in done}
    leaders_now = json.loads(stats_path.read_text()).get("leaders", {}) if stats_path.exists() else {}
    for key, ids in sorted(sessions.items()):
        if key in state["wraps"] or not all(i in by_id and i in state["posted"] for i in ids):
            continue
        post(url, [wrap_card(key, [by_id[i] for i in ids], leaders_now)], dry)
        if not dry:
            state["wraps"].append(key)

    if not dry:
        save_state(state)
    dc.log(f"live: {why}; calls 30d {c.calls_30d()}/{LIVE_CAP}; {len(ours)} matches today, "
           f"{len(new)} posted; git: {git}")


if __name__ == "__main__":
    main()
