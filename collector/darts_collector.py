#!/usr/bin/env python3
"""Sportradar Darts v2 -> stats.json collector for the PDC World Darts Championship.

Usage:
  darts_collector.py probe   # Step 0: confirm the key works, list World Championship seasons (2 calls)
  darts_collector.py run     # fetch season summaries, write stats.json, commit + push (1-2 calls)

Config: env file at $DARTS_ENV or ~/.config/darts-collector/env (mode 600):
  SPORTRADAR_API_KEY=...
  SEASON_ID=sr:season:NNNNNN        (from `probe`)
  REPO_DIR=~/projects/darts_stats  (this checkout)
  ACCESS_LEVEL=trial                (optional)
The key is never printed or logged.
"""
import json
import os
import sys
import time
import unicodedata
import subprocess
from datetime import datetime, timezone, date
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ET = ZoneInfo("America/New_York")
BASE = "https://api.sportradar.com/darts/{level}/v2/en"
STATE_DIR = Path(os.path.expanduser("~/.local/state/darts-collector"))
CALL_LOG = STATE_DIR / "calls.json"
RAW_DUMP = STATE_DIR / "last_season_summaries.json"
HERE = Path(__file__).resolve().parent
ALIASES = HERE / "aliases.json"

CALL_CAP = 900               # hard cap per rolling 30 days (trial default is 1,000)
WINDOW_S = 30 * 24 * 3600
MIN_GAP_S = 1.1              # trial allows 1 request per second
LAST_PLAY_DAY = date(2027, 1, 3)
CHRISTMAS = {date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 26)}

ROUND_MAP = {
    "round_of_128": "R1", "round_of_96": "R1", "round_of_64": "R2", "round_of_32": "R3",
    "round_of_16": "R4", "quarterfinal": "QF", "quarterfinals": "QF",
    "semifinal": "SF", "semifinals": "SF", "final": "Final",
}
DONE = {"closed", "ended"}

EXIT_AUTH, EXIT_QUOTA, EXIT_CONFIG, EXIT_API, EXIT_GIT = 2, 3, 4, 5, 6


def log(msg):
    print(f"{datetime.now(ET):%Y-%m-%d %H:%M ET} {msg}", flush=True)


def load_env():
    path = Path(os.environ.get("DARTS_ENV", os.path.expanduser("~/.config/darts-collector/env")))
    if not path.exists():
        log(f"config missing: {path}")
        sys.exit(EXIT_CONFIG)
    if path.stat().st_mode & 0o077:
        log(f"refusing to run: {path} must be mode 600")
        sys.exit(EXIT_CONFIG)
    cfg = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    if not cfg.get("SPORTRADAR_API_KEY"):
        log("SPORTRADAR_API_KEY not set")
        sys.exit(EXIT_CONFIG)
    return cfg


class Client:
    def __init__(self, cfg):
        self.key = cfg["SPORTRADAR_API_KEY"]
        self.base = BASE.format(level=cfg.get("ACCESS_LEVEL", "trial"))
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.calls = json.loads(CALL_LOG.read_text()) if CALL_LOG.exists() else []
        self.used = 0
        self.last = 0.0

    def _record(self):
        now = time.time()
        self.calls = [t for t in self.calls if now - t < WINDOW_S] + [now]
        tmp = CALL_LOG.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.calls))
        tmp.replace(CALL_LOG)
        self.used += 1

    def calls_30d(self):
        now = time.time()
        return sum(1 for t in self.calls if now - t < WINDOW_S)

    def get(self, path, params=None):
        for attempt in range(4):
            if self.calls_30d() >= CALL_CAP:
                log(f"quota guard: {CALL_CAP} calls in the last 30 days, stopping")
                sys.exit(EXIT_QUOTA)
            wait = MIN_GAP_S - (time.time() - self.last)
            if wait > 0:
                time.sleep(wait)
            self.last = time.time()
            r = requests.get(f"{self.base}{path}", params=params or {},
                             headers={"x-api-key": self.key, "accept": "application/json"}, timeout=30)
            self._record()
            if r.status_code == 200:
                return r.json()
            if r.status_code in (401, 403):
                log(f"auth error {r.status_code} on {path} (key invalid, expired, or Darts not on this key)")
                sys.exit(EXIT_AUTH)
            if r.status_code == 429:
                back = 2 ** (attempt + 1)
                log(f"429 on {path}, backing off {back}s")
                time.sleep(back)
                continue
            if r.status_code >= 500:
                time.sleep(2 ** (attempt + 1))
                continue
            log(f"HTTP {r.status_code} on {path}")
            sys.exit(EXIT_API)
        log(f"gave up on {path} after retries")
        sys.exit(EXIT_API)


# ---------- normalization ----------

def fold(s):
    s = unicodedata.normalize("NFKD", s or "")
    return "".join(c for c in s if not unicodedata.combining(c)).casefold().strip()


def load_aliases():
    if not ALIASES.exists():
        return {}
    return {fold(k): v for k, v in json.loads(ALIASES.read_text()).items() if not k.startswith("_")}


def display_name(raw, aliases):
    """Sportradar uses 'Littler, Luke'. Return 'Luke Littler', then apply the alias map."""
    name = raw or ""
    if name.count(",") == 1:
        last, first = (p.strip() for p in name.split(","))
        name = f"{first} {last}"
    return aliases.get(fold(raw), aliases.get(fold(name), name)), name


def stat(stats, key):
    v = (stats or {}).get(key)
    return v if isinstance(v, (int, float)) else None


def normalize(summary, aliases, unmatched):
    ev = summary.get("sport_event", {})
    st = summary.get("sport_event_status", {})
    if st.get("status") not in DONE or not st.get("winner_id"):
        return None
    comps = {c["id"]: c for c in ev.get("competitors", [])}
    w_id = st["winner_id"]
    l_id = next((cid for cid in comps if cid != w_id), None)
    if w_id not in comps or l_id is None:
        return None

    pstats = {}
    for c in (summary.get("statistics", {}).get("totals", {}).get("competitors", [])):
        pstats[c.get("id")] = c.get("statistics", {})

    def score(cid):
        q = comps[cid].get("qualifier")
        return st.get(f"{q}_score") if q in ("home", "away") else None

    names = {}
    for cid in (w_id, l_id):
        shown, plain = display_name(comps[cid].get("name"), aliases)
        names[cid] = shown
        if shown == plain:
            unmatched.add(plain)

    start = ev.get("start_time")
    day = datetime.fromisoformat(start.replace("Z", "+00:00")).astimezone(ET).date().isoformat() if start else None
    rnd = (ev.get("sport_event_context", {}).get("round", {}) or {}).get("name")
    hc = [x for x in (stat(pstats.get(w_id), "highest_checkout"), stat(pstats.get(l_id), "highest_checkout")) if x]
    ws, ls = score(w_id), score(l_id)

    return {
        "sport_event_id": ev.get("id"),
        "date": day,
        "round": ROUND_MAP.get(rnd, rnd),
        "winner": names[w_id],
        "loser": names[l_id],
        "score_sets": f"{ws}-{ls}" if ws is not None and ls is not None else None,
        "winner_avg": stat(pstats.get(w_id), "average_3_darts"),
        "loser_avg": stat(pstats.get(l_id), "average_3_darts"),
        "winner_180s": stat(pstats.get(w_id), "scores_180s"),
        "loser_180s": stat(pstats.get(l_id), "scores_180s"),
        "high_checkout": max(hc) if hc else None,
        "status": st.get("status"),
        "start_time": start,
        # every numeric stat the feed gives per player (averages, 180s, 140+, 100+, checkouts, checkout %, ...)
        "winner_stats": numeric(pstats.get(w_id)),
        "loser_stats": numeric(pstats.get(l_id)),
        # set-by-set legs, winner first, e.g. [[3,1],[2,3],[3,0]]
        "sets": period_legs(st, comps[w_id].get("qualifier")),
    }


def numeric(stats):
    return {k: v for k, v in (stats or {}).items() if isinstance(v, (int, float)) and not isinstance(v, bool)}


def period_legs(st, w_q):
    out = []
    for p in st.get("period_scores") or []:
        h, a = p.get("home_score"), p.get("away_score")
        if h is None or a is None:
            continue
        out.append([h, a] if w_q == "home" else [a, h])
    return out or None


def leaders(matches):
    """Tournament nuggets computed only from feed values (never estimated)."""
    per = {}
    rows = []
    for m in matches:
        for side, opp in (("winner", "loser"), ("loser", "winner")):
            p, s = m[side], m.get(f"{side}_stats") or {}
            agg = per.setdefault(p, {"player": p, "matches": 0, "won": 0, "180s": 0, "140s_plus": 0,
                                     "100s_plus": 0, "best_avg": None, "best_checkout": None, "_avgs": []})
            agg["matches"] += 1
            agg["won"] += side == "winner"
            for key, src in (("180s", "scores_180s"), ("140s_plus", "scores_140s_plus"), ("100s_plus", "scores_100s_plus")):
                agg[key] += s.get(src) or 0
            a, hc = s.get("average_3_darts"), s.get("highest_checkout")
            if a is not None:
                agg["_avgs"].append(a)
                agg["best_avg"] = max(agg["best_avg"] or 0, a)
                rows.append(("avg", a, p, m[opp], m["date"], m["round"]))
            if hc:
                agg["best_checkout"] = max(agg["best_checkout"] or 0, hc)
                rows.append(("hc", hc, p, m[opp], m["date"], m["round"]))
            if s.get("scores_180s") is not None:
                rows.append(("180", s["scores_180s"], p, m[opp], m["date"], m["round"]))
    players = []
    for agg in per.values():
        avgs = agg.pop("_avgs")
        agg["mean_match_avg"] = round(sum(avgs) / len(avgs), 2) if avgs else None
        players.append(agg)

    def top(kind, n=10):
        r = sorted((x for x in rows if x[0] == kind), key=lambda x: -x[1])[:n]
        return [{"value": v, "player": p, "vs": o, "date": d, "round": rd} for _, v, p, o, d, rd in r]

    total_180s = sum(p["180s"] for p in players)
    return {
        "total_180s": total_180s,
        "matches_with_stats": sum(1 for m in matches if m.get("winner_avg") is not None),
        "highest_match_averages": top("avg"),
        "highest_checkouts": top("hc"),
        "most_180s_in_a_match": top("180"),
        "players_by_180s": sorted(players, key=lambda p: -p["180s"])[:20],
        "players_by_mean_avg": sorted((p for p in players if p["mean_match_avg"]),
                                      key=lambda p: -p["mean_match_avg"])[:20],
    }


# ---------- commands ----------

def probe(cfg):
    c = Client(cfg)
    comps = c.get("/competitions.json").get("competitions", [])
    hits = [x for x in comps if "world championship" in fold(x.get("name"))]
    log(f"key OK. {len(comps)} darts competitions visible; World Championship matches:")
    for x in hits:
        print(f"  {x.get('id')}  {x.get('name')}  ({(x.get('category') or {}).get('name', '')})")
    pdc = [x for x in hits if "pdc" in fold(x.get("name")) or "pdc" in fold((x.get("category") or {}).get("name"))] or hits
    if pdc:
        seasons = c.get(f"/competitions/{pdc[0]['id']}/seasons.json").get("seasons", [])
        log(f"seasons for {pdc[0]['id']}:")
        for s in seasons:
            print(f"  {s.get('id')}  {s.get('name')}  {s.get('start_date')} to {s.get('end_date')}")
        print("Put the 2026/27 season id in the env file as SEASON_ID.")
    log(f"calls this run: {c.used}; last 30 days: {c.calls_30d()}")


def write_stats(repo, matches):
    out = repo / "stats.json"
    old = json.loads(out.read_text()) if out.exists() else {"matches": []}
    by_id = {m["sport_event_id"]: m for m in old.get("matches", []) if m.get("sport_event_id")}
    added = sum(1 for m in matches if m["sport_event_id"] not in by_id)
    changed = added or any(by_id.get(m["sport_event_id"]) != m for m in matches)
    for m in matches:
        by_id[m["sport_event_id"]] = m  # later data (e.g. stats filled in) replaces earlier
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ordered = sorted(by_id.values(), key=lambda m: (m.get("date") or "", m.get("start_time") or ""))
    doc = {
        "generated_at": now,  # updated every successful run: the nightly task's freshness check
        "matches_updated_at": now if changed else old.get("matches_updated_at", now),
        "source": "sportradar",
        "tournament": "PDC World Darts Championship 2026/27",
        "match_count": len(by_id),
        "leaders": leaders(ordered),
        "matches": ordered,
    }
    tmp = out.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(out)
    return added


def git_push(repo):
    def g(*args):
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    g("add", "stats.json")
    if g("diff", "--cached", "--quiet").returncode == 0:
        return "no change"
    r = g("commit", "-m", f"stats {datetime.now(ET):%Y-%m-%d %H:%M} ET")
    if r.returncode:
        log(f"git commit failed: {r.stderr.strip()}")
        sys.exit(EXIT_GIT)
    r = g("push", "--quiet")
    if r.returncode:
        log(f"git push failed: {r.stderr.strip()}")
        sys.exit(EXIT_GIT)
    return "pushed"


def run(cfg, force=False):
    today = datetime.now(ET).date()
    if not force and (today in CHRISTMAS or today > LAST_PLAY_DAY):
        log("no play scheduled today (Christmas break or after the final); skipping")
        return
    season = cfg.get("SEASON_ID")
    repo = Path(os.path.expanduser(cfg.get("REPO_DIR", "")))
    if not season or not (repo / ".git").exists():
        log("SEASON_ID and REPO_DIR (a git checkout) must be set; run `probe` first")
        sys.exit(EXIT_CONFIG)

    c = Client(cfg)
    summaries, start = [], 0
    while True:
        page = c.get(f"/seasons/{season}/summaries.json", {"start": start, "limit": 100}).get("summaries", [])
        summaries += page
        if len(page) < 100:
            break
        start += 100
    RAW_DUMP.write_text(json.dumps(summaries, indent=1))

    aliases, unmatched = load_aliases(), set()
    matches = [m for m in (normalize(s, aliases, unmatched) for s in summaries) if m]
    added = write_stats(repo, matches)
    result = git_push(repo)
    log(f"calls {c.used} (30d: {c.calls_30d()}/{CALL_CAP}); {len(summaries)} events, "
        f"{len(matches)} completed, {added} new; git: {result}")
    missing = [m for m in matches if m["winner_avg"] is None or m["winner_180s"] is None]
    if missing:
        log(f"{len(missing)} completed matches lack avg/180s in the feed")
    if unmatched and os.environ.get("DARTS_SHOW_NAMES"):
        log("names with no alias (fine if they already match your names): " + ", ".join(sorted(unmatched)))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    cfg = load_env()
    if cmd == "probe":
        probe(cfg)
    elif cmd == "run":
        run(cfg, force="--force" in sys.argv)
    else:
        print(__doc__)
        sys.exit(EXIT_CONFIG)
