"""
collect_lines.py - runs on GitHub Actions every ~30 minutes: saves ESPN's NFL lines (spread, total, moneyline) for games that have not started.

Standard library only.  Polls today's slate and the next DAYS_AHEAD days (ESPN dates are US Eastern), so a line is caught the moment it is
first posted and every move after.  Appends to data/lines_<slate date>.csv.

A row is written when it is the first time we see the game with a line, when the spread or total has CHANGED since the last row, or when the game is
within 3 hours of kickoff (every pull, so the last row before kickoff is the closing line).  That keeps the files small.

spread is the HOME team's line in book sign (negative = home favoured).  espn_open_* are ESPN's own opening numbers when the feed carries them.
"""
import csv
import datetime as dt
import json
import re
import sys
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

URL = "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard?dates={date}&limit=100"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36"}
FIELDS = ["ts_utc", "date", "event_id", "away", "home", "kick_utc", "provider", "spread", "total", "away_ml", "home_ml",
          "espn_open_spread", "espn_open_total"]
DATA = Path(__file__).parent / "data"
NEAR_KICK_MIN = 180
DAYS_AHEAD = 14


def get(date):
    req = urllib.request.Request(URL.format(date=date), headers=UA)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r).get("events", [])


def num(x):
    """Float from 12, '12.5', 'o44.5', '-3.5', '+3', 'EVEN' / 'PK' (= 0); None if it is not a number."""
    if x is None:
        return None
    if isinstance(x, (int, float)):
        return float(x)
    s = str(x).strip()
    if s.upper() in ("EVEN", "PK", "PICK", "PICK'EM"):
        return 0.0
    m = re.search(r"[+-]?\d+(?:\.\d+)?", s)
    return float(m.group(0)) if m else None


def parse_spread(odds, home_abbr):
    """home-perspective spread (negative = home favoured) from ESPN's 'details' string, e.g. 'SEA -6.0'."""
    det = (odds.get("details") or "").strip()
    if not det:
        return None
    if det.upper() in ("EVEN", "PK", "PICK"):
        return 0.0
    m = re.match(r"^(.+?)\s+([+-]?\d+(?:\.\d+)?)$", det)
    if not m:
        return None
    abbr, val = m.group(1).strip(), float(m.group(2))
    return val if abbr.upper() == (home_abbr or "").upper() else -val


def dig(d, *keys):
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def iso_utc(raw):
    try:
        t = dt.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return ""


def row_for(ev, ts, date):
    comp = ev["competitions"][0]
    teams = {c["homeAway"]: c for c in comp["competitors"]}
    h, a = teams["home"], teams["away"]
    state = ((ev.get("status") or {}).get("type") or {}).get("state", "")
    if state != "pre":
        return None
    odds = (comp.get("odds") or [{}])[0]
    total = num(odds.get("overUnder"))
    spread = parse_spread(odds, h["team"].get("abbreviation"))
    if total is None and spread is None:
        return None
    open_spread = num(dig(odds, "pointSpread", "home", "open", "line"))
    open_total = num(dig(odds, "total", "over", "open", "line"))
    g = lambda v: "" if v is None else v
    return {"ts_utc": ts, "date": date, "event_id": ev.get("id", ""), "away": a["team"].get("abbreviation", ""), "home": h["team"].get("abbreviation", ""),
            "kick_utc": iso_utc(ev.get("date") or comp.get("date")), "provider": (odds.get("provider") or {}).get("name") or "",
            "spread": g(spread), "total": g(total),
            "away_ml": g(num(dig(odds, "awayTeamOdds", "moneyLine"))), "home_ml": g(num(dig(odds, "homeTeamOdds", "moneyLine"))),
            "espn_open_spread": g(open_spread), "espn_open_total": g(open_total)}


def last_state(path):
    """{event key: (spread, total)} of the last row already saved for each game."""
    out = {}
    if path.exists():
        with open(path, encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                out[(r["away"], r["home"], r["kick_utc"])] = (str(r["spread"]), str(r["total"]))
    return out


def main(getter=None, now=None):
    getter = getter or get
    now = now or dt.datetime.now(dt.timezone.utc)
    ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    et = now.astimezone(ZoneInfo("America/New_York")).date()
    DATA.mkdir(exist_ok=True)
    wrote = seen = 0
    done = set()
    for k in range(0, DAYS_AHEAD + 1):
        date = (et + dt.timedelta(days=k)).strftime("%Y%m%d")
        try:
            events = getter(date)
        except Exception as e:
            print(f"{date}: ESPN error {type(e).__name__}: {e}")
            continue
        path = DATA / f"lines_{date}.csv"
        last = last_state(path)
        new = []
        for ev in events:
            if ev.get("id") in done:
                continue
            try:
                r = row_for(ev, ts, date)
            except Exception:
                continue
            if r is None:
                continue
            done.add(ev.get("id"))
            seen += 1
            key = (r["away"], r["home"], r["kick_utc"])
            kick = dt.datetime.strptime(r["kick_utc"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc) if r["kick_utc"] else None
            near = kick is not None and (kick - now).total_seconds() / 60 <= NEAR_KICK_MIN
            if key not in last or last[key] != (str(r["spread"]), str(r["total"])) or near:
                new.append(r)
        if new:
            is_new = not path.exists()
            with open(path, "a", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=FIELDS)
                if is_new:
                    w.writeheader()
                w.writerows(new)
            wrote += len(new)
    print(f"{ts}: {seen} games with lines not yet started, {wrote} rows written")


if __name__ == "__main__":
    sys.exit(main())
