"""Refit alert-grade constants from settled ledger alerts (Option D).

Settles every unique EV alert key against reality — props via the free-tier
event-stats endpoint (box scores), mainlines via the local ``game_results``
table — then fits shrunk sport x market grade adjustments and prints
paste-ready replacement dicts for ``worker.py``. Also reports how many bets
have settled since the constants were last fitted (the 500-bet cadence in
``CONFIG.grading_refit_every_settled``).

Usage (on the VPS, where the DB and keys live):

    cd /opt/carolina-odds-edge
    .venv/bin/python refit_grades.py [--apply] [--limit-events N]

Without ``--apply`` this is read-only w.r.t. production state (it writes
only /tmp/stats_cache.json). With ``--apply`` it rewrites the two constant
blocks in worker.py in place. Review the diff before committing either way.

Method (same shrinkage as the December 2026 fit):
- Dedupe re-alerts to the first send per alert_key.
- Flat $100 stakes; ProphetX legs de-fee'd 2% of net winnings (the feed's
  per-quote net price is not in the ledger).
- Cell adjustment = shrink((cell ROI - pooled ROI), n) mapped to grade
  points: adj = clamp(0.4 * (cell_roi - pooled_roi) * n / (n + 25), -8, +8),
  emitted only for cells with n >= 15 settled bets.
"""
import argparse
import json
import os
import statistics
import sys
import time
from collections import defaultdict

sys.path.insert(0, "/opt/carolina-odds-edge")
os.chdir("/opt/carolina-odds-edge")

from dotenv import load_dotenv

load_dotenv()
from worker import get_api_keys  # noqa: E402

KEYS = get_api_keys()
KEY = KEYS[0] if KEYS else ""

from propline_api import SPORT_CONFIG, _new_api_session, API_BASE_URL  # noqa: E402

CACHE_PATH = "/tmp/stats_cache.json"
BASE_STATS = {
    "points": "points", "rebounds": "rebounds", "assists": "assists",
    "threes": "threes", "steals": "steals", "blocks": "blocks",
    "blocks_steals": "blocks_steals", "turnovers": "turnovers",
    "shots_on_goal": "shots_on_goal", "blocked_shots": "blocked_shots",
    "power_play_points": "power_play_points", "goals": "goals", "saves": "saves",
    "pass_yds": "passing_yards", "rush_yds": "rushing_yards",
    "reception_yds": "receiving_yards", "receptions": "receptions",
    "pass_tds": "passing_touchdowns", "rush_attempts": "rushing_attempts",
    "pass_attempts": "passing_attempts", "pass_completions": "passing_completions",
    "pass_interceptions": "passing_interceptions",
    "field_goals_made": "field_goals_made", "kicking_points": "kicking_points",
    "tackles_assists": "tackles_assists", "solo_tackles": "solo_tackles",
    "sacks": "sacks", "extra_points_made": "extra_points_made",
    "reception_longest": "longest_reception", "rush_longest": "longest_rush",
    "longest_completion": "longest_completion", "pass_rush_yds": "pass_rush_yds",
    "rush_reception_yds": "rush_reception_yds",
}
COMBOS = {
    "points_rebounds_assists": ["points", "rebounds", "assists"],
    "points_assists": ["points", "assists"],
    "points_rebounds": ["points", "rebounds"],
    "rebounds_assists": ["rebounds", "assists"],
}


def american_to_decimal(a):
    a = float(a)
    return 1 + (a / 100 if a > 0 else 100 / abs(a))


def stat_for(market_key, player_stats):
    base = (market_key or "").split(":")[0].casefold()
    if base.startswith("player_"):
        base = base[len("player_"):]
    if base == "goalie_saves":
        base = "saves"
    if base in COMBOS:
        vals = []
        for part in COMBOS[base]:
            v = player_stats.get(BASE_STATS.get(part, part))
            if v is None:
                return None
            vals.append(float(v))
        return sum(vals)
    stype = BASE_STATS.get(base)
    if stype is None:
        return None
    v = player_stats.get(stype)
    return float(v) if v is not None else None


def fetch_stats(session, sport_key, event_id):
    url = f"{API_BASE_URL}/sports/{sport_key}/events/{event_id}/stats"
    try:
        r = session.get(url, headers={"X-API-Key": KEY}, timeout=45)
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:  # noqa: BLE001
        return None


def settle_prop(row, entry):
    if not entry or entry.get("status") != "final":
        return None
    tail = row["alert_key"].rsplit("_", 1)[-1]
    players = {}
    for s in entry.get("stats", []):
        key = s.get("player_id") or " ".join(
            str(s.get("player_name") or "").split()
        ).casefold()
        players.setdefault(key, {})[s.get("stat_type")] = s.get("stat_value")
    pstats = players.get(tail) or players.get(tail.casefold())
    if not pstats:
        return None
    actual = stat_for(row["market_key"], pstats)
    if actual is None or row["line"] is None:
        return None
    line = float(row["line"])
    if actual == line:
        return 0.0
    sel = (row["selection"] or "").casefold()
    won = (sel == "over" and actual > line) or (sel == "under" and actual < line)
    if not won:
        return -100.0
    dec = american_to_decimal(row["odds_american"])
    if (row["bookmaker_key"] or "").casefold() == "prophetx":
        dec = 1 + (dec - 1) * 0.98
    return round(100 * (dec - 1), 2)


def settle_mainline(row, result):
    """result: dict with home/away team+score from game_results, or None."""
    if not result:
        return None
    market = (row["market_key"] or "").split(":")[0].casefold()
    sel = str(row["selection"] or "")
    dec = american_to_decimal(row["odds_american"])
    if (row["bookmaker_key"] or "").casefold() == "prophetx":
        dec = 1 + (dec - 1) * 0.98
    win_profit = round(100 * (dec - 1), 2)
    home, away = result["home_team"], result["away_team"]
    hs, as_ = float(result["home_score"]), float(result["away_score"])
    if market == "h2h":
        if sel.casefold() == str(home).casefold():
            actual = hs - as_
        elif sel.casefold() == str(away).casefold():
            actual = as_ - hs
        else:
            return None
        return win_profit if actual > 0 else (-100.0 if actual < 0 else 0.0)
    if market in ("spreads", "totals"):
        if row["line"] is None:
            return None
        line = float(row["line"])
        sels = sel.casefold()
        if market == "totals":
            if sels == "over":
                margin = (hs + as_) - line
            elif sels == "under":
                margin = line - (hs + as_)
            else:
                return None
        else:
            if sel.casefold() == str(home).casefold():
                margin = (hs + line) - as_
            elif sel.casefold() == str(away).casefold():
                margin = (as_ + line) - hs
            else:
                return None
        return win_profit if margin > 0 else (-100.0 if margin < 0 else 0.0)
    return None


def _is_prop_base(base: str) -> bool:
    return base.startswith("player_") or base == "goalie_saves"


def fit_adjustments(settled, is_prop):
    """settled: list of dicts with sport/market_key/profit. Returns dict.

    The pooled baseline is computed over the requested class only (props
    vs mainlines), never the mixed pool.
    """
    pool = defaultdict(list)
    all_profits = []
    for r in settled:
        base = (r["market_key"] or "").split(":")[0].casefold()
        if _is_prop_base(base) != is_prop:
            continue
        pool[(r["sport"], base)].append(r["profit"])
        all_profits.append(r["profit"])
    if not all_profits:
        return {}
    pooled = statistics.fmean(all_profits)
    out = {}
    for (sport, base), profits in pool.items():
        n = len(profits)
        if n < 15:
            continue
        roi = statistics.fmean(profits)  # per $100 stake, == ROI%
        adj = 0.4 * (roi - pooled) * n / (n + 25)
        adj = max(-8.0, min(8.0, adj))
        if abs(adj) >= 1.0:
            out[(sport, base)] = round(adj)
    return out


def render_block(name, adjustments):
    lines = [f"{name}: dict[tuple[str, str], float] = {{"]
    for (sport, base) in sorted(adjustments):
        lines.append(f'    ("{sport}", "{base}"): {float(adjustments[(sport, base)]):.1f},')
    lines.append("}")
    return "\n".join(lines)


def apply_blocks(prop_adj, main_adj):
    import re

    path = "worker.py"
    src = open(path, encoding="utf-8").read()
    for name, adj in (("_MARKET_GRADE_ADJUSTMENTS", prop_adj),
                      ("_MAINLINE_MARKET_GRADE_ADJUSTMENTS", main_adj)):
        block = render_block(name, adj)
        pattern = re.compile(
            re.escape(name) + r": dict\[tuple\[str, str\], float\] = \{.*?\n\}",
            re.DOTALL,
        )
        src, n = pattern.subn(block, src, count=1)
        if n != 1:
            raise SystemExit(f"apply failed: block {name} not found exactly once")
    open(path, "w", encoding="utf-8", newline="\n").write(src)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    import sqlite3

    conn = sqlite3.connect("file:data/bets.db?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM alert_ledger WHERE kind='ev' ORDER BY ts_utc"
    ).fetchall()
    first = {}
    for r in rows:
        first.setdefault(r["alert_key"], r)
    alerts = list(first.values())
    print(f"unique EV alerts={len(alerts)} key_loaded={'yes' if KEY else 'NO'}")

    results = {}
    try:
        for row in conn.execute(
            "SELECT sport, event_id, home_team, away_team, home_score, away_score "
            "FROM game_results"
        ):
            results[(row["sport"], str(row["event_id"]))] = dict(row)
    except Exception as e:  # noqa: BLE001
        print(f"game_results unavailable: {e}")

    cache = {}
    if os.path.exists(CACHE_PATH):
        try:
            cache = json.load(open(CACHE_PATH, encoding="utf-8"))
        except Exception:
            cache = {}
    session = _new_api_session()
    by_sport = defaultdict(set)
    for r in alerts:
        base = (r["market_key"] or "").split(":")[0].casefold()
        if base.startswith("player_") or base == "goalie_saves":
            by_sport[r["sport"]].add(r["event_id"])
    fetched = failed = 0
    for sport, event_ids in by_sport.items():
        sport_key = SPORT_CONFIG.get(sport)
        if not sport_key:
            continue
        for eid in sorted(event_ids):
            ckey = f"{sport_key}:{eid}"
            if ckey in cache and "stats" in cache[ckey]:
                continue
            payload = fetch_stats(session, sport_key, eid)
            if payload is None:
                failed += 1
                cache[ckey] = {"error": "fetch"}
            else:
                fetched += 1
                stats = [s for s in (payload.get("stats") or [])
                         if isinstance(s, dict) and s.get("player_name")]
                cache[ckey] = {"status": payload.get("status"), "stats": stats}
            time.sleep(0.05)
    session.close()
    json.dump(cache, open(CACHE_PATH, "w", encoding="utf-8"))
    print(f"stats fetched={fetched} failed={failed}")

    settled = []
    for r in alerts:
        base = (r["market_key"] or "").split(":")[0].casefold()
        is_prop = base.startswith("player_") or base == "goalie_saves"
        profit = None
        if is_prop:
            entry = cache.get(f"{SPORT_CONFIG.get(r['sport'])}:{r['event_id']}")
            profit = settle_prop(r, entry)
        else:
            profit = settle_mainline(r, results.get((r["sport"], str(r["event_id"]))))
        if profit is not None:
            settled.append({
                "sport": r["sport"], "market_key": r["market_key"],
                "profit": profit, "ev": r["ev_pct"],
            })

    props = [s for s in settled
             if _is_prop_base(s["market_key"].split(":")[0].casefold())]
    mains = [s for s in settled if s not in props]
    print(f"settled total={len(settled)} props={len(props)} mainlines={len(mains)}")
    if settled:
        print(f"pooled ROI%={statistics.fmean([s['profit'] for s in settled]):.2f}")

    prop_adj = fit_adjustments(settled, is_prop=True)
    main_adj = fit_adjustments(settled, is_prop=False)
    print("\n--- paste-ready blocks ---")
    print(render_block("_MARKET_GRADE_ADJUSTMENTS", prop_adj))
    print(render_block("_MAINLINE_MARKET_GRADE_ADJUSTMENTS", main_adj))
    print(f"Cadence: {len(settled)} settled bets in ledger window "
          f"(refit every 500 newly settled; constants fitted on Dec sample were 940 props).")
    if args.apply:
        apply_blocks(prop_adj, main_adj)
        print("APPLIED to worker.py (review diff before committing)")


if __name__ == "__main__":
    main()
