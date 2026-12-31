#!/usr/bin/env python3
"""
Standalone local/VPS cron worker for automated +EV and Arbitrage alerts.

The worker is intentionally decoupled from Git: it reads configuration from the
environment (or a local ``.env`` file), writes JSON state atomically, records
scans in ``data/bets.db`` through SQLite transactions, and exits after one
scan-and-alert cycle so a cron entry can run it on a schedule.

Player props are arbitrage-only. They are never evaluated for +EV, alerted as
+EV, or logged as Pinnacle +EV/CLV snapshots.

+EV alerts follow each bet's own game schedule: a bet must be inside its
+betting day's slate window and within the configured lead of its kickoff.
+Arbitrage alerts remain available around the clock.
"""

from __future__ import annotations

import html
import json
import math
import os
import re
import socket
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Any
from uuid import uuid4

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.util import connection as urllib3_connection

# A local .env file keeps the VPS cron install self-contained. Environment
# variables always win because python-dotenv does not override existing values.
try:  # pragma: no cover - exercised implicitly when python-dotenv is installed
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass

from ev_engine import (
    calculate_capped_kelly_stakes,
    calculate_required_kelly_stakes,
    decimal_to_american,
)
from propline_api import (
    LINEUP_SPORTS,
    PLAYER_PROP_LABELS,
    SPORT_CONFIG,
    benched_player_names,
    fetch_freshness,
    fetch_injuries,
    fetch_lineups,
    fetch_scores,
    fetch_sport_events,
    injured_player_names,
    record_quota,
    remaining_quota_for_key,
    run_api,
    select_api_keys,
    stale_book_keys,
)
from oddsjam_devig import scan_prop_ev
from scanner_config import CONFIG
from scanner_logic import (
    _normalize_player_name,
    _parse_utc,
    find_arbitrage_opportunities,
    is_player_prop_quote,
    is_prop_alert_book,
    scan_pinnacle_ev,
    size_arbitrage_stakes,
)

# Master list of sports the worker is allowed to consider. Auto-selection below
# further restricts this to high-volume Tier 1 team sports, and only when they
# have an upcoming game within the next 7 days. Tennis was dropped because
# PropLine's start times for it are unreliable by hours. Tier 3 sports (golf,
# racing, esports, etc.) are never auto-included to avoid thin markets and
# elevated limit/ban risk; add them here manually if desired.
ACTIVE_SPORTS = [
    "NCAAB",
    "NBA",
    "WNBA",
    "NHL",
    "NFL",
    "NCAAF",  # College Football (CFB)
    "UFC",
    # "MLB",  # Offseason
    # "MLS",  # Optional: lower volume, add manually if desired
]

# Sports that are safe to auto-scan: high betting volume + exchange coverage.
# Everything else requires an explicit entry in ACTIVE_SPORTS above AND a manual
# opt-in (kept out of this set so thin/obscure markets are never auto-scanned).
AUTO_INCLUDE_SPORTS = {
    "NFL",
    "NCAAF",
    "NBA",
    "WNBA",
    "NCAAB",
    "NHL",
    "UFC",
}

# Never scan a sport that has no game inside this window. Alerts are already
# gated to 3h before kickoff, so polling a sport whose next game is 2-7 days
# away spends /odds credits on lines that cannot produce an alert. 24h keeps
# the same-day slate plus the overnight West Coast games in view.
MAX_SCAN_LEAD_HOURS = 24

# Per-sport lead time for *scanning*, capped by MAX_SCAN_LEAD_HOURS. Kept as a
# dict so a sport can be narrowed further later without touching the scan loop.
# NFL (72h) and NCAAF (48h) match their wider alert windows
# (CONFIG.sport_alert_lead_hours) so Sunday/college lines are fetched early
# enough to alert; quota gating still prioritizes imminent games.
SPORT_SCAN_LEAD_HOURS = {
    "NBA": 24,
    "NCAAB": 24,
    "NHL": 24,
    "WNBA": 24,
    "NFL": 72,
    "NCAAF": 48,
    "UFC": 24,
}


def scan_lead_hours(sport: str) -> int:
    """Lead time in hours for scanning a sport (follows its alert lead)."""
    lead = SPORT_SCAN_LEAD_HOURS.get(str(sport).upper(), MAX_SCAN_LEAD_HOURS)
    return max(int(lead), int(alert_lead_hours_for_sport(sport)))


def alert_lead_hours_for_sport(sport: Any) -> float:
    """Per-sport alert lead (hours). Falls back to EV_ALERT_LEAD_HOURS."""
    key = str(sport or "").strip().upper()
    for name, hours in getattr(CONFIG, "sport_alert_lead_hours", ()):
        if str(name).strip().upper() == key:
            try:
                value = float(hours)
            except (TypeError, ValueError):
                break
            return value if math.isfinite(value) and value > 0 else EV_ALERT_LEAD_HOURS
    return EV_ALERT_LEAD_HOURS


def max_alert_lead_hours() -> float:
    """Widest configured alert lead across sports (for slate opening)."""
    leads = [EV_ALERT_LEAD_HOURS]
    for _name, hours in getattr(CONFIG, "sport_alert_lead_hours", ()):
        try:
            value = float(hours)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and value > 0:
            leads.append(value)
    return max(leads)


# ---------------------------------------------------------------------------
# Dynamic polling tiers (per-sport cooldown gates)
# ---------------------------------------------------------------------------
# The worker stays a one-shot cron process (no daemon/loop). Each cycle derives
# a per-sport poll tier from the live slate countdown and enforces a cooldown
# before spending /odds credits again. Cooldown ``0`` means "scan on this cron
# tick"; positive cooldowns are floored at MIN_POLL_INTERVAL_SECONDS.
POLL_COOLDOWN_SECONDS_BY_TIER: dict[str, float] = {
    # 0-90 min before kickoff: official inactives / starting lineups / late
    # scratches land, so the sport scans on every cron tick.
    "crunch": 0.0,
    # 90-240 min before kickoff: early lineup drops / shootarounds.
    "pregame": 360.0,
    # 4h-24h before kickoff: morning openers and the standard pre-kickoff slate.
    "standard": 900.0,
    # Breaking-news surge: cooldown lifted so the sport scans immediately.
    "surge": 0.0,
}
MIN_POLL_INTERVAL_SECONDS = 60.0
SURGE_WINDOW_SECONDS = 10 * 60
SURGE_PROP_MOVE_CENTS = 10
SURGE_PROP_MOVE_THRESHOLD = 3
# Ladder / continuous-repricing venues restate a whole rung of prices every
# cycle. That reads as noise rather than a market-wide move, so they never set
# off Surge Mode (they still price the EV consensus and can still be alerted).
SURGE_IGNORED_BOOKS = frozenset({"kalshi", "novig", "prophetx"})
# A prop only counts as surging when at least this many distinct books moved
# together: "consensus" movement, not one book glitching or restating a ladder.
SURGE_MIN_CONFIRMING_BOOKS = 2
POLL_STATE_FILE = os.getenv("POLL_STATE_FILE", "poll_state.json")


def sport_minutes_to_next_start(
    sport: str,
    events: list[dict[str, Any]] | None,
    now_utc: datetime,
) -> float | None:
    """Minutes to the soonest unstarted (or live) kickoff within the scan window."""
    cutoff = now_utc + timedelta(hours=scan_lead_hours(sport))
    best: float | None = None
    for event in events or []:
        if event.get("completed"):
            continue
        if event.get("live"):
            best = 0.0 if best is None else min(best, 0.0)
            continue
        commence = _parse_utc(event.get("commence_time"))
        if commence is None or commence < now_utc or commence > cutoff:
            continue
        minutes = (commence - now_utc).total_seconds() / 60.0
        if best is None or minutes < best:
            best = minutes
    return best


def poll_tier(
    sport: str,
    events: list[dict[str, Any]] | None,
    now_utc: datetime,
    *,
    surge_remaining: float = 0.0,
) -> str:
    """Current poll tier for a sport: idle / standard / pregame / crunch / surge."""
    if surge_remaining > 0:
        return "surge"
    minutes = sport_minutes_to_next_start(sport, events, now_utc)
    if minutes is None:
        return "idle"
    if minutes <= 90:
        return "crunch"
    if minutes <= 240:
        return "pregame"
    return "standard"


def poll_cooldown_seconds(tier: str) -> float:
    """Cooldown (seconds) before the next scan of this sport is warranted."""
    cooldown = POLL_COOLDOWN_SECONDS_BY_TIER.get(
        tier, POLL_COOLDOWN_SECONDS_BY_TIER["standard"]
    )
    if cooldown <= 0:
        return 0.0
    return max(cooldown, MIN_POLL_INTERVAL_SECONDS)


def surge_remaining_seconds(surge_until: Any, now_utc: datetime) -> float:
    """Seconds left in a sport's surge window; 0.0 when not surging."""
    try:
        until = float(surge_until) if surge_until is not None else 0.0
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, until - now_utc.timestamp())


def load_poll_state(path: str = POLL_STATE_FILE) -> dict[str, Any]:
    """Per-sport poll state: ``last_scanned_at`` + ``surge_until``."""
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def save_poll_state(path: str, state: dict[str, Any]) -> None:
    _atomic_write_json(path, state)


def _prop_group_key(quote: dict[str, Any]) -> tuple[str, str, str]:
    """Stable identity of one player prop, independent of book and line.

    Excluding the line lets a genuine line move (``3.5 -> 4.0``) be detected;
    adding the bookmaker (see ``detect_surge_moved_props``) keeps two books'
    different prices from being mistaken for movement.
    """
    player = str(
        quote.get("player_id")
        or _normalize_player_name(quote.get("player_name"))
        or ""
    )
    market = (
        str(quote.get("market_key") or quote.get("market") or "")
        .split(":", 1)[0]
        .casefold()
    )
    return (
        str(quote.get("event_id") or quote.get("game_id") or ""),
        market,
        player,
    )


def _prop_line_value(quote: dict[str, Any]) -> float | None:
    raw = quote.get("point")
    if raw is None:
        raw = quote.get("line")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value


def _prop_book(quote: dict[str, Any]) -> str:
    return str(quote.get("bookmaker_key") or "").casefold()


def _prop_side(quote: dict[str, Any]) -> str:
    return str(quote.get("selection") or "").strip().casefold()


def _surge_ignored(quote: dict[str, Any]) -> bool:
    """True for ladder/continuous-repricing venues that add only noise to surge."""
    return _prop_book(quote) in SURGE_IGNORED_BOOKS


def _prop_quote_key(
    quote: dict[str, Any],
) -> tuple[str, str, str, str, str, float | None, str]:
    """Exact identity of one quote: prop + book + side + line + period.

    The line and period belong here so a book's price ladder (e.g. Kalshi's
    0.5 / 1.5 / 2.5 rungs) never compares one rung's price to another's. Side
    and book are part of the key so Over is never diffed against Under, and no
    book is diffed against another.
    """
    return _prop_group_key(quote) + (
        _prop_book(quote),
        _prop_side(quote),
        _prop_line_value(quote),
        str(quote.get("period") or ""),
    )


def _prop_series_key(
    quote: dict[str, Any],
) -> tuple[str, str, str, str, str]:
    """One book's whole line ladder for a prop, used to spot line changes."""
    return _prop_group_key(quote) + (_prop_book(quote), _prop_side(quote))


def _prop_moved_since(previous: dict[str, Any], current: dict[str, Any]) -> bool:
    """True when one book's prop moved >= SURGE_PROP_MOVE_CENTS or changed line.

    ``previous`` and ``current`` must describe the *same bookmaker*, side, line
    and period on the same prop; comparing any other pair would manufacture
    false moves.
    """
    prev_american = previous.get("odds_american")
    curr_american = current.get("odds_american")
    if isinstance(prev_american, (int, float)) and isinstance(
        curr_american, (int, float)
    ):
        if abs(float(prev_american) - float(curr_american)) >= SURGE_PROP_MOVE_CENTS:
            return True
    prev_line = _prop_line_value(previous)
    curr_line = _prop_line_value(current)
    return prev_line != curr_line


def detect_surge_moved_props(
    quotes: list[dict[str, Any]] | None,
    previous_quotes: list[dict[str, Any]] | None,
) -> dict[str, int]:
    """Per-sport count of props with confirmed, multi-book movement.

    A prop counts once when at least ``SURGE_MIN_CONFIRMING_BOOKS`` distinct
    (non-ladder) books show either a like-for-like price move of
    ``>= SURGE_PROP_MOVE_CENTS`` or a change to that book's line ladder since
    the previous scan. Comparing requires the same book, side, line and period,
    so ladders, Over/Under and cross-book prices can never read as movement.

    Returns a mapping of ``sport -> moved_prop_count``.
    """
    previous_exact: dict[tuple[Any, ...], dict[str, Any]] = {}
    previous_lines: dict[tuple[Any, ...], set[float | None]] = {}
    for quote in previous_quotes or []:
        if not is_player_prop_quote(quote) or _surge_ignored(quote):
            continue
        sport = str(quote.get("sport") or "")
        previous_exact[(sport,) + _prop_quote_key(quote)] = quote
        previous_lines.setdefault(
            (sport,) + _prop_series_key(quote), set()
        ).add(_prop_line_value(quote))

    current_lines: dict[tuple[Any, ...], set[float | None]] = {}
    moved_books: dict[tuple[str, tuple[str, str, str]], set[str]] = {}
    for quote in quotes or []:
        if not is_player_prop_quote(quote) or _surge_ignored(quote):
            continue
        sport = str(quote.get("sport") or "")
        prop = _prop_group_key(quote)
        previous = previous_exact.get((sport,) + _prop_quote_key(quote))
        if previous is not None and _prop_moved_since(previous, quote):
            moved_books.setdefault((sport, prop), set()).add(_prop_book(quote))
        current_lines.setdefault(
            (sport,) + _prop_series_key(quote), set()
        ).add(_prop_line_value(quote))

    # A changed line ladder is a move even when the new line has no prior price.
    for series, lines in current_lines.items():
        previous_set = previous_lines.get(series)
        if previous_set is not None and previous_set != lines:
            sport = series[0]
            prop = series[1:4]
            moved_books.setdefault((sport, prop), set()).add(series[4])

    moved_props: dict[str, set[tuple[str, str, str]]] = {}
    for (sport, prop), books in moved_books.items():
        if len(books) >= SURGE_MIN_CONFIRMING_BOOKS:
            moved_props.setdefault(sport, set()).add(prop)
    return {sport: len(props) for sport, props in moved_props.items()}


# Cron cadence model used ONLY to pace quota spend across the day (see
# plan_cycle_budget). Keys are the America/New_York hour; values are cron runs
# per hour. Keep this in sync with the VPS crontab. Current schedule:
#   */30 1-8  |  */15 9-11  |  */6 12-16  |  */3 17-21  |  */5 22,23,0
# Total = 214 cycles/day. The 09:00-11:59 ET block was raised from 2/hr to
# 4/hr because the +EV log shows NCAAB/NCAAF morning edges are dense there
# while it was the least-polled part of the day.
QUOTA_CRON_CYCLES_PER_ET_HOUR: dict[int, int] = {
    0: 12,
    **{hour: 2 for hour in range(1, 9)},
    **{hour: 4 for hour in range(9, 12)},
    **{hour: 10 for hour in range(12, 17)},
    **{hour: 20 for hour in range(17, 22)},
    22: 12,
    23: 12,
}


def cycles_remaining_before_reset(now_utc: datetime) -> int:
    """Estimated cron cycles left before the next 00:00 UTC quota reset.

    Used to spread the remaining credits evenly over the rest of the quota
    day instead of spending them all before the evening slate. The count is
    approximate (partial hours are pro-rated) and only ever used to *reduce*
    the per-cycle sport count, never to raise it above the hard remaining
    credits.
    """
    now_utc = now_utc.astimezone(timezone.utc)
    reset = (
        now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
        + timedelta(days=1)
    )
    total = 0.0
    cursor = now_utc
    while cursor < reset:
        next_hour = cursor.replace(
            minute=0, second=0, microsecond=0
        ) + timedelta(hours=1)
        if next_hour > reset:
            next_hour = reset
        et_now = cursor.astimezone(ET_ZONE)
        cycles = QUOTA_CRON_CYCLES_PER_ET_HOUR.get(et_now.hour, 0)
        cycles += EXTRA_CRON_CYCLES_PER_ET_HOUR_BY_DOW.get(
            et_now.weekday(), {}
        ).get(et_now.hour, 0)
        fraction = (next_hour - cursor).total_seconds() / 3600.0
        total += cycles * fraction
        cursor = next_hour
    return max(1, int(round(total)))


def weighted_cycles_remaining(now_utc: datetime) -> float:
    """Cycles left, weighted by the market-activity curve.

    Used by the planner so the same credit budget buys more scans during the
    lineup/injury windows and fewer during the mid-afternoon lull. Because the
    planner divides by this weighted total, the allocation still sums to the
    available credits.
    """
    now_utc = now_utc.astimezone(timezone.utc)
    reset = (
        now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
        + timedelta(days=1)
    )
    total = 0.0
    cursor = now_utc
    while cursor < reset:
        next_hour = cursor.replace(
            minute=0, second=0, microsecond=0
        ) + timedelta(hours=1)
        if next_hour > reset:
            next_hour = reset
        et_now = cursor.astimezone(ET_ZONE)
        cycles = QUOTA_CRON_CYCLES_PER_ET_HOUR.get(et_now.hour, 0)
        cycles += EXTRA_CRON_CYCLES_PER_ET_HOUR_BY_DOW.get(
            et_now.weekday(), {}
        ).get(et_now.hour, 0)
        weight = QUOTA_ACTIVITY_WEIGHT_BY_ET_HOUR.get(et_now.hour, 1.0)
        fraction = (next_hour - cursor).total_seconds() / 3600.0
        total += cycles * weight * fraction
        cursor = next_hour
    return max(1.0, total)


# ---------------------------------------------------------------------------
# Sport-specific alert windows (America/New_York)
# ---------------------------------------------------------------------------
# Prop edges cluster around two events: the first soft-book opener and the
# moment lineups/injury reports land. Sharp books reprice in seconds; retail
# books lag 30-120s. These windows tell the planner where to spend the limited
# credits. They never suppress a +EV alert: an edge outside a window still
# sends, it just does not get a scan/credit boost.
SPORT_PRIME_WINDOWS_ET: dict[str, list[tuple[float, float]]] = {
    # Windows are split at 14:00 ET so the alert tag can call the morning
    # block "opener" and the afternoon/evening block "lineup/news". The end
    # time is the last typical kickoff minus the prestart guard, so late West
    # Coast games stay inside their alert lead. When the slate is known,
    # sport_alert_lead_window narrows this to the exact per-slate lead.
    "NBA": [(10.0, 14.0), (14.0, 22.0)],  # openers, then the 19:00-22:00 tips
    "WNBA": [(10.0, 14.0), (14.0, 22.0)],
    # Every block below starts at least 3h before that sport's typical
    # kickoffs, so the scan window covers the full per-bet alert lead
    # (EV_ALERT_LEAD_HOURS) with no gap. A missing block only costs scan
    # priority; it never blocks an alert.
    "NHL": [(11.0, 13.0), (16.0, 22.0)],  # morning skate + warmups
    "MLB": [(11.0, 14.0), (16.0, 21.0)],  # afternoon/evening lineups
    # NFL is day-specific (see SPORT_PRIME_WINDOWS_ET_BY_DOW below).
    "NCAAF": [(8.0, 14.0), (14.0, 19.5)],  # noon and afternoon kickoffs
    "NCAAB": [(9.0, 14.0), (14.0, 21.5)],  # noon-through-evening tips
    "UFC": [(19.0, 22.0)],                 # fight-week/weigh-in movement
}

# Day-of-week overrides (Monday=0) where the generic window is wrong. NFL
# games are Thursday/Monday night, Sunday afternoon, and (late season)
# Saturday. Each window opens 3h before the first kickoff of that slot so the
# scan covers the whole per-bet alert lead, and inactive lists get the Sunday
# morning block. Wednesday is intentionally absent: with the 24h scan window,
# Sunday's lines are not in view yet and a Wednesday window would just burn
# priority on games that cannot alert.
SPORT_PRIME_WINDOWS_ET_BY_DOW: dict[str, dict[int, list[tuple[float, float]]]] = {
    "NFL": {
        0: [(15.0, 19.75)],   # Monday night
        3: [(15.0, 19.75)],   # Thursday openers + night game
        4: [(15.0, 19.75)],   # Friday (late-season Saturday games)
        5: [(15.0, 19.75)],   # Saturday games (late season)
        6: [(10.0, 19.75)],   # Sunday inactive lists + afternoon and SNF
    },
}

# Relative credit weight per ET hour for quota pacing. Derived from the live
# +EV log (avg live edges per scan, Nov 19 - Dec 4): NBA stays productive
# through the 14:00-16:00 block, NCAAF peaks 14:00-15:00, and weekday NFL/
# college news lands 07:00-09:00. The old "mid-afternoon lull" was an artifact
# of the previous cron cadence, so 14:00-16:00 is no longer penalised. The
# planner normalises by the weighted cycles left, so only the ratios matter.
QUOTA_ACTIVITY_WEIGHT_BY_ET_HOUR: dict[int, float] = {
    0: 0.8, 1: 0.8, 2: 0.8, 3: 0.8, 4: 0.8, 5: 0.8, 6: 0.9,
    7: 1.1, 8: 1.3,
    9: 1.2, 10: 1.5, 11: 1.6, 12: 1.6, 13: 1.4,
    14: 1.2, 15: 1.2, 16: 1.3,
    17: 1.5, 18: 1.7, 19: 1.7, 20: 1.4, 21: 1.2,
    22: 1.0, 23: 0.9,
}

# Day-specific cron additions, kept in sync with the crontab. They only add
# cycles on the day the window actually matters, so the daily average stays
# near 214. Sunday adds */5 11-12 (NFL inactive lists); the model is additive
# because the extra line runs on top of */15 9-11 and */6 12-16.
EXTRA_CRON_CYCLES_PER_ET_HOUR_BY_DOW: dict[int, dict[int, int]] = {
    6: {11: 8, 12: 10},  # Sunday: */5 11-12 (NFL inactive lists)
}


def _active_sport_window(
    sport: str,
    now_utc: datetime,
    *,
    pre_minutes: int | None = None,
) -> tuple[float, float] | None:
    """The (start, end) ET window the sport is currently in, or None."""
    sport = str(sport).upper()
    et_now = now_utc.astimezone(ET_ZONE)
    hour = et_now.hour + et_now.minute / 60.0
    pre = (
        CONFIG.sport_window_pre_minutes if pre_minutes is None else pre_minutes
    ) / 60.0
    by_dow = SPORT_PRIME_WINDOWS_ET_BY_DOW.get(sport)
    if by_dow is not None:
        # A day map fully overrides the generic windows: NFL has no prop
        # window on a Wednesday even though its Thursday/Friday window exists.
        windows = by_dow.get(et_now.weekday(), [])
    else:
        windows = SPORT_PRIME_WINDOWS_ET.get(sport, [])
    for start, end in windows:
        if start - pre <= hour < end:
            return start, end
    return None


def sport_alert_lead_window(
    sport: str,
    events: list[dict[str, Any]] | None,
    now_utc: datetime,
    lead_hours: float | None = None,
) -> tuple[datetime, datetime] | None:
    """UTC span that exactly covers this slate's per-bet alert windows.

    The lower bound is the first upcoming kickoff minus the alert lead and the
    upper bound is the last kickoff minus the prestart guard. Every game is
    therefore inside its own alert window somewhere in this span, so the scan
    window and the alert lead are one clock instead of two that can disagree.
    Returns ``None`` when the slate is empty so callers can fall back to the
    static clock blocks.
    """
    lead = alert_lead_hours_for_sport(sport) if lead_hours is None else lead_hours
    horizon = now_utc + timedelta(hours=scan_lead_hours(sport))
    kickoffs = []
    for event in events or []:
        if event.get("completed"):
            continue
        commence = _parse_utc(
            event.get("commence_time") or event.get("kickoff")
        )
        if commence is not None and now_utc <= commence <= horizon:
            kickoffs.append(commence)
    if not kickoffs:
        return None
    return (
        min(kickoffs) - timedelta(hours=lead),
        max(kickoffs) - timedelta(minutes=CONFIG.prestart_guard_minutes),
    )


def sport_window_priority(
    sport: str,
    now_utc: datetime,
    events: list[dict[str, Any]] | None = None,
) -> float:
    """1.0 inside a high-value window, else 0.0.

    The static clock block is the opener/lineup heuristic. When the slate is
    known, the window is widened to the exact alert lead so the scan window
    and the alert window cannot disagree.
    """
    if _active_sport_window(sport, now_utc) is not None:
        return 1.0
    if events is not None:
        window = sport_alert_lead_window(sport, events, now_utc)
        if window is not None and window[0] <= now_utc <= window[1]:
            return 1.0
    return 0.0


def sport_proximity_priority(
    events: list[dict[str, Any]] | None,
    now_utc: datetime,
    lead_hours: float,
) -> float:
    """1.0 when a game starts inside the alert lead window (lineup/news time)."""
    cutoff = now_utc + timedelta(hours=lead_hours)
    for event in events or []:
        if event.get("completed"):
            continue
        commence = _parse_utc(event.get("commence_time"))
        if commence is not None and now_utc <= commence <= cutoff:
            return 1.0
    return 0.0


def sport_scan_priority(
    sport: str,
    events: list[dict[str, Any]] | None,
    now_utc: datetime,
    lead_hours: float,
) -> float:
    """Combined scan priority: 0 normal, 1 window, 2 window + imminent game."""
    return min(
        2.0,
        sport_window_priority(sport, now_utc, events)
        + sport_proximity_priority(events, now_utc, lead_hours),
    )


def alert_window_label(
    sport: str,
    now_utc: datetime,
    kickoff_minutes: float | None = None,
    events: list[dict[str, Any]] | None = None,
) -> str:
    """Human label for a high-value window, or '' outside one.

    A game inside the final 90 minutes is always tagged ``lineup/news`` even
    outside the sport's clock window. When the slate is known, the alert lead
    itself counts as a window, so late West Coast tips and Sunday-night
    kickoffs are tagged instead of being silently blank.
    """
    if kickoff_minutes is not None and 0 <= kickoff_minutes <= 90:
        return "lineup/news"
    active = _active_sport_window(sport, now_utc)
    if active is not None:
        start, _end = active
        return "opener" if start < 14 else "lineup/news"
    if events is not None:
        window = sport_alert_lead_window(sport, events, now_utc)
        if window is not None and window[0] <= now_utc <= window[1]:
            et_hour = now_utc.astimezone(ET_ZONE).hour
            return "opener" if et_hour < 14 else "lineup/news"
    return ""


def sport_has_event_in_window(
    sport: str,
    events: list[dict[str, Any]] | None,
    now_utc: datetime,
) -> bool:
    """True when the sport has a live event or one inside its own lead window."""
    cutoff = now_utc + timedelta(hours=scan_lead_hours(sport))
    for event in events or []:
        if event.get("completed"):
            continue
        if event.get("live"):
            return True
        commence = _parse_utc(event.get("commence_time"))
        if commence is not None and now_utc <= commence <= cutoff:
            return True
    return False

ALERT_HISTORY_FILE = "alert_history.json"
CACHED_ODDS_FILE = "cached_odds.json"
# Free-tier scores are cached for a day: at most one refresh per sport per day,
# and no quota accounting (see propline_api.fetch_scores).
GAME_RESULTS_CACHE_FILE = "game_results_cache.json"
GAME_RESULTS_CACHE_TTL_SECONDS = 24 * 3600
GAME_RESULTS_LOOKBACK_DAYS = 14
DEFAULT_MIN_EV_THRESHOLD = CONFIG.worker_min_ev_pct  # 3.5% automated floor
DEFAULT_MAX_EV_THRESHOLD = CONFIG.worker_max_ev_pct  # None: no upper cap
DEFAULT_MIN_EV_INCREASE_FOR_RE_ALERT = 1.5
DEFAULT_MIN_ROI_INCREASE_FOR_ARB = 0.5
MAX_HISTORY_AGE_SECONDS = 48 * 3600  # 48 hours

# Risk and Bankroll Limits: Never suggest a single bet over $300.
MAX_SINGLE_BET = 300.0
DEFAULT_MIN_ARB_ROI = 1.0  # 1.0% minimum ROI for Arbitrage alerts
ARBITRAGE_TARGET_TOTAL_STAKE = 300.0  # Total stake per arb card (bankroll-sized)

# --- Alert filters (tuned for a $1,000 bankroll and a low-notification goal) ---
ET_ZONE = ZoneInfo("America/New_York")
EV_AMERICAN_MIN = -150  # Only odds from -150 up through +200 for +EV alerts
EV_AMERICAN_MAX = 200
ARB_ROI_MIN_PCT = 1.0
ARB_MIN_PROFIT_DOLLARS = 10.0  # Minimum guaranteed profit per alerted arb card
ARB_MAX_TOTAL_STAKE_DOLLARS = 300.0  # Maximum total stake (both legs) per arb card
# ET clock bands are retained only as a descriptive ledger field. They no
# longer decide whether a +EV alert may fire; that now follows the slate and
# the bet's own kickoff.
PEAK_START_HOUR_ET = 15  # 3:00 PM Eastern (weekdays)
PEAK_END_HOUR_ET = 20  # 8:00 PM Eastern (exclusive, weekdays)
WEEKEND_PEAK_START_HOUR_ET = 9  # 9:00 AM Eastern (weekends)
WEEKEND_PEAK_END_HOUR_ET = 23  # 11:00 PM Eastern (weekends, exclusive)

# Per-scan alert caps: send at most this many alerts per run, picking the best.
MAX_EV_ALERTS_PER_SCAN = 3
MAX_ARB_ALERTS_PER_SCAN = 5
# Daily alert caps removed: alert every qualifying opportunity (subject to
# dedup history and the schedule window for +EV).
DAILY_EV_ALERT_LIMIT = 10**9
DAILY_ARB_ALERT_LIMIT = 10**9
# Cap the CLV finalization backlog processed per cycle so a large DB never
# loads an unbounded number of rows into memory.
FINALIZE_BATCH_SIZE = 500

CANT_MISS_SPORTS = {"nfl", "nba"}


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if math.isfinite(value) else default


ALERT_SEND_DELAY_SECONDS = _env_float("WORKER_ALERT_DELAY_SECONDS", 0.25)

# Schedule-driven +EV alerting. The betting day starts at 06:00 ET so a 1 AM
# West Coast game stays with the prior evening's slate instead of being treated
# as tomorrow's game. Both leads are env-tunable without a code change.
BETTING_DAY_START_HOUR_ET = 6
SLATE_LEAD_HOURS = _env_float("SLATE_LEAD_HOURS", CONFIG.slate_lead_hours)
EV_ALERT_LEAD_HOURS = _env_float("EV_ALERT_LEAD_HOURS", CONFIG.ev_alert_lead_hours)


def _env_optional_float(name: str, default: float | None) -> float | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    if raw.casefold() in {"none", "off", "disabled", "uncapped"}:
        return None
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if math.isfinite(value) else default


def worker_ev_settings() -> tuple[float, float | None]:
    """Read the automated +EV floor/cap from the environment."""
    min_ev = _env_float("WORKER_MIN_EV_PCT", CONFIG.worker_min_ev_pct)
    max_ev = _env_optional_float("WORKER_MAX_EV_PCT", CONFIG.worker_max_ev_pct)
    if max_ev is not None and max_ev < min_ev:
        max_ev = None
    return min_ev, max_ev


# --- IPv4 Adapter for Telegram API (prevents IPv6 connection resets) ---
class _IPv4HTTPSConnection(HTTPSConnection):
    def _new_conn(self) -> socket.socket:
        address = socket.getaddrinfo(
            self._dns_host, self.port, socket.AF_INET, socket.SOCK_STREAM
        )[0][4][0]
        return urllib3_connection.create_connection(
            (address, self.port),
            self.timeout,
            source_address=self.source_address,
            socket_options=self.socket_options,
        )


class _IPv4HTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _IPv4HTTPSConnection


class _TelegramIPv4Adapter(HTTPAdapter):
    def init_poolmanager(self, connections: int, maxsize: int, block: bool = False, **pool_kwargs: Any) -> None:
        super().init_poolmanager(connections, maxsize, block, **pool_kwargs)
        self.poolmanager.pool_classes_by_scheme = dict(self.poolmanager.pool_classes_by_scheme)
        self.poolmanager.pool_classes_by_scheme["https"] = _IPv4HTTPSConnectionPool


def _new_telegram_session() -> requests.Session:
    session = requests.Session()
    session.mount("https://api.telegram.org/", _TelegramIPv4Adapter())
    return session


# ---------------------------------------------------------------------------
# Atomic state files
# ---------------------------------------------------------------------------


def _replace_with_retry(temporary_path: str, path: str) -> None:
    last_error: OSError | None = None
    for attempt in range(5):
        try:
            os.replace(temporary_path, path)
            return
        except PermissionError as error:  # Windows can briefly lock the file.
            last_error = error
            time.sleep(0.05 * (attempt + 1))
    if os.path.exists(temporary_path):
        os.remove(temporary_path)
    if last_error is not None:
        raise last_error


def _atomic_write_text(path: str, text: str) -> None:
    """Write ``path`` atomically through a sibling ``.tmp`` file."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    temporary_path = f"{path}.tmp"
    with open(temporary_path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)
        handle.flush()
    _replace_with_retry(temporary_path, path)


def _atomic_write_json(path: str, data: Any) -> None:
    """Write ``path`` atomically without materialising the whole JSON string.

    ``json.dumps`` over a cached scan (~130k quotes) built a >78 MB string on
    top of the in-memory quotes, which is enough to exhaust a 1 GB VPS. Compact
    separators also cut the on-disk cache by roughly a third.
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    temporary_path = f"{path}.tmp"
    with open(temporary_path, "w", encoding="utf-8", newline="\n") as handle:
        json.dump(data, handle, separators=(",", ":"))
        handle.flush()
    _replace_with_retry(temporary_path, path)


def _load_cached_json(path: str, ttl_seconds: float) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    cached_at = payload.get("_cached_at")
    if not isinstance(cached_at, (int, float)):
        return None
    if time.time() - float(cached_at) > ttl_seconds:
        return None
    return payload


def _save_cached_json(path: str, data: dict[str, Any]) -> None:
    payload = dict(data)
    payload["_cached_at"] = time.time()
    _atomic_write_json(path, payload)


# ---------------------------------------------------------------------------
# Environment credentials
# ---------------------------------------------------------------------------


def get_api_keys(now: datetime | None = None) -> list[str]:
    """Return ordered PropLine keys (UTC half-day primary first, then backups)."""
    keys: list[str] = []

    def add(key: str) -> None:
        key = key.strip()
        if key and key not in keys:
            keys.append(key)

    # Honor the persisted quota state so a key that is already below the
    # failover threshold does not become the primary for this scan.
    for key in select_api_keys(
        now, os.getenv("QUOTA_STATE_FILE", CONFIG.quota_state_file)
    ):
        add(key)

    for key_var in ("PROPLINE_API_KEYS", "PROP_LINE_API_KEYS"):
        val = os.getenv(key_var, "").strip()
        if val:
            for part in val.split(","):
                add(part)

    for key_var in ("PROPLINE_API_KEY", "PROP_LINE_API_KEY", "API_KEY"):
        add(os.getenv(key_var, ""))

    for key_var in (
        "PROPLINE_API_KEY_BACKUP",
        "PROP_LINE_API_KEY_BACKUP",
        "PROPLINE_BACKUP_KEY",
        "API_KEY_BACKUP",
    ):
        add(os.getenv(key_var, ""))

    return keys


def get_api_key(now: datetime | None = None) -> str:
    keys = get_api_keys(now)
    return keys[0] if keys else ""


def plan_cycle_budget(
    keys: list[str],
    scan_sports: list[str],
    now_utc: datetime,
    quota_state_file: str | None,
    *,
    sport_priority: dict[str, float] | None = None,
    config=CONFIG,
) -> dict[str, Any]:
    """Decide which sports and auxiliary fetches fit in today's quota budget.

    Cron cadence is fixed, but its cost is not free: one bulk odds request per
    active sport, plus cached injuries/events/scores. This planner reads only
    the persisted quota state and cache timestamps, so it can run before any
    network call and trim or skip a cycle instead of spending the last
    requests and taking a 429 in the middle of the slate.
    """
    if not scan_sports:
        return {
            "skipped": False,
            "reason": "",
            "sports": [],
            "allow_injuries": False,
            "allow_scores": False,
            "available": 0,
            "reserve": 0,
        }

    per_key_budget = max(1, int(config.quota_daily_budget_per_key))
    total_budget = max(1, int(config.quota_daily_total_budget))
    cost_per_call = max(1.0, float(config.quota_credits_per_odds_call))

    # Work in quota credits, not HTTP calls: PropLine bills each /odds scan at
    # more than one credit once player props + fees are requested (observed
    # ~1.5). Unknown counts mean "fresh key", capped by the per-key budget so
    # out-of-band callers (MCP, dashboard) keep their headroom.
    usable_credits = 0
    for key in keys:
        remaining = remaining_quota_for_key(key, quota_state_file, now_utc)
        if remaining is None:
            usable_credits += per_key_budget
        else:
            usable_credits += max(0, min(int(remaining), per_key_budget))
    available = min(total_budget, usable_credits)

    et_now = now_utc.astimezone(ET_ZONE)
    reserve = (
        int(config.quota_prime_reserve_requests)
        if 12 <= et_now.hour < 17
        else 0
    )
    available = max(0, available - reserve)

    # Injuries, scores, events and freshness are free-tier / uncounted, so
    # they do not consume the /odds credit budget. Keep them on their cache
    # timers and never sacrifice them to "make room" for odds.
    scores_due = (
        _load_cached_json(GAME_RESULTS_CACHE_FILE, GAME_RESULTS_CACHE_TTL_SECONDS)
        is None
    )
    injuries_due = [
        sport
        for sport in scan_sports
        if _load_cached_json(f"injuries_cache_{sport}.json", 3600) is None
    ]
    allow_injuries = bool(injuries_due)
    allow_scores = scores_due

    if available < cost_per_call:
        return {
            "skipped": True,
            "reason": "daily request budget exhausted",
            "sports": [],
            "allow_injuries": allow_injuries,
            "allow_scores": allow_scores,
            "available": int(available),
            "reserve": reserve,
        }

    # Pace the spend: divide what is left by the cycles left before the 00:00
    # UTC reset, weighted by the market-activity curve so lineup/injury windows
    # get a bigger share than the mid-afternoon lull. Without pacing the planner
    # scans every sport every cycle and exhausts both keys by ~20:00 UTC.
    # ``max_sports`` is the hard ceiling from remaining credits; ``paced_sports``
    # is the activity-weighted pace. Always allow one sport per cycle when a
    # full call is affordable so tail credits are not stranded at the reset.
    weight = QUOTA_ACTIVITY_WEIGHT_BY_ET_HOUR.get(et_now.hour, 1.0)
    weighted_cycles = weighted_cycles_remaining(now_utc)
    affordable_sports = int(available // cost_per_call)
    paced_sports = int(
        (available * weight / weighted_cycles) // cost_per_call
    )
    max_sports = min(affordable_sports, max(paced_sports, 1))

    # Spend the limited slots on the sports currently in a high-value window
    # (or with a game inside the alert lead) before the rest.
    if sport_priority:
        scan_sports = sorted(
            scan_sports,
            key=lambda sport: -float(sport_priority.get(sport, 0.0)),
        )

    allowed_sports = scan_sports[: max(0, min(len(scan_sports), max_sports))]
    if not allowed_sports:
        return {
            "skipped": True,
            "reason": (
                f"needs {cost_per_call:g} credits per sport, only "
                f"{int(available)} available"
            ),
            "sports": [],
            "allow_injuries": allow_injuries,
            "allow_scores": allow_scores,
            "available": int(available),
            "reserve": reserve,
        }

    return {
        "skipped": False,
        "reason": "",
        "sports": allowed_sports,
        "allow_injuries": allow_injuries,
        "allow_scores": allow_scores,
        "available": int(available),
        "reserve": reserve,
    }


def get_telegram_credentials() -> tuple[str, str]:
    bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    return bot_token, chat_id


def get_discord_webhook() -> str:
    return os.getenv("DISCORD_WEBHOOK_URL", "").strip()


def _quota_state_path() -> str:
    return os.getenv("QUOTA_STATE_FILE", CONFIG.quota_state_file)


def _get_int_env(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


def _get_float_env(name: str, default: float) -> float:
    return _env_float(name, default)


# ---------------------------------------------------------------------------
# Scheduling helpers
# ---------------------------------------------------------------------------


def is_game_started(
    commence_time_str: str | None,
    now_utc: datetime,
    guard_minutes: float = 0.0,
) -> bool:
    """True when the event is live or within ``guard_minutes`` of kickoff.

    The guard exists because provider clocks are not always right: PropLine's
    team-sport start times can be 30 minutes late, so treating the advertised
    kickoff as final let alerts fire for games that were already under way.
    """
    if not commence_time_str or not isinstance(commence_time_str, str):
        return False
    try:
        dt = datetime.fromisoformat(commence_time_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt <= now_utc + timedelta(minutes=guard_minutes)
    except (ValueError, TypeError):
        return False


def select_scan_sports(
    configured: list[str] | None = None,
    cached: dict[str, Any] | None = None,
) -> list[str]:
    """
    Drop explicitly configured off-season sports and any sport whose latest
    cached scan saw zero events. This avoids spending one credit on empty
    slates while keeping sports that have never been scanned.
    """
    configured = configured or ACTIVE_SPORTS
    offseason_raw = os.getenv("WORKER_OFFSEASON_SPORTS", "")
    offseason = {
        item.strip().casefold()
        for item in offseason_raw.split(",")
        if item.strip()
    }
    candidates = [
        sport for sport in configured if sport.casefold() not in offseason
    ]
    if not cached:
        return candidates

    cached_sports = {
        str(sport) for sport in cached.get("sports", []) if sport
    }
    quote_counts: dict[str, int] = {}
    for quote in cached.get("quotes", []):
        sport = str(quote.get("sport") or "")
        if sport:
            quote_counts[sport] = quote_counts.get(sport, 0) + 1

    selected: list[str] = []
    for sport in candidates:
        if sport in cached_sports and quote_counts.get(sport, 0) == 0:
            print(
                f"Skipping {sport}: the latest cached scan found no upcoming "
                "or live events (off-season or empty slate)."
            )
            continue
        selected.append(sport)
    return selected


# ---------------------------------------------------------------------------
# Alert keys & deduplication
# ---------------------------------------------------------------------------


def _prop_player_identity(opp: dict[str, Any]) -> str:
    """Stable player key so two players never share a prop alert identity."""
    if not is_player_prop_quote(opp):
        return ""
    return str(
        opp.get("player_id")
        or _normalize_player_name(opp.get("player_name"))
        or ""
    )


def build_alert_key(opp: dict[str, Any]) -> str:
    """{game_id}_{market}_{selection}_{line}[_{player}] — sportsbook is
    excluded from the dedup key so the same prop market cannot alert for
    multiple books within the 48h history window."""
    game_id = str(opp.get("event_id") or opp.get("game_id") or "")
    market = str(opp.get("market") or opp.get("market_key") or "")
    selection = str(opp.get("selection") or "")
    line_val = opp.get("line") if opp.get("line") is not None else opp.get("point")
    line_str = str(line_val) if line_val is not None else "None"
    base = f"{game_id}_{market}_{selection}_{line_str}"
    player = _prop_player_identity(opp)
    return f"{base}_{player}" if player else base


def build_arbitrage_alert_key(arb: dict[str, Any]) -> str:
    """arb_{game_id}_{market}[_{player}][_{line}]_{sorted_legs}"""
    game_id = str(arb.get("event_id") or "")
    market = str(arb.get("market") or arb.get("market_key") or "")
    parts = ["arb", game_id, market]
    player = str(arb.get("player_id") or arb.get("player_name") or "")
    if player:
        parts.append(player)
    line = arb.get("line")
    if line is not None:
        parts.append(str(line))
    legs_repr = "-".join(
        sorted(
            f"{leg.get('selection')}_{leg.get('sportsbook')}"
            for leg in arb.get("legs", [])
        )
    )
    parts.append(legs_repr)
    return "_".join(parts)


def load_alert_history(path: str = ALERT_HISTORY_FILE) -> dict[str, dict[str, Any]]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
            return data if isinstance(data, dict) else {}
    except Exception as error:
        print(f"Warning: Could not read {path}: {error}. Starting with empty history.")
        return {}


def save_alert_history(
    history: dict[str, dict[str, Any]], path: str = ALERT_HISTORY_FILE
) -> None:
    try:
        _atomic_write_json(path, history)
    except Exception as error:
        print(f"Error: Failed to save {path}: {error}", file=sys.stderr)


def clean_expired_history(
    history: dict[str, dict[str, Any]],
    now_ts: float,
    max_age_seconds: float = MAX_HISTORY_AGE_SECONDS,
) -> dict[str, dict[str, Any]]:
    cleaned = {}
    for key, entry in history.items():
        if not isinstance(entry, dict):
            continue
        timestamp = entry.get("timestamp")
        if isinstance(timestamp, (int, float)) and (now_ts - timestamp) <= max_age_seconds:
            cleaned[key] = entry
    return cleaned


def should_alert(
    key: str,
    current_ev: float,
    history: dict[str, dict[str, Any]],
    min_increase: float = DEFAULT_MIN_EV_INCREASE_FOR_RE_ALERT,
) -> bool:
    if key not in history:
        return True
    prev_entry = history[key]
    prev_ev = float(prev_entry.get("ev", 0.0))
    return (current_ev - prev_ev) >= min_increase


def should_alert_arbitrage(
    key: str,
    current_roi: float,
    history: dict[str, dict[str, Any]],
    min_increase: float = DEFAULT_MIN_ROI_INCREASE_FOR_ARB,
) -> bool:
    if key not in history:
        return True
    prev_entry = history[key]
    prev_roi = float(prev_entry.get("roi", 0.0))
    return (current_roi - prev_roi) >= min_increase


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def format_kelly_units(
    stake: float, bankroll: float = CONFIG.bankroll, max_single_bet: float = MAX_SINGLE_BET
) -> str:
    """
    Format a Kelly stake in 0.25u increments (1u = 1% of bankroll), capped at
    ``max_single_bet``.
    """
    effective_stake = min(stake, max_single_bet)
    unit_size = bankroll * 0.01
    if effective_stake <= 0 or unit_size <= 0:
        return "0u"
    raw_units = effective_stake / unit_size
    rounded = round(raw_units * 4) / 4
    if rounded == 0 and effective_stake > 0:
        rounded = 0.25
    if rounded.is_integer():
        return f"{int(rounded)}u"
    return f"{rounded:g}u"


def _format_american(odds_american: Any, odds_decimal: Any) -> str:
    if odds_american is not None:
        try:
            odds_str = f"{int(odds_american):+d}"
        except (ValueError, TypeError):
            odds_str = str(odds_american)
    elif odds_decimal is not None:
        try:
            odds_str = f"{decimal_to_american(float(odds_decimal)):+d}"
        except Exception:
            odds_str = "N/A"
    else:
        odds_str = "N/A"
    if odds_decimal is not None:
        try:
            odds_str += f" ({float(odds_decimal):.2f})"
        except (ValueError, TypeError):
            pass
    return odds_str


def _format_point(value: Any, signed: bool = False) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return f"{number:+g}" if signed else f"{number:g}"


def _short_odds(odds_american: Any, odds_decimal: Any) -> str:
    """American price only, for the condensed alert layout."""
    if odds_american is not None:
        try:
            return f"{int(odds_american):+d}"
        except (ValueError, TypeError):
            return str(odds_american)
    if odds_decimal is not None:
        try:
            return f"{decimal_to_american(float(odds_decimal)):+d}"
        except Exception:
            pass
    return "N/A"


def _escaped(value: Any) -> str:
    """Escape user/feed text for Telegram HTML parse mode."""
    return html.escape(str(value if value is not None else ""), quote=True)


# Empirical grade adjustments from settled December 2026 props (940 settled,
# flat-stake): sport x market ROI shrunk toward the pooled mean. Only cells
# with n >= 15 settled bets adjust the grade; everything else is neutral (0).
# Mainline adjustments are fitted the same way from settled mainline alerts
# (see refit_grades.py); both tables refit every
# CONFIG.grading_refit_every_settled newly settled bets.
_MARKET_GRADE_ADJUSTMENTS: dict[tuple[str, str], float] = {
    ("NBA", "player_points_rebounds"): 6.0,
    ("NBA", "player_threes"): 4.0,
    ("NBA", "player_assists"): 3.0,
    ("NHL", "player_shots_on_goal"): 3.0,
    ("NBA", "player_rebounds_assists"): 2.0,
    ("NBA", "player_points"): -4.0,
    ("NBA", "player_points_assists"): -4.0,
    ("NBA", "player_rebounds"): -1.0,
    ("NFL", "player_receptions"): -6.0,
    ("NHL", "player_blocked_shots"): -6.0,
}

# Settled-mainline adjustments (game_results-settled ledger alerts, first fit
# 2026-12-31 via refit_grades.py: 107 settled mainlines). Keys are
# (sport, base market_key); cells with n >= 15 settled bets only.
_MAINLINE_MARKET_GRADE_ADJUSTMENTS: dict[tuple[str, str], float] = {
    ("NBA", "h2h"): 5.0,
    ("NCAAB", "h2h"): -4.0,
    ("NCAAB", "totals"): 4.0,
    ("NCAAF", "totals"): 1.0,
    ("NHL", "totals"): -7.0,
}


def _ev_grade_base(ev_pct: float) -> float:
    """0-100 base grade from reported EV, peaking in the 6-12% sweet spot.

    Calibrated to settled buckets (5-6% lost money; 6-12% ran +13-16%;
    12%+ degraded on stale lines): ramps 30->85 across 4->8% EV, plateaus
    85-88 across 8-12%, then decays to 45 by 20%+ (stale-line penalty).
    """
    ev = float(ev_pct)
    if ev < 4.0:
        return max(0.0, 30.0 - (4.0 - ev) * 10.0)
    if ev < 8.0:
        return 30.0 + (ev - 4.0) * (85.0 - 30.0) / 4.0
    if ev < 12.0:
        return 85.0 + (ev - 8.0) * (88.0 - 85.0) / 4.0
    if ev < 20.0:
        return 88.0 - (ev - 12.0) * (88.0 - 45.0) / 8.0
    return 45.0


def _alert_grade(opp: dict[str, Any]) -> int | None:
    """0-100 quality grade for an alert row; None when ungradeable.

    Props: EV inverted-U + ProphetX/Novig target penalty (-6) + Over-side
    penalty (-4) + shrunk sport x market adjustments. Mainlines: same EV
    curve (fitted on settled props as the only sample) + shrunk mainline
    market adjustments only — no book/side penalties, which were prop-
    specific findings. Both refit via refit_grades.py every
    CONFIG.grading_refit_every_settled newly settled bets.
    """
    try:
        ev_pct = float(opp.get("ev_pct", 0.0))
    except (TypeError, ValueError):
        return None
    if not math.isfinite(ev_pct):
        return None
    grade = _ev_grade_base(ev_pct)
    sport = str(opp.get("sport") or "").strip().upper()
    market_key = str(opp.get("market_key") or "").split(":", 1)[0].casefold()
    if is_player_prop_quote(opp):
        book_key = str(opp.get("bookmaker_key") or "").strip().casefold()
        if book_key in ("prophetx", "novig"):
            grade -= 6.0
        if str(opp.get("selection") or "").strip().casefold() == "over":
            grade -= 4.0
        grade += _MARKET_GRADE_ADJUSTMENTS.get((sport, market_key), 0.0)
    else:
        grade += _MAINLINE_MARKET_GRADE_ADJUSTMENTS.get((sport, market_key), 0.0)
    return max(0, min(100, int(round(grade))))


def _grade_suffix(opp: dict[str, Any]) -> str:
    """Compact ' · Grade 82' suffix for the alert money line ('' if none)."""
    grade = _alert_grade(opp)
    return f" · Grade {grade}" if grade is not None else ""


_SPORT_EMOJIS = {
    "NBA": "🏀",
    "WNBA": "🏀",
    "NCAAB": "🏀",
    "NFL": "🏈",
    "NCAAF": "🏈",
    "NHL": "🏒",
    "MLB": "⚾",
    "UFC": "🥊",
    "MMA": "🥊",
    "MLS": "⚽",
}
_ORDINAL_EMOJIS = {1: "1️⃣", 2: "2️⃣", 3: "3️⃣", 4: "4️⃣"}


def _sport_emoji(sport: Any) -> str:
    return _SPORT_EMOJIS.get(str(sport or "").strip().upper(), "🏅")


def _short_prop_label(opp: dict[str, Any]) -> str:
    key = str(opp.get("market_key") or "").split(":", 1)[0].casefold()
    label = PLAYER_PROP_LABELS.get(key) or str(opp.get("market") or "")
    return label.replace("Player ", "").strip()


def _alert_stake_text(opp: dict[str, Any]) -> str:
    """Recommended stake in units, or a compact verify marker."""
    if "verify" in str(opp.get("flags") or ""):
        return "⚠️ verify"
    raw_stake = opp.get("kelly_stake")
    if raw_stake is None and opp.get("fair_probability") and opp.get("odds_decimal"):
        try:
            from ev_engine import calculate_kelly

            quote_fraction = opp.get("kelly_fraction", CONFIG.kelly_fraction)
            net_decimal = float(opp.get("odds_decimal_net", opp["odds_decimal"]))
            raw_stake = calculate_kelly(
                CONFIG.bankroll,
                float(opp["fair_probability"]),
                net_decimal,
                quote_fraction,
            )
            raw_stake = min(float(raw_stake), CONFIG.bankroll * CONFIG.max_bet_pct)
        except Exception:
            raw_stake = 0.0
    stake = min(float(raw_stake or 0.0), MAX_SINGLE_BET)
    return format_kelly_units(stake)


def format_telegram_alert(opp: dict[str, Any]) -> str:
    """Format a +EV opportunity for Telegram HTML (concise, scannable)."""
    sport = _escaped(opp.get("sport") or "Unknown")
    matchup = _escaped(opp.get("matchup") or "Unknown Matchup")
    selection = _escaped(opp.get("selection") or "")
    market_raw = str(opp.get("market") or opp.get("market_key") or "")
    line = opp.get("line") if opp.get("line") is not None else opp.get("point")
    player_name = str(opp.get("player_name") or "").strip()
    prop = is_player_prop_quote(opp)

    if prop:
        label = _escaped(_short_prop_label(opp))
        parts = []
        if player_name:
            parts.append(f"{_escaped(player_name)} — {selection}")
        else:
            parts.append(selection)
        if line is not None:
            parts.append(_format_point(line))
        if label:
            parts.append(label)
        bet_line = " ".join(part for part in parts if part)
    else:
        if "team" in market_raw.lower():
            market_label = f"{opp.get('team', '')} Team Total".strip()
        elif "spread" in market_raw.lower():
            market_label = "Spread"
        elif "total" in market_raw.lower():
            market_label = "Total"
        elif "h2h" in market_raw.lower() or "moneyline" in market_raw.lower():
            market_label = "Moneyline"
        else:
            market_label = market_raw
        market_label = _escaped(market_label)
        player_prefix = f"{_escaped(player_name)} " if player_name else ""
        if line is not None:
            line_text = _format_point(line, signed="spread" in market_raw.lower())
            bet_line = f"{player_prefix}{selection} {line_text} ({market_label})"
        else:
            bet_line = (
                f"{player_prefix}{selection} ({market_label})"
                if market_label
                else f"{player_prefix}{selection}"
            )

    odds_american = opp.get("odds_american")
    odds_decimal = opp.get("odds_decimal")
    sportsbook_raw = str(opp.get("sportsbook") or "Unknown")
    sportsbook = sportsbook_raw.strip().lower()
    # Base odds string (american only, via _short_odds).
    odds_str = _escaped(_short_odds(odds_american, odds_decimal))
    # For novig and prophetx, append the decimal price in parentheses
    # (e.g. +170 → (2.70)) so readers see the implied decimal alongside
    # the american price.
    if sportsbook in ("novig", "prophetx") and odds_decimal is not None:
        try:
            odds_str = f"{odds_str} ({float(odds_decimal):.2f})"
        except Exception:
            pass
    sportsbook = _escaped(sportsbook_raw)
    ev_pct = float(opp.get("ev_pct", 0.0))
    header = "🚨 <b>+EV Prop</b>" if prop else "🚨 <b>+EV Mainline</b>"

    stake_line = f"💵 <b>{_alert_stake_text(opp)}</b>"
    required = _finite_positive(
        opp.get("min_bet_amount")
        if opp.get("min_bet_amount") is not None
        else opp.get("required_stake")
    )
    if required is not None:
        stake_line += f" · min ${required:,.2f}"

    return (
        f"{header}\n\n"
        f"{_sport_emoji(opp.get('sport'))} <b>{sport}</b> · {matchup}\n"
        f"🎯 {bet_line}\n"
        f"💰 <b>{sportsbook}</b> {odds_str} · <b>+{ev_pct:.1f}% EV</b>{_grade_suffix(opp)}\n"
        f"{stake_line}"
    )


def _arb_leg_display(leg: dict[str, Any], arb: dict[str, Any]) -> str:
    selection = _escaped(leg.get("selection") or "")
    player_name = str(
        leg.get("player_name") or arb.get("player_name") or ""
    ).strip()
    line = leg.get("line") if leg.get("line") is not None else arb.get("line")
    if player_name:
        line_text = f" {_format_point(line)}" if line is not None else ""
        return f"{_escaped(player_name)} {selection}{line_text}"
    if line is not None:
        market_text = str(arb.get("market") or "").casefold()
        signed = "spread" in market_text
        return f"{selection} {_format_point(line, signed=signed)}"
    return selection


def format_telegram_arbitrage_alert(arb: dict[str, Any]) -> str:
    """Format an arbitrage opportunity for Telegram HTML (concise)."""
    sport = str(arb.get("sport") or "Unknown")
    matchup = _escaped(arb.get("matchup") or "Unknown Matchup")
    market = str(arb.get("market") or "")
    market_line = f"🎯 {_escaped(market)}\n" if market else ""
    total_stake = float(arb.get("total_stake", 0.0))
    profit = float(arb.get("profit", 0.0))
    roi_pct = float(arb.get("roi_pct", 0.0))
    legs_html = []
    for index, leg in enumerate(arb.get("legs", []), start=1):
        book = _escaped(leg.get("sportsbook") or "")
        bet_display = _arb_leg_display(leg, arb)
        stake = float(leg.get("stake", 0.0))
        odds_str = _escaped(
            _short_odds(leg.get("odds_american"), leg.get("odds_decimal"))
        )
        badge = _ORDINAL_EMOJIS.get(index, f"{index}.")
        legs_html.append(
            f"{badge} {bet_display} · {book} {odds_str} · ${stake:,.0f}"
        )

    legs_text = "\n".join(legs_html)

    return (
        f"⚡ <b>ARB</b>\n\n"
        f"{_sport_emoji(sport)} <b>{_escaped(sport)}</b> · {matchup}\n"
        f"{market_line}"
        f"💵 <b>+${profit:,.2f} (+{roi_pct:.1f}% ROI)</b> · ${total_stake:,.0f} staked\n\n"
        f"{legs_text}"
    )


def format_welcome_guide(greeting_name: str | None = None) -> str:
    greeting = (
        f"👋 <b>Welcome to Not Your Bookie Edge, {_escaped(greeting_name)}!</b> 🎯"
        if greeting_name
        else "👋 <b>Welcome to Not Your Bookie Edge!</b> 🎯"
    )
    return (
        f"{greeting}\n\n"
        f"Here is your quick-start guide on how our automated mathematical alerts work and how to maximize your profits:\n\n"
        f"📚 <b>Need-to-Know Terms:</b>\n\n"
        f"• <b>What is +EV (Expected Value)?</b>\n"
        f"We scan thousands of real-time odds against Pinnacle (the sharpest bookmaker in the world). When a sportsbook misprices a line, we get a mathematical edge over the house. Over time, betting +EV is mathematically proven to generate profit.\n\n"
        f"• <b>What is a 'Unit' (u)?</b>\n"
        f"A unit is a standardized bet size based on <b>your own bankroll</b>:\n"
        f"👉 <b>1 unit (1u) = 1% of your total betting bankroll.</b>\n"
        f"<i>Examples:</i>\n"
        f"• $500 bankroll ➔ 1u = $5 (0.5u = $2.50, 0.75u = $3.75)\n"
        f"• $1,000 bankroll ➔ 1u = $10 (0.75u = $7.50, 1.25u = $12.50)\n"
        f"• $5,000 bankroll ➔ 1u = $50 (0.5u = $25.00, 1.5u = $75.00)\n"
        f"Never risk more than the recommended unit size to protect against normal variance.\n\n"
        f"• <b>What is an Arbitrage Alert (⚡)?</b>\n"
        f"A 100% risk-free trade where two sportsbooks disagree on odds. You bet both sides and lock in a guaranteed profit before the game even starts. Minimum ${ARB_MIN_PROFIT_DOLLARS:,.2f} guaranteed profit, any ROI above 1%.\n\n"
        f"• <b>Fair Odds:</b>\n"
        f"The true 'no-vig' probability. As long as your book offers odds equal to or better than Fair Odds, the bet has positive value.\n\n"
        f"📱 <b>Books We Scan:</b>\n"
        f"DraftKings, FanDuel, BetMGM, Fanatics, theScore Bet, Novig, ProphetX, and Pinnacle (reference only).\n"
        f"Arbitrage requires two <b>different</b> books on each leg — Pinnacle is never used as a betting leg.\n\n"
        f"🏟️ <b>Sports We Scan:</b>\n"
        f"NFL, NCAAF, NBA, WNBA, NCAAB, NHL, UFC (when in season). "
        f"Only sports with upcoming games are scanned to save resources.\n\n"
        f"⚠️ <b>Responsible Gambling:</b>\n"
        f"If betting stops being fun, call 1-800-GAMBLER (24/7, free, confidential).\n\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📖 <b>How to Read Alerts:</b>\n"
        f"1. <b>🎯 Bet / Line:</b> The exact wager to select (prop or mainline).\n"
        f"2. <b>💰 Price:</b> The sportsbook and odds to take, plus the EV% edge.\n"
        f"3. <b>💵 Stake:</b> The recommended unit size to place (e.g., 0.5u, 1u).\n\n"
        f"⚡ <b>Pro-Tip:</b> Lines move fast! When an alert drops, place your wager promptly before the sportsbook adjusts the price."
    )


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------


def send_telegram_message(
    bot_token: str, chat_id: str, message: str, timeout: int = 15
) -> bool:
    """Send a message via Telegram Bot API sendMessage using an IPv4 session."""
    if not bot_token or not chat_id:
        return False
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    session = _new_telegram_session()
    try:
        for attempt in range(3):
            response = session.post(url, json=payload, timeout=timeout)
            if response.status_code == 200:
                return True
            if response.status_code == 429 and attempt < 2:
                retry_after = 3
                try:
                    retry_after = int(
                        (response.json().get("parameters") or {}).get(
                            "retry_after", retry_after
                        )
                    )
                except (ValueError, TypeError, AttributeError):
                    pass
                retry_after = max(1, min(retry_after, 30))
                print(
                    f"Telegram rate limited (HTTP 429); retrying in {retry_after}s.",
                    file=sys.stderr,
                )
                time.sleep(retry_after)
                continue
            print(
                f"Telegram API error (HTTP {response.status_code}): {response.text}",
                file=sys.stderr,
            )
            return False
        return False
    except requests.RequestException as error:
        print(f"Telegram request failed: {error}", file=sys.stderr)
        return False
    finally:
        session.close()


def _plain_text(message: str) -> str:
    import re

    text = re.sub(r"<[^>]+>", "", message)
    return html.unescape(text)


def send_discord_message(
    webhook_url: str, message: str, timeout: int = 15
) -> bool:
    """Optional Discord fallback for installs that still configure a webhook."""
    if not webhook_url:
        return False
    try:
        response = requests.post(
            webhook_url,
            json={"content": _plain_text(message)[:1900]},
            timeout=timeout,
        )
        if response.status_code in {200, 204}:
            return True
        print(
            f"Discord webhook error (HTTP {response.status_code}): {response.text}",
            file=sys.stderr,
        )
    except requests.RequestException as error:
        print(f"Discord request failed: {error}", file=sys.stderr)
    return False


def dispatch_alert(message: str) -> bool:
    """Send Telegram first, then fall back to Discord if configured."""
    bot_token, chat_id = get_telegram_credentials()
    if bot_token and chat_id and send_telegram_message(bot_token, chat_id, message):
        return True
    webhook = get_discord_webhook()
    if webhook and send_discord_message(webhook, message):
        return True
    return False


def check_and_welcome_new_members(bot_token: str, chat_id: str) -> int:
    if not bot_token or not chat_id:
        return 0
    url = f"https://api.telegram.org/bot{bot_token}/getUpdates"
    session = _new_telegram_session()
    welcomed = 0
    try:
        response = session.get(url, params={"timeout": 1, "allowed_updates": ["message"]}, timeout=8)
        if response.status_code != 200:
            return 0
        data = response.json()
        updates = data.get("result", [])
        if not updates:
            return 0

        latest_update_id = None
        new_member_names = []

        for update in updates:
            latest_update_id = update.get("update_id")
            message = update.get("message", {})
            msg_chat = message.get("chat", {})
            if str(msg_chat.get("id")) != str(chat_id):
                continue
            new_users = message.get("new_chat_members", [])
            for user in new_users:
                if user.get("is_bot"):
                    continue
                name = user.get("first_name") or user.get("username") or "there"
                new_member_names.append(html.escape(name))

        if latest_update_id is not None:
            session.get(url, params={"offset": latest_update_id + 1, "timeout": 0}, timeout=5)

        if new_member_names:
            names_text = ", ".join(new_member_names)
            welcome_text = format_welcome_guide(greeting_name=names_text)
            success = send_telegram_message(bot_token, chat_id, welcome_text)
            if success:
                welcomed = len(new_member_names)
                print(f"Welcomed {welcomed} new member(s): {names_text}")

    except Exception as error:
        print(f"Warning: Failed to check for new members: {error}", file=sys.stderr)
    finally:
        session.close()

    return welcomed


# ---------------------------------------------------------------------------
# Cache & scan persistence
# ---------------------------------------------------------------------------


# Fields retained when caching quotes. Trimming keeps cached_odds.json small
# (was 130MB+ with full quotes) and avoids disk-I/O hangs on slow VPS disks.
_QUOTE_CACHE_FIELDS = frozenset({
    "sport", "event_id", "matchup", "kickoff", "is_live", "completed",
    "market", "market_key", "period", "team", "point", "expected_outcomes",
    "selection", "sportsbook", "bookmaker_key", "odds_american", "odds_decimal",
    "odds_american_net", "odds_decimal_net", "fee_rule",
    "price_format", "liquidity", "liquidity_updated_at", "last_update",
    "last_change_at", "last_seen_at", "book_updated_at",
    "is_player_prop", "player_id", "player_name", "line_type",
    "outcome_line_type", "payout_multiplier",
})


def _trim_quote(quote: dict[str, Any]) -> dict[str, Any]:
    # Quotes parsed by ``propline_api.parse_odds_payload`` already contain only
    # these fields, so avoid copying 130k dicts per scan.
    if not quote.keys() - _QUOTE_CACHE_FIELDS:
        return quote
    return {key: quote.get(key) for key in _QUOTE_CACHE_FIELDS if key in quote}


def save_cached_odds(
    quotes: list[dict[str, Any]],
    opportunities: list[dict[str, Any]],
    arbitrage: list[dict[str, Any]],
    sports: list[str],
    now_utc: datetime,
    path: str = CACHED_ODDS_FILE,
) -> None:
    data = {
        "cached_at": now_utc.isoformat(),
        "sports": sports,
        "quotes_count": len(quotes),
        "opportunities_count": len(opportunities),
        "arbitrage_count": len(arbitrage),
        "quotes": [_trim_quote(q) for q in quotes],
        "opportunities": opportunities,
        "arbitrage": arbitrage,
    }
    try:
        _atomic_write_json(path, data)
    except Exception as error:
        print(f"Error: Failed to save cached odds to {path}: {error}", file=sys.stderr)


def load_cached_odds(path: str = CACHED_ODDS_FILE) -> dict[str, Any] | None:
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
            return data if isinstance(data, dict) else None
    except Exception as error:
        print(f"Warning: Failed to load {path}: {error}")
        return None


def _database_path() -> str:
    return os.getenv("BETS_DB_PATH", os.path.join("data", "bets.db"))


def persist_scan_to_database(
    observed_at: datetime,
    opportunities: list[dict[str, Any]],
    pinnacle_snapshots: list[dict[str, Any]],
) -> None:
    """
    Log +EV rows and Pinnacle snapshots to ``data/bets.db``.

    SQLite's transaction commit is atomic; ``database.log_scan`` wraps all
    inserts for the scan in one transaction. Prop +EV rows are logged with
    their consensus fair probability; prop CLV snapshots are not written yet.
    """
    eligible = list(opportunities)
    snapshots = [
        snapshot
        for snapshot in pinnacle_snapshots
        if not str(snapshot.get("market_key") or "")
        .split(":", 1)[0]
        .casefold()
        .startswith("player_")
    ]
    if not eligible and not snapshots:
        return
    try:
        import database

        database.DB_PATH = _database_path()
        database.log_scan(
            str(uuid4()),
            observed_at.isoformat(),
            eligible,
            snapshots,
        )
    except Exception as error:
        print(
            f"Warning: Could not log scan to {_database_path()}: {error}",
            file=sys.stderr,
        )


def finalize_pending_opportunities(observed_at: datetime) -> None:
    """Finalize a bounded batch of settled CLV rows (never called in dry-run)."""
    try:
        import database

        database.DB_PATH = _database_path()
        finalized = database.finalize_started_opportunities(
            observed_at, limit=FINALIZE_BATCH_SIZE
        )
        if finalized:
            print(f"Finalized {finalized} settled CLV rows.")
    except Exception as error:
        print(f"Warning: Could not finalize CLV rows: {error}", file=sys.stderr)


def persist_alerts_to_ledger(entries: list[dict[str, Any]]) -> None:
    """Write all dispatched alerts in one tiny transaction, not one per quote."""
    if not entries:
        return
    try:
        import database

        database.DB_PATH = _database_path()
        database.log_alerts(entries)
    except Exception as error:
        print(
            f"Warning: Could not log alerts to {_database_path()}: {error}",
            file=sys.stderr,
        )


def persist_game_results(results: list[dict[str, Any]]) -> int | None:
    """Store graded finals for outcome backtesting, separate from alerting."""
    if not results:
        return 0
    try:
        import database

        database.DB_PATH = _database_path()
        return database.record_game_results(results)
    except Exception as error:
        print(
            f"Warning: Could not record game results to {_database_path()}: {error}",
            file=sys.stderr,
        )
        return None


def refresh_game_results(api_key: str) -> int:
    """Refresh completed scores once per day using the free scores endpoint.

    The response is cached on disk, so a 2-minute cron never makes more than
    one set of free requests per day. Only finals with both scores are stored.
    """
    if not api_key:
        return 0
    if _load_cached_json(GAME_RESULTS_CACHE_FILE, GAME_RESULTS_CACHE_TTL_SECONDS) is not None:
        return 0

    sport_key_to_label = {key: label for label, key in SPORT_CONFIG.items()}
    results: list[dict[str, Any]] = []
    for label in sorted(AUTO_INCLUDE_SPORTS):
        sport_key = SPORT_CONFIG.get(label)
        if not sport_key:
            continue
        events = fetch_scores(sport_key, api_key, days_from=GAME_RESULTS_LOOKBACK_DAYS)
        for event in events:
            if not isinstance(event, dict) or not event.get("id"):
                continue
            home_score = event.get("home_score")
            away_score = event.get("away_score")
            if home_score is None or away_score is None:
                continue
            results.append(
                {
                    "sport": sport_key_to_label.get(str(event.get("sport_key") or ""), label),
                    "event_id": str(event["id"]),
                    "home_team": str(event.get("home_team") or ""),
                    "away_team": str(event.get("away_team") or ""),
                    "home_score": home_score,
                    "away_score": away_score,
                    "completed": True,
                    "settled_at": str(
                        event.get("state_updated_at")
                        or datetime.now(timezone.utc).isoformat()
                    ),
                    "source": "propline_scores",
                }
            )

    stored = persist_game_results(results)
    if stored is None:
        return 0
    _save_cached_json(
        GAME_RESULTS_CACHE_FILE,
        {"results": results, "sports": sorted(AUTO_INCLUDE_SPORTS)},
    )
    print(f"Recorded {stored} completed game results for outcome backtests.")
    return stored


# ---------------------------------------------------------------------------
# Prompt/fetch helpers
# ---------------------------------------------------------------------------

_RETRY_AFTER_RE = re.compile(r"Retry after\s+(\d+)\s+seconds", re.IGNORECASE)


def _max_retry_after_seconds(errors: list[str]) -> int:
    """Largest ``Retry after N seconds`` in a batch of PropLine errors."""
    values: list[int] = []
    for error in errors or []:
        match = _RETRY_AFTER_RE.search(str(error))
        if not match:
            continue
        try:
            values.append(int(match.group(1)))
        except ValueError:
            continue
    return max(values) if values else 0


def fetch_odds_with_fallback(
    sports: list[str],
    keys: list[str],
    mode: str = "upcoming",
    now: datetime | None = None,
    quota_state_file: str | None = None,
    failover_threshold: int = CONFIG.quota_failover_threshold,
) -> tuple[dict[str, Any], str]:
    """
    Fetch odds with automatic failover when the active key is low, rate limited,
    or rejected. One request is made per sport per key (no per-event polling).
    """
    if not keys:
        return {
            "quotes": [],
            "errors": ["No PropLine API key configured."],
            "warnings": [],
            "request_count": 0,
            "quota": {},
        }, ""

    last_result: dict[str, Any] = {"quotes": [], "errors": [], "warnings": [], "quota": {}}
    used_key = keys[0]

    for index, key in enumerate(keys):
        used_key = key
        key_label = f"Key #{index + 1}"
        # The planner already trimmed the sport list to fit the remaining
        # credits. Only an empty key is skipped here; a key with a handful of
        # credits left must still be used, otherwise the last requests are
        # stranded and the next key (often already at zero) absorbs a 429.
        known_remaining = remaining_quota_for_key(key, quota_state_file)
        if known_remaining is not None and known_remaining <= 0:
            print(
                f"Skipping PropLine {key_label}: 0 requests left.",
                file=sys.stderr,
            )
            continue
        print(f"Fetching odds using PropLine {key_label}...")
        result = run_api(
            sports,
            mode=mode,
            api_key=key,
            now=now,
            quota_state_file=quota_state_file,
            failover_threshold=failover_threshold,
        )
        last_result = result

        errors = result.get("errors", [])
        has_quota_or_auth_error = any(
            ("429" in err or "quota" in err.lower() or "401" in err or "rejected" in err.lower())
            for err in errors
        )

        remaining = result.get("quota", {}).get("X-Daily-Remaining")

        if quota_state_file:
            record_quota(key, result.get("quota", {}), quota_state_file, now)

        if has_quota_or_auth_error:
            # A 429 whose Retry-After runs to the 00:00 UTC reset is daily
            # exhaustion, not a short burst limit. Persist zero so the next
            # cycle's planner skips the key instead of retrying every 2 min.
            retry_after = _max_retry_after_seconds(errors)
            if quota_state_file and retry_after > 600:
                record_quota(
                    key,
                    {"X-Daily-Remaining": "0"},
                    quota_state_file,
                    now,
                )
            if index + 1 < len(keys):
                next_label = f"Key #{index + 2}"
                print(
                    f"Warning: PropLine {key_label} is rate-limited "
                    f"({remaining} remaining). Rolling over to {next_label}...",
                    file=sys.stderr,
                )
                continue

        return result, used_key

    if not last_result.get("quotes") and not last_result.get("errors"):
        return {
            "quotes": [],
            "errors": ["All PropLine keys are exhausted for today (0 requests left)."],
            "warnings": [],
            "request_count": 0,
            "quota": {},
        }, used_key
    return last_result, used_key


def apply_arbitrage_size_limits(
    arb: dict[str, Any],
    max_leg_stake: float | None = None,
    max_total_stake: float | None = None,
    rounding_step: int = 1,
) -> bool:
    """Apply the per-leg and total-stake limits to an arbitrage card in place."""
    legs = arb.get("legs") or []
    if len(legs) != 2:
        return False
    odds = [float(leg.get("odds_decimal", 0.0)) for leg in legs]
    if any(price <= 1 for price in odds):
        return False
    requested_total = int(float(arb.get("total_stake", 0)))
    if max_total_stake is not None and requested_total > int(max_total_stake):
        requested_total = int(max_total_stake)
    sizing = size_arbitrage_stakes(
        odds,
        requested_total,
        rounding_step,
        max_leg_stake=max_leg_stake,
    )
    if sizing is None:
        return False
    total, stakes, profit, guaranteed_payout = sizing
    arb["total_stake"] = total
    arb["profit"] = profit
    arb["roi_pct"] = round(profit / total * 100, 2) if total else 0.0
    arb["locked_payout"] = round(guaranteed_payout, 2)
    arb["stake_reduced"] = total < requested_total
    for leg, stake in zip(legs, stakes):
        leg["stake"] = stake
        leg["payout"] = round(stake * float(leg["odds_decimal"]), 2)
    return True


def filter_eligible_arbs(
    raw_arbs: list[dict[str, Any]],
    now_utc: datetime,
    min_arb_roi: float,
    max_bet_cap: float,
    min_profit_dollars: float = ARB_MIN_PROFIT_DOLLARS,
) -> list[dict[str, Any]]:
    """Keep arbs that stay eligible after the stake caps are applied.

    ``find_arbitrage_opportunities`` sizes at a larger target stake, so
    re-capping the total to $300 lowers the guaranteed profit. An arb that
    drops below ``min_profit_dollars`` at the capped stake is not alertable and
    must not be cached.
    """
    valid: list[dict[str, Any]] = []
    for arb in raw_arbs:
        commence_time = arb.get("kickoff") or arb.get("commence_time")
        if is_game_started(
            commence_time, now_utc, CONFIG.prestart_guard_minutes
        ):
            continue
        if not apply_arbitrage_size_limits(
            arb,
            max_leg_stake=max_bet_cap,
            max_total_stake=ARB_MAX_TOTAL_STAKE_DOLLARS,
            rounding_step=1,
        ):
            continue
        if float(arb.get("roi_pct", 0.0)) < min_arb_roi:
            continue
        if float(arb.get("profit", 0.0)) < min_profit_dollars - 1e-9:
            continue
        if any(
            float(leg.get("stake", 0.0)) > max_bet_cap
            for leg in arb.get("legs", [])
        ):
            continue
        valid.append(arb)
    return valid


# ---------------------------------------------------------------------------
# Peer-to-peer exchange capacity
# ---------------------------------------------------------------------------


def _finite_positive(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def is_p2p_exchange(entry: dict[str, Any]) -> bool:
    """True for the exchanges whose fills must be verified before alerting."""
    key = str(entry.get("bookmaker_key") or "").strip().casefold()
    if key and key in CONFIG.p2p_exchange_bookmaker_keys:
        return True
    name = str(entry.get("sportsbook") or "").strip().casefold()
    return name in {"prophetx", "novig"}


def exchange_capacity_rejection(
    entry: dict[str, Any], required_stake: float
) -> str | None:
    """Reason to withhold an alert when an exchange cannot fill the bet.

    Returns ``None`` for non-exchange venues. Exchanges with no reported size,
    or whose available size at the quoted price is below the required stake
    times ``liquidity_buffer_multiplier``, are rejected so race conditions do
    not leave a bet unfilled (or a hedge leg unmatched).
    """
    if not is_p2p_exchange(entry):
        return None
    liquidity = _finite_positive(entry.get("liquidity"))
    stake = _finite_positive(required_stake)
    if liquidity is None:
        return "no liquidity reported at the target price"
    if stake is None or stake <= 0:
        return None
    multiplier = CONFIG.liquidity_buffer_multiplier
    allowed = liquidity * multiplier
    if stake > allowed + 1e-9:
        return (
            f"needs ${stake:,.2f} but only ${allowed:,.2f} is available "
            f"at the quoted price ({multiplier:.0%} of ${liquidity:,.2f})"
        )
    return None


def filter_exchange_capacity_ev(
    opportunities: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Drop +EV exchange bets that cannot absorb their required Kelly stake."""
    kept = []
    for opportunity in opportunities:
        reason = exchange_capacity_rejection(
            opportunity, float(opportunity.get("required_stake") or 0.0)
        )
        if reason is not None:
            print(
                f"Skipping +EV {opportunity.get('sportsbook')} "
                f"{opportunity.get('matchup')}: {reason}."
            )
            continue
        kept.append(opportunity)
    return kept


def filter_exchange_capacity_arbs(
    arbs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Drop arbs whose exchange leg cannot be filled at the exact hedge stake."""
    kept = []
    for arb in arbs:
        rejected = False
        for leg in arb.get("legs", []):
            required = float(leg.get("stake") or leg.get("required_stake") or 0.0)
            reason = exchange_capacity_rejection(leg, required)
            if reason is not None:
                print(
                    f"Skipping arbitrage {arb.get('matchup')} "
                    f"({leg.get('sportsbook')} leg): {reason}."
                )
                rejected = True
                break
        if not rejected:
            for leg in arb.get("legs", []):
                leg["required_stake"] = float(leg.get("stake") or 0.0)
            kept.append(arb)
    return kept


# ---------------------------------------------------------------------------
# Main cycle
# ---------------------------------------------------------------------------


def _is_spread_quote(opportunity: dict[str, Any]) -> bool:
    """Spread-only check; unlike _is_spread_or_total this excludes totals."""
    if str(opportunity.get("market_key") or "").casefold() == "spreads":
        return True
    return str(opportunity.get("market") or "").casefold().startswith("spread")


def ev_floor_for(opportunity: dict[str, Any], min_ev: float) -> float:
    """Spreads need the larger edge configured in CONFIG.spread_min_ev_pct."""
    if _is_spread_quote(opportunity):
        return max(float(min_ev), float(CONFIG.spread_min_ev_pct))
    return float(min_ev)


def in_ev_odds_range(opportunity: dict[str, Any]) -> bool:
    """True when the quoted American odds fall inside the market's band.

    Mainlines use -150..+200; player props use their own -250..+200 band so a
    consensus edge on a plus-money prop is not silently discarded.
    """
    odds = opportunity.get("odds_american")
    if odds is None:
        return False
    try:
        value = float(odds)
    except (TypeError, ValueError):
        return False
    if is_player_prop_quote(opportunity):
        return (
            CONFIG.prop_ev_american_min
            <= value
            <= CONFIG.prop_ev_american_max
        )
    return EV_AMERICAN_MIN <= value <= EV_AMERICAN_MAX


@dataclass(frozen=True)
class EvAlertSlate:
    """One betting day's +EV alert session."""

    day: str
    open_at: datetime
    close_at: datetime
    first_kickoff: datetime
    last_kickoff: datetime


def _betting_day_start(kickoff_utc: datetime) -> datetime:
    """Start of the 06:00-05:59 ET betting day containing ``kickoff_utc``."""
    local = kickoff_utc.astimezone(ET_ZONE)
    start = local.replace(
        hour=BETTING_DAY_START_HOUR_ET, minute=0, second=0, microsecond=0
    )
    if local < start:
        start -= timedelta(days=1)
    return start


def _event_kickoff(source: dict[str, Any]) -> datetime | None:
    return _parse_utc(source.get("kickoff") or source.get("commence_time"))


def build_ev_alert_slates(
    sources: list[dict[str, Any]],
) -> dict[datetime, EvAlertSlate]:
    """Build one slate per betting day from this scan's games.

    ``sources`` may mix raw quotes and eligible opportunities. They are
    deduped by event so a game with many markets is counted once. A candidate
    is still merged in by the caller if its quote was filtered out.
    """
    kickoffs_by_day: dict[datetime, set[datetime]] = {}
    seen: set[tuple[str, datetime]] = set()
    for source in sources:
        kickoff = _event_kickoff(source)
        if kickoff is None:
            continue
        dedupe_key = (str(source.get("event_id") or ""), kickoff)
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        kickoffs_by_day.setdefault(_betting_day_start(kickoff), set()).add(kickoff)

    slates: dict[datetime, EvAlertSlate] = {}
    for day_start, kickoffs in kickoffs_by_day.items():
        first_kickoff = min(kickoffs)
        last_kickoff = max(kickoffs)
        slates[day_start] = EvAlertSlate(
            day=day_start.date().isoformat(),
            open_at=first_kickoff - timedelta(hours=max_alert_lead_hours()),
            close_at=last_kickoff - timedelta(minutes=CONFIG.prestart_guard_minutes),
            first_kickoff=first_kickoff,
            last_kickoff=last_kickoff,
        )
    return slates


def minutes_to_kickoff(
    opportunity: dict[str, Any], now_utc: datetime
) -> float | None:
    """Minutes until the opportunity's own kickoff, or None when unknown."""
    kickoff = _event_kickoff(opportunity)
    if kickoff is None:
        return None
    return (kickoff - now_utc).total_seconds() / 60.0


def in_ev_alert_window(opportunity: dict[str, Any], now_utc: datetime) -> bool:
    """True inside the per-bet lead/guard window for this game."""
    minutes = minutes_to_kickoff(opportunity, now_utc)
    if minutes is None:
        return False
    return (
        CONFIG.prestart_guard_minutes
        <= minutes
        <= alert_lead_hours_for_sport(opportunity.get("sport")) * 60
    )


def ev_alert_eligible(
    opportunity: dict[str, Any],
    slates: dict[datetime, EvAlertSlate],
    now_utc: datetime,
) -> bool:
    """True when both the betting-day slate and the per-bet window are open."""
    kickoff = _event_kickoff(opportunity)
    if kickoff is None:
        return False
    slate = slates.get(_betting_day_start(kickoff))
    if slate is None:
        return False
    if not (slate.open_at <= now_utc <= slate.close_at):
        return False
    return in_ev_alert_window(opportunity, now_utc)


def ev_slate_log_line(
    slates: dict[datetime, EvAlertSlate],
    opportunities: list[dict[str, Any]],
    now_utc: datetime,
) -> str:
    """Stable one-line slate summary for the worker log.

    Reports the betting day(s) that actually have an alertable edge, falling
    back to the current betting day on a quiet cycle. The old
    "active/inactive" wording flickered as the earliest game started, which
    looked like alerts were being suppressed. Far-future games in the odds
    feed are ignored so the label does not balloon to a month of dates.
    """
    in_window = [
        opportunity
        for opportunity in opportunities
        if ev_alert_eligible(opportunity, slates, now_utc)
    ]
    days = sorted(
        {
            _betting_day_start(kickoff).date().isoformat()
            for kickoff in (_event_kickoff(o) for o in in_window)
            if kickoff is not None
        }
    )
    if not days:
        days = [_betting_day_start(now_utc).date().isoformat()]
    return (
        f"EV slate {', '.join(days)}: {len(in_window)} of "
        f"{len(opportunities)} eligible +EV opportunities are inside their "
        "pre-kickoff alert window."
    )


def alert_band(now_utc: datetime) -> str:
    """ET clock bucket for the ledger. Diagnostic only; it no longer gates."""
    local = now_utc.astimezone(ET_ZONE)
    hour, weekday = local.hour, local.weekday()
    if weekday >= 5:  # Saturday or Sunday
        if WEEKEND_PEAK_START_HOUR_ET <= hour < WEEKEND_PEAK_END_HOUR_ET:
            return "peak"
        if 7 <= hour < WEEKEND_PEAK_START_HOUR_ET or hour == WEEKEND_PEAK_END_HOUR_ET:
            return "shoulder"
        return "off"
    if PEAK_START_HOUR_ET <= hour < PEAK_END_HOUR_ET:
        return "peak"
    if 12 <= hour < PEAK_START_HOUR_ET or PEAK_END_HOUR_ET <= hour < 23:
        return "shoulder"
    return "off"


def _eastern_date(now_utc: datetime) -> str:
    return now_utc.astimezone(ET_ZONE).date().isoformat()


def _daily_key(kind: str, now_utc: datetime) -> str:
    return f"__daily__|{kind}|{_eastern_date(now_utc)}"


def daily_count(history: dict[str, dict[str, Any]], kind: str, now_utc: datetime) -> int:
    entry = history.get(_daily_key(kind, now_utc), {})
    return int(entry.get("count", 0))


def increment_daily_count(
    history: dict[str, dict[str, Any]], kind: str, now_utc: datetime, now_ts: float
) -> None:
    key = _daily_key(kind, now_utc)
    history[key] = {"count": daily_count(history, kind, now_utc) + 1, "timestamp": now_ts}


def _is_spread_or_total(market: Any) -> bool:
    text = str(market or "").casefold()
    return "spread" in text or "total" in text or "over" in text or "o/u" in text


def _is_ncaab(sport: Any) -> bool:
    return str(sport or "").casefold() == "ncaab"


def is_cant_miss(market: Any, sport: Any) -> bool:
    """Spreads, totals and moneylines for NFL and NBA, plus their main player props."""
    if str(sport or "").casefold() not in CANT_MISS_SPORTS:
        return False
    text = str(market or "").casefold()
    return any(
        word in text
        for word in ("spread", "total", "moneyline", "h2h", "touchdown", "rushing", "receiving", "passing", "points", "rebounds", "assists")
    )


def _bet_group_key(opportunity: dict[str, Any]) -> str:
    """One key per bet across sportsbooks, so only the best book is alerted."""
    parts = [
        str(opportunity.get(field) or "")
        for field in ("event_id", "market", "selection", "line")
    ]
    player = _prop_player_identity(opportunity)
    if player:
        parts.append(player)
    return "|".join(parts)


def _ev_rank(opportunity: dict[str, Any]) -> float:
    """Rank by executable EV when known, otherwise by the quoted EV."""
    value = opportunity.get("executable_ev_pct")
    if value is not None:
        try:
            return float(value)
        except (TypeError, ValueError):
            pass
    return float(opportunity.get("ev_pct", 0.0) or 0.0)


def select_ev_alerts(
    candidates: list[dict[str, Any]],
    history: dict[str, dict[str, Any]],
    now_utc: datetime,
    slates: dict[datetime, EvAlertSlate] | None = None,
) -> list[dict[str, Any]]:
    """Best +EV bets inside the betting-day slate and per-bet window."""
    if slates is None:
        slates = build_ev_alert_slates(candidates)
    candidates = [
        opportunity
        for opportunity in candidates
        if ev_alert_eligible(opportunity, slates, now_utc)
    ]
    remaining = DAILY_EV_ALERT_LIMIT - daily_count(history, "ev", now_utc)
    if remaining <= 0:
        return []
    best: dict[str, dict[str, Any]] = {}
    for opportunity in candidates:
        group = _bet_group_key(opportunity)
        current = best.get(group)
        if current is None or _ev_rank(opportunity) > _ev_rank(current):
            best[group] = opportunity

    def _alert_order(opportunity: dict[str, Any]) -> tuple[float, float, float]:
        # Whole-point EV bands keep the sharpest edges first, then prefer the
        # game that starts soonest so an imminent kickoff is not crowded out by
        # a marginally better bet later in the same window.
        ev = _ev_rank(opportunity)
        soonness = minutes_to_kickoff(opportunity, now_utc)
        return (
            -int(ev // 1.0),
            soonness if soonness is not None else float("inf"),
            -ev,
        )

    ranked = sorted(best.values(), key=_alert_order)
    chosen = []
    for opportunity in ranked:
        if len(chosen) >= remaining:
            break
        if should_alert(build_alert_key(opportunity), float(opportunity.get("ev_pct", 0.0)), history):
            chosen.append(opportunity)
    return chosen


def select_arb_alerts(
    candidates: list[dict[str, Any]],
    history: dict[str, dict[str, Any]],
    now_utc: datetime,
) -> list[dict[str, Any]]:
    """Arbs with ROI of at least 1% and profit of at least $10, no daily cap."""
    remaining = DAILY_ARB_ALERT_LIMIT - daily_count(history, "arb", now_utc)
    if remaining <= 0:
        return []
    eligible = []
    for arb in candidates:
        roi = float(arb.get("roi_pct", 0.0))
        profit = float(arb.get("profit", 0.0))
        if roi < ARB_ROI_MIN_PCT:
            continue
        if profit < ARB_MIN_PROFIT_DOLLARS - 1e-9:
            continue
        eligible.append(arb)
    best: dict[str, dict[str, Any]] = {}
    for arb in eligible:
        group = f"{arb.get('event_id')}|{arb.get('market')}"
        current = best.get(group)
        if current is None or float(arb.get("roi_pct", 0.0)) > float(current.get("roi_pct", 0.0)):
            best[group] = arb
    ranked = sorted(
        best.values(),
        key=lambda arb: (
            is_cant_miss(arb.get("market"), arb.get("sport")),
            float(arb.get("roi_pct", 0.0)),
        ),
        reverse=True,
    )
    chosen = []
    for arb in ranked:
        if len(chosen) >= remaining:
            break
        if should_alert_arbitrage(build_arbitrage_alert_key(arb), float(arb.get("roi_pct", 0.0)), history):
            chosen.append(arb)
    return chosen


def increment_daily_arb_counts(
    history: dict[str, dict[str, Any]], arb: dict[str, Any], now_utc: datetime, now_ts: float
) -> None:
    increment_daily_count(history, "arb", now_utc, now_ts)


def run_worker(
    sports: list[str] | None = None,
    min_ev: float | None = None,
    min_arb_roi: float = DEFAULT_MIN_ARB_ROI,
    max_bet_cap: float | None = None,
    api_key: str | None = None,
    api_keys: list[str] | None = None,
    history_file: str | None = None,
    cache_file: str | None = None,
    dry_run: bool = False,
    max_ev: float | None | object = ...,
    quota_state_file: str | None = None,
) -> dict[str, Any]:
    """Run one scan-and-alert cycle for +EV and arbitrage."""
    now_utc = datetime.now(timezone.utc)
    now_ts = time.time()

    # Self-timeout: prevent indefinite hangs (Unix only). 240s leaves margin
    # before the cron's 300s timeout.
    _alarm_set = False
    try:
        import signal

        def _timeout_handler(signum, frame):
            print("ERROR: Worker timed out after 240s; exiting.", file=sys.stderr)
            os._exit(1)

        signal.signal(signal.SIGALRM, _timeout_handler)
        signal.alarm(240)
        _alarm_set = True
    except (AttributeError, ValueError, OSError):
        pass  # Windows or non-main thread; rely on cron timeout instead
    history_file = history_file or os.getenv(
        "ALERT_HISTORY_FILE", ALERT_HISTORY_FILE
    )
    cache_file = cache_file or os.getenv("CACHED_ODDS_FILE", CACHED_ODDS_FILE)
    quota_state_file = quota_state_file or _quota_state_path()
    max_bet_cap = (
        _get_float_env("MAX_SINGLE_BET", MAX_SINGLE_BET)
        if max_bet_cap is None
        else max_bet_cap
    )
    configured_min, configured_max = worker_ev_settings()
    if min_ev is None:
        min_ev = configured_min
    if max_ev is ...:
        max_ev = configured_max
    if max_ev is not None and max_ev < min_ev:
        max_ev = None

    config_errors = []
    if not math.isfinite(min_ev) or min_ev < 0:
        config_errors.append("WORKER_MIN_EV_PCT must be a finite number >= 0.")
    if max_ev is not None and (not math.isfinite(max_ev) or max_ev < min_ev):
        config_errors.append("WORKER_MAX_EV_PCT must be >= the minimum EV floor.")
    if not math.isfinite(min_arb_roi) or min_arb_roi < 0:
        config_errors.append("min_arb_roi must be >= 0.")
    if not math.isfinite(max_bet_cap) or max_bet_cap < 1:
        config_errors.append("MAX_SINGLE_BET must be >= 1.")
    if not math.isfinite(SLATE_LEAD_HOURS) or SLATE_LEAD_HOURS < 0:
        config_errors.append("SLATE_LEAD_HOURS must be a finite number >= 0.")
    if (
        not math.isfinite(EV_ALERT_LEAD_HOURS)
        or EV_ALERT_LEAD_HOURS * 60 <= CONFIG.prestart_guard_minutes
    ):
        config_errors.append(
            "EV_ALERT_LEAD_HOURS must be a finite number greater than "
            "prestart_guard_minutes."
        )
    if config_errors:
        for error in config_errors:
            print(f"CONFIG ERROR: {error}", file=sys.stderr)
        return {
            "success": False,
            "error": "; ".join(config_errors),
            "ev_alerts_sent": 0,
            "arb_alerts_sent": 0,
        }

    if api_keys:
        keys_to_use = [key for key in api_keys if key and key.strip()]
    elif api_key:
        keys_to_use = [api_key]
    else:
        keys_to_use = get_api_keys(now_utc)

    cached_payload = load_cached_odds(cache_file)
    poll_state = load_poll_state()
    surge_sports: set[str] = set()
    events_by_sport: dict[str, list[dict[str, Any]]] = {}
    if sports is not None:
        scan_sports = list(sports)
    else:
        # Dynamic active-sport selection (cached 3h; ~8 requests/day, which
        # count against the daily quota). With the 24h scan window a longer
        # cache would keep polling a sport whose games have already finished.
        # Only Tier 1 auto-include sports are ever scanned, and only when they
        # have a game today or overnight. This keeps thin/obscure markets (and
        # their limit/ban risk) out of the scan automatically.
        events_cache = _load_cached_json("sport_events_cache.json", 10800)
        if events_cache is None:
            api_key_for_events = (keys_to_use[0] if keys_to_use else None) or os.getenv(
                "PROPLINE_API_KEY_1", os.getenv("PROPLINE_API_KEY", "")
            )
            for sport in ACTIVE_SPORTS:
                if sport not in AUTO_INCLUDE_SPORTS:
                    continue
                events_by_sport[sport] = fetch_sport_events(sport, api_key_for_events)
            _save_cached_json("sport_events_cache.json", {"events": events_by_sport})
        else:
            events_by_sport = events_cache.get("events", {}) or {}
        now_for_events = datetime.now(timezone.utc)
        scan_sports = []
        for sport in ACTIVE_SPORTS:
            if sport not in AUTO_INCLUDE_SPORTS:
                continue
            events_for_sport = events_by_sport.get(sport, []) or []
            if not sport_has_event_in_window(sport, events_for_sport, now_for_events):
                print(
                    f"Skipping {sport}: no event within {scan_lead_hours(sport)}h "
                    "of now (outside its scan window)."
                )
                continue
            state_entry = poll_state.get(sport) or {}
            surge_remaining = surge_remaining_seconds(
                state_entry.get("surge_until"), now_for_events
            )
            tier = poll_tier(
                sport,
                events_for_sport,
                now_for_events,
                surge_remaining=surge_remaining,
            )
            cooldown = poll_cooldown_seconds(tier)
            last_scanned = state_entry.get("last_scanned_at")
            in_cooldown = False
            if last_scanned is not None:
                try:
                    elapsed = now_for_events.timestamp() - float(last_scanned)
                except (TypeError, ValueError):
                    elapsed = float("inf")
                in_cooldown = elapsed < cooldown
            if tier == "idle" or in_cooldown:
                print(
                    f"Skipping {sport}: poll cooldown active "
                    f"(tier={tier}, cooldown={cooldown}s)."
                )
                continue
            print(f"Poll tier for {sport}: {tier} (cooldown={cooldown}s).")
            scan_sports.append(sport)
        if not scan_sports and not any(events_by_sport.values()):
            # Every sport came back empty, which usually means the free event
            # feed failed rather than that the whole slate is dark. Fall back
            # to the last known slate instead of scanning nothing.
            scan_sports = select_scan_sports(
                [s for s in ACTIVE_SPORTS if s in AUTO_INCLUDE_SPORTS], cached_payload
            )

    # Validate scan_sports against SPORT_CONFIG.
    invalid = [s for s in scan_sports if s not in SPORT_CONFIG]
    if invalid:
        print(f"CONFIG ERROR: Unknown sports in scan list: {', '.join(invalid)}", file=sys.stderr)
        return {
            "success": False,
            "error": f"Unknown sports: {', '.join(invalid)}",
            "ev_alerts_sent": 0,
            "arb_alerts_sent": 0,
        }

    print(f"[{now_utc.isoformat()}] Starting +EV & Arbitrage cron worker...")
    print(f"Active sports: {', '.join(scan_sports) or 'none'}")
    print(
        f"Minimum EV threshold: {min_ev:.1f}% | "
        f"Max EV cap: {'none' if max_ev is None else f'{max_ev:.1f}%'} | "
        f"Min Arb ROI: {min_arb_roi:.1f}% | Max Bet Cap: ${max_bet_cap:.0f}"
    )
    print(f"Configured PropLine API keys available: {len(keys_to_use)}")

    bot_token, chat_id = get_telegram_credentials()
    telegram_configured = bool(bot_token and chat_id)
    discord_configured = bool(get_discord_webhook())
    alerts_configured = telegram_configured or discord_configured
    if not alerts_configured:
        print(
            "WARNING: TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID and DISCORD_WEBHOOK_URL "
            "are not configured. Alerts will be logged to the console only."
        )

    # New-member onboarding is handled by a pinned guide message (see --send-guide),
    # not by per-scan welcome alerts. This avoids wasteful getUpdates calls and
    # alert spam on every cron run.

    if not keys_to_use:
        print(
            "ERROR: PropLine API key is missing. Set PROPLINE_API_KEY_1 and "
            "PROPLINE_API_KEY_2 (or PROPLINE_API_KEY).",
            file=sys.stderr,
        )
        return {
            "success": False,
            "error": "Missing PropLine API key",
            "ev_alerts_sent": 0,
            "arb_alerts_sent": 0,
        }

    # Rank sports by the current alert window and game proximity so, when the
    # budget only covers some of them, the credits go to the sport whose
    # openers/lineups are moving right now.
    sport_priority = {
        sport: sport_scan_priority(
            sport,
            events_by_sport.get(sport, []) or [],
            now_utc,
            alert_lead_hours_for_sport(sport),
        )
        for sport in scan_sports
    }

    # Quota gate: decide what this cycle can afford before any request leaves
    # the box. This is the worker-side counterpart to the cron cadence, and it
    # is what keeps a 12:00-24:00 UTC key from dying mid-prime while the other
    # key still has hundreds of requests left.
    budget_plan = plan_cycle_budget(
        keys_to_use,
        scan_sports,
        now_utc,
        quota_state_file,
        sport_priority=sport_priority,
    )
    if budget_plan["skipped"]:
        print(
            f"Quota gate: skipping cycle ({budget_plan['reason']}; "
            f"available={budget_plan['available']}, "
            f"reserve={budget_plan['reserve']}).",
            file=sys.stderr,
        )
        return {
            "success": True,
            "quotes_fetched": 0,
            "eligible_opportunities": 0,
            "eligible_arbitrages": 0,
            "ev_alerts_sent": 0,
            "arb_alerts_sent": 0,
            "tracked_bets": 0,
            "quota_skipped": True,
            "sports_skipped": False,
        }
    if len(budget_plan["sports"]) < len(scan_sports):
        print(
            f"Quota gate: scanning {len(budget_plan['sports'])} of "
            f"{len(scan_sports)} sports "
            f"({budget_plan['available']} requests available, "
            f"{budget_plan['reserve']} held for prime)."
        )
        scan_sports = budget_plan["sports"]

    # Free-tier scores, cached for a day. Never write the results DB in dry-run.
    if not dry_run and budget_plan["allow_scores"]:
        refresh_game_results(keys_to_use[0])

    if not scan_sports:
        print("No active sports to scan; skipping this cycle.")
        return {
            "success": True,
            "quotes_fetched": 0,
            "eligible_opportunities": 0,
            "eligible_arbitrages": 0,
            "ev_alerts_sent": 0,
            "arb_alerts_sent": 0,
            "tracked_bets": 0,
            "sports_skipped": True,
        }

    # Free-tier freshness (no auth, not quota-counted): fetch in parallel with odds.
    freshness_cache = os.getenv("FRESHNESS_CACHE_FILE", "freshness_cache.json")

    # Free-tier injuries: start fetching in the background so they overlap with
    # the odds fetch. Cached 1h to protect quota.
    skip_statuses = {
        status.strip().lower()
        for status in os.getenv(
            "WORKER_SKIP_INJURY_STATUSES", "out,doubtful,questionable"
        ).split(",")
        if status.strip()
    }
    # Fetch odds (the slow part).
    fetch_result, active_key = fetch_odds_with_fallback(
        scan_sports,
        keys_to_use,
        mode="upcoming",
        now=now_utc,
        quota_state_file=quota_state_file,
    )
    quotes = fetch_result.get("quotes", [])
    errors = fetch_result.get("errors", [])
    warnings = fetch_result.get("warnings", [])

    for error in errors:
        print(f"API Error: {error}", file=sys.stderr)
    for warning in warnings:
        print(f"API Warning: {warning}")

    print(f"Fetched {len(quotes)} quotes across {len(scan_sports)} sports.")

    # Market-volatility "Surge Mode": count consensus prop lines that moved
    # >= SURGE_PROP_MOVE_CENTS since the previous scan snapshot. If >=
    # SURGE_PROP_MOVE_THRESHOLD moved in one cycle, lift the sport's cooldown
    # and boost its scan priority for the surge window (still quota-gated by
    # the planner's remaining-credit math).
    moved_props = detect_surge_moved_props(
        quotes, (cached_payload or {}).get("quotes") or []
    ) if not dry_run else {}
    for sport, moved in sorted(moved_props.items()):
        if moved < SURGE_PROP_MOVE_THRESHOLD:
            continue
        surge_sports.add(sport)
        poll_state.setdefault(sport, {})["surge_until"] = (
            time.time() + SURGE_WINDOW_SECONDS
        )
        print(
            f"SURGE ACTIVATED: {sport} ({moved} props moved "
            f">={SURGE_PROP_MOVE_CENTS}c, priority boosted)."
        )

    if surge_sports:
        # Quota-gate Surge Mode: lift the cooldown for surging sports and
        # boost their scan priority. The planner already trimmed this cycle to
        # the sports the remaining credits can afford, so re-ranking within that
        # allocation keeps the surge inside the daily budget.
        ranked_sports = sorted(
            scan_sports,
            key=lambda sport: -(
                2.0 if sport in surge_sports else float(sport_priority.get(sport) or 0.0)
            ),
        )
        scan_sports = ranked_sports[: len(budget_plan["sports"])]

    # Resolve freshness (cached 5 min).
    freshness_payload = _load_cached_json(freshness_cache, 300)
    if freshness_payload is None:
        freshness_payload = {"data": fetch_freshness()}
        _save_cached_json(freshness_cache, freshness_payload)
    freshness_data = (
        freshness_payload.get("data", {})
        if isinstance(freshness_payload, dict)
        else {}
    )
    stale_game_books = stale_book_keys(freshness_data, market_class="game_lines")
    stale_prop_books = stale_book_keys(freshness_data, market_class="props")
    if stale_game_books or stale_prop_books:
        before = len(quotes)
        quotes = [
            quote
            for quote in quotes
            if str(quote.get("bookmaker_key") or "").strip().lower()
            not in (stale_prop_books if is_player_prop_quote(quote) else stale_game_books)
        ]
        dropped_stale = before - len(quotes)
        if dropped_stale:
            print(
                f"Freshness: dropped {dropped_stale} quotes from stale feeds "
                f"(game_lines={sorted(stale_game_books)}, props={sorted(stale_prop_books)})."
            )

    # Resolve injuries (wait for background fetch if still running).
    injured_names: set[str] = set()
    if skip_statuses:
        from concurrent.futures import ThreadPoolExecutor as _TPE

        # Charge auxiliary calls to the key that just served the odds fetch, so
        # primary-key bookkeeping does not leave the fallback key idle.
        aux_key = active_key or (keys_to_use[0] if keys_to_use else "")

        def _fetch_one_injury(sport: str) -> list[dict[str, Any]]:
            cache_path = f"injuries_cache_{sport}.json"
            cached = _load_cached_json(cache_path, 3600)
            if cached is None:
                players = fetch_injuries(sport, aux_key)
                _save_cached_json(cache_path, {"players": players})
            else:
                players = cached.get("players", [])
            return players

        pool = _TPE(max_workers=3)
        try:
            for players in pool.map(_fetch_one_injury, list(scan_sports)):
                injured_names.update(injured_player_names(players, skip_statuses))
        finally:
            pool.shutdown(wait=False)
        if injured_names:
            before = len(quotes)
            quotes = [
                quote
                for quote in quotes
                if not (
                    is_player_prop_quote(quote)
                    and _normalize_player_name(quote.get("player_name"))
                    in injured_names
                )
            ]
            print(
                f"Injuries: dropped {before - len(quotes)} prop quotes for "
                f"{len(injured_names)} injured/questionable players."
            )

    # Resolve lineups: drop prop quotes for players listed as bench/inactive
    # (free tier, cached 1h; only NBA/NFL/NHL publish lineups). Fail-open: an
    # empty or errored response (which may mean "lineups not filed yet")
    # never drops anything.
    lineup_names: set[str] = set()
    lineup_sports = [sport for sport in scan_sports if sport in LINEUP_SPORTS]
    if lineup_sports:
        aux_key = active_key or (keys_to_use[0] if keys_to_use else "")

        def _fetch_one_lineup(sport: str) -> list[dict[str, Any]]:
            cache_path = f"lineups_cache_{sport}.json"
            cached = _load_cached_json(cache_path, 3600)
            if cached is None:
                games = fetch_lineups(sport, aux_key)
                _save_cached_json(cache_path, {"games": games})
            else:
                games = cached.get("games", [])
            return games if isinstance(games, list) else []

        pool = _TPE(max_workers=3)
        try:
            for games in pool.map(_fetch_one_lineup, lineup_sports):
                lineup_names.update(benched_player_names(games))
        finally:
            pool.shutdown(wait=False)
        if lineup_names:
            before = len(quotes)
            quotes = [
                quote
                for quote in quotes
                if not (
                    is_player_prop_quote(quote)
                    and _normalize_player_name(quote.get("player_name"))
                    in lineup_names
                )
            ]
            print(
                f"Lineups: dropped {before - len(quotes)} prop quotes for "
                f"benched/inactive players ({len(lineup_names)} named)."
            )

    # Mainlines are Pinnacle-anchored; player props use multi-book consensus.
    # The worker applies its own $10 minimum, so the engine's floor is lifted here.
    scanner_cfg = replace(CONFIG, min_ev_pct=min_ev, min_arb_guaranteed_profit_dollars=0.0)
    scan_res = scan_pinnacle_ev(quotes, config=scanner_cfg, now=now_utc)
    prop_res = scan_prop_ev(quotes, config=scanner_cfg, now=now_utc)
    prop_diag = prop_res.get("diagnostics", {})
    if prop_diag.get("prop_quotes"):
        print(
            f"Prop consensus: {prop_diag.get('opportunities', 0)} +EV rows from "
            f"{prop_diag.get('prop_quotes', 0)} prop quotes across "
            f"{prop_diag.get('groups_with_consensus', 0)} groups "
            f"(min {CONFIG.prop_min_consensus_books} books)."
        )
    raw_opportunities = [
        opportunity
        for opportunity in scan_res.get("opportunities", [])
        if not is_player_prop_quote(opportunity)
    ] + list(prop_res.get("opportunities", []))

    valid_opportunities = []
    for opportunity in raw_opportunities:
        ev = float(opportunity.get("ev_pct", 0.0))
        if ev < ev_floor_for(opportunity, min_ev):
            continue
        if max_ev is not None and ev > max_ev:
            continue
        # Final gate: a prop alert must name an NC-legal book. Prop-only feeds
        # shape the consensus price but are never a bet target.
        if is_player_prop_quote(opportunity) and not is_prop_alert_book(
            opportunity, scanner_cfg
        ):
            continue
        # Defense in depth: reference-only prediction-market game lines shape
        # the sharp blend but can never be alert targets.
        if opportunity.get("reference_only"):
            continue
        if not in_ev_odds_range(opportunity):
            continue
        commence_time = opportunity.get("kickoff") or opportunity.get("commence_time")
        if is_game_started(
            commence_time, now_utc, CONFIG.prestart_guard_minutes
        ):
            continue
        valid_opportunities.append(opportunity)

    if valid_opportunities:
        required_stakes = calculate_required_kelly_stakes(
            valid_opportunities,
            bankroll=CONFIG.bankroll,
            fraction=CONFIG.kelly_fraction,
            # Pure Kelly (not the 1% display cap), bounded only by the $300
            # single-bet limit, so the liquidity check cannot be circular.
            per_bet_cap_fraction=1.0,
            per_event_cap_fraction=1.0,
            max_single_bet=max_bet_cap,
        )
        scan_stakes = calculate_capped_kelly_stakes(
            valid_opportunities,
            bankroll=CONFIG.bankroll,
            fraction=CONFIG.kelly_fraction,
        )
        for opportunity, stake, required in zip(
            valid_opportunities, scan_stakes, required_stakes
        ):
            opportunity["kelly_stake"] = min(float(stake), max_bet_cap)
            opportunity["required_stake"] = float(required)
            opportunity["min_bet_amount"] = float(required)
        valid_opportunities = filter_exchange_capacity_ev(valid_opportunities)

    print(
        f"Found {len(valid_opportunities)} eligible +EV opportunities "
        f"(>= {min_ev:.1f}% EV, max bet=${max_bet_cap:.0f})."
    )

    # Arbitrage: Pinnacle is excluded inside the engine and only opportunities
    # that still guarantee the minimum profit after the $300 stake cap is
    # applied are kept.
    raw_arbs = find_arbitrage_opportunities(
        quotes,
        total_stake=ARBITRAGE_TARGET_TOTAL_STAKE,
        rounding_step=1,
        config=scanner_cfg,
        now=now_utc,
    )
    valid_arbs = filter_eligible_arbs(
        raw_arbs,
        now_utc=now_utc,
        min_arb_roi=min_arb_roi,
        max_bet_cap=max_bet_cap,
    )
    valid_arbs = filter_exchange_capacity_arbs(valid_arbs)

    print(
        f"Found {len(valid_arbs)} eligible Arbitrage opportunities "
        f"(ROI >= {min_arb_roi:.1f}%, max bet=${max_bet_cap:.0f}, "
        f"min profit=${ARB_MIN_PROFIT_DOLLARS:.2f})."
    )

    # Cache is written atomically (.tmp + os.replace).
    save_cached_odds(
        quotes, valid_opportunities, valid_arbs, scan_sports, now_utc, cache_file
    )
    print(
        f"Saved {len(quotes)} quotes, {len(valid_opportunities)} EV opps, and "
        f"{len(valid_arbs)} arbs to {cache_file}."
    )

    # Persist per-sport poll state: last scan timestamp (drives cooldown gates)
    # and surge windows (drives cooldown lift + priority boost). Dry runs must
    # not advance cooldown bookkeeping or write surge state.
    if not dry_run:
        for sport in scan_sports:
            entry = poll_state.setdefault(sport, {})
            entry["last_scanned_at"] = now_ts
            entry["surge_until"] = (
                now_ts + SURGE_WINDOW_SECONDS if sport in surge_sports else None
            )
        save_poll_state(POLL_STATE_FILE, poll_state)

    snapshots = scan_res.get("pinnacle_snapshots")
    if snapshots is not None and not dry_run:
        # Mainlines keep the engine's broad eligible set; prop +EV rows are
        # appended so their fair probability is logged for future review.
        db_rows = list(scan_res.get("eligible_rows", valid_opportunities))
        db_rows.extend(
            row for row in valid_opportunities if is_player_prop_quote(row)
        )
        persist_scan_to_database(now_utc, db_rows, snapshots)
    if not dry_run:
        finalize_pending_opportunities(now_utc)

    history = load_alert_history(history_file)
    initial_history_count = len(history)
    history = clean_expired_history(history, now_ts, MAX_HISTORY_AGE_SECONDS)
    pruned = initial_history_count - len(history)
    if pruned > 0:
        print(f"Pruned {pruned} alert history entries older than 48 hours.")

    # Only successfully dispatched alerts are ledgered. The list is bounded by
    # the per-scan caps (at most 8 rows), so it has no meaningful memory cost.
    ledger_rows: list[dict[str, Any]] = []
    alert_band_now = alert_band(now_utc)

    # Build the schedule map from the full scan, not just +EV candidates, so a
    # betting day's open/close reflects its actual first and last games. The
    # candidates are merged in as a fallback in case a quote was filtered.
    ev_slates = build_ev_alert_slates([*quotes, *valid_opportunities])
    print(ev_slate_log_line(ev_slates, valid_opportunities, now_utc))

    ev_alerts_sent = 0
    for opportunity in select_ev_alerts(
        valid_opportunities, history, now_utc, ev_slates
    )[:MAX_EV_ALERTS_PER_SCAN]:
        alert_key = build_alert_key(opportunity)
        ev = float(opportunity.get("ev_pct", 0.0))
        kickoff_minutes = minutes_to_kickoff(opportunity, now_utc)
        opportunity["alert_window"] = alert_window_label(
            opportunity.get("sport"),
            now_utc,
            kickoff_minutes,
            events_by_sport.get(opportunity.get("sport"), []) or [],
        )

        message = format_telegram_alert(opportunity)
        if alerts_configured and not dry_run:
            print(f"Sending +EV alert for {alert_key} (+{ev:.2f}% EV)...")
            if dispatch_alert(message):
                ev_alerts_sent += 1
                history[alert_key] = {"ev": ev, "timestamp": now_ts}
                increment_daily_count(history, "ev", now_utc, now_ts)
                ledger_rows.append(
                    {
                        "ts_utc": now_utc.isoformat(),
                        "et_band": alert_band_now,
                        "kind": "ev",
                        "alert_key": alert_key,
                        "sport": opportunity.get("sport"),
                        "event_id": opportunity.get("event_id"),
                        "market": opportunity.get("market"),
                        "market_key": opportunity.get("market_key"),
                        "selection": opportunity.get("selection"),
                        "line": opportunity.get("line"),
                        "bookmaker_key": opportunity.get("bookmaker_key"),
                        "sportsbook": opportunity.get("sportsbook"),
                        "odds_american": opportunity.get("odds_american"),
                        "ev_pct": ev,
                        "executable_ev_pct": opportunity.get("executable_ev_pct"),
                        "minutes_to_kickoff": (
                            round(kickoff_minutes, 1)
                            if kickoff_minutes is not None
                            else None
                        ),
                    }
                )
                if ALERT_SEND_DELAY_SECONDS > 0:
                    time.sleep(ALERT_SEND_DELAY_SECONDS)
            else:
                print(f"[FALLBACK +EV ALERT] {alert_key}:\n{message}\n")
        else:
            # Dry run (or no Telegram configured): report only. Nothing is
            # recorded in the dedupe history, otherwise a test run would
            # silently suppress the real alert for the same opportunity.
            print(f"[CONSOLE +EV ALERT] {alert_key} (+{ev:.2f}% EV):\n{message}\n")
            ev_alerts_sent += 1

    arb_alerts_sent = 0
    for arb in select_arb_alerts(valid_arbs, history, now_utc)[
        :MAX_ARB_ALERTS_PER_SCAN
    ]:
        arb_key = build_arbitrage_alert_key(arb)
        roi = float(arb.get("roi_pct", 0.0))

        message = format_telegram_arbitrage_alert(arb)
        if alerts_configured and not dry_run:
            print(f"Sending Arbitrage alert for {arb_key} (+{roi:.2f}% ROI)...")
            if dispatch_alert(message):
                arb_alerts_sent += 1
                history[arb_key] = {"roi": roi, "timestamp": now_ts}
                increment_daily_arb_counts(history, arb, now_utc, now_ts)
                ledger_rows.append(
                    {
                        "ts_utc": now_utc.isoformat(),
                        "et_band": alert_band_now,
                        "kind": "arb",
                        "alert_key": arb_key,
                        "sport": arb.get("sport"),
                        "event_id": arb.get("event_id"),
                        "market": arb.get("market"),
                        "market_key": arb.get("market_key"),
                        "selection": "",
                        "line": None,
                        "bookmaker_key": "",
                        "sportsbook": "",
                        "odds_american": None,
                        "roi_pct": roi,
                    }
                )
                if ALERT_SEND_DELAY_SECONDS > 0:
                    time.sleep(ALERT_SEND_DELAY_SECONDS)
            else:
                print(f"[FALLBACK ARB ALERT] {arb_key}:\n{message}\n")
        else:
            # See the +EV branch: dry runs must not poison the dedupe history.
            print(f"[CONSOLE ARB ALERT] {arb_key} (+{roi:.2f}% ROI):\n{message}\n")
            arb_alerts_sent += 1

    if not dry_run:
        persist_alerts_to_ledger(ledger_rows)
        save_alert_history(history, history_file)
    print(
        f"Alert cycle complete. +EV alerts: {ev_alerts_sent}, "
        f"Arb alerts: {arb_alerts_sent}. Total active tracked items: {len(history)}."
    )

    try:
        import signal

        signal.alarm(0)
    except (AttributeError, ValueError, OSError):
        pass

    return {
        "success": True,
        "quotes_fetched": len(quotes),
        "eligible_opportunities": len(valid_opportunities),
        "eligible_arbitrages": len(valid_arbs),
        "ev_alerts_sent": ev_alerts_sent,
        "arb_alerts_sent": arb_alerts_sent,
        "tracked_bets": len(history),
        "request_count": fetch_result.get("request_count", 0),
        "quota": fetch_result.get("quota", {}),
        "api_key_used_index": keys_to_use.index(active_key) + 1
        if active_key in keys_to_use
        else None,
        "failover_used": fetch_result.get("failover_used", False),
    }


def main() -> None:
    if "--send-guide" in sys.argv or "--welcome" in sys.argv:
        bot_token, chat_id = get_telegram_credentials()
        if not bot_token or not chat_id:
            print("ERROR: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set.", file=sys.stderr)
            sys.exit(1)
        guide_text = format_welcome_guide()
        if send_telegram_message(bot_token, chat_id, guide_text):
            print("Successfully sent onboarding guide to Telegram group.")
        else:
            print("Failed to send onboarding guide to Telegram group.", file=sys.stderr)
            sys.exit(1)
        return

    # --announce "message" sends a one-off announcement to the Telegram group.
    announce_idx = None
    for i, arg in enumerate(sys.argv):
        if arg == "--announce":
            announce_idx = i
            break
    if announce_idx is not None and announce_idx + 1 < len(sys.argv):
        bot_token, chat_id = get_telegram_credentials()
        if not bot_token or not chat_id:
            print("ERROR: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set.", file=sys.stderr)
            sys.exit(1)
        message = sys.argv[announce_idx + 1]
        if send_telegram_message(bot_token, chat_id, message):
            print("Announcement sent.")
        else:
            print("Failed to send announcement.", file=sys.stderr)
            sys.exit(1)
        return

    dry_run = "--dry-run" in sys.argv
    timeout_seconds = None
    for arg in sys.argv:
        if arg.startswith("--timeout="):
            try:
                timeout_seconds = int(arg.split("=", 1)[1])
            except ValueError:
                pass
    if timeout_seconds is None:
        env_timeout = os.getenv("WORKER_TIMEOUT_SECONDS", "").strip()
        if env_timeout:
            try:
                timeout_seconds = int(env_timeout)
            except ValueError:
                pass
    if timeout_seconds is not None:
        # Apply a hard timeout to the entire process.
        try:
            import signal

            def _hard_timeout(signum, frame):
                print(f"ERROR: Worker hard timeout ({timeout_seconds}s) reached.", file=sys.stderr)
                os._exit(1)

            signal.signal(signal.SIGALRM, _hard_timeout)
            signal.alarm(timeout_seconds)
        except (AttributeError, ValueError, OSError):
            pass
    result = run_worker(dry_run=dry_run)
    if not result.get("success", False):
        sys.exit(1)
    # Force immediate exit to avoid D-state hangs during Python cleanup
    # (HTTP connection pool teardown, GC on 130MB+ cached odds, etc.).
    os._exit(0)
    if not result.get("success", False):
        sys.exit(1)


if __name__ == "__main__":
    main()
