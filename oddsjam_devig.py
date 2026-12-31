"""Multi-book consensus +EV for player props.

Pinnacle-anchored mainline +EV (``scanner_logic.scan_pinnacle_ev``) cannot
evaluate props: free-tier prop coverage is book-specific and no single
reference book prices every player. This module instead:

1. Requires a two-sided Over/Under at the *same* main line on each book.
2. De-vigs every book with both the multiplicative and power methods and keeps
   the *lower* fair win probability (the conservative side).
3. Blends the books with sharp-weighted consensus, using a weighted median and
   an outlier clamp before averaging, then normalizes Over/Under back to 1.0.
4. Prices each alertable (NC-legal) book's quote against that consensus, net
   of the book's own fee. Prop-only feeds shape the fair price but are never an
   alert or stake target.

The result feeds the existing worker alert pipeline; it never writes Pinnacle
CLV snapshots.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from scanner_config import CONFIG

_OVER = "Over"
_UNDER = "Under"
_OVER_UNDER = {_OVER.casefold(): _OVER, _UNDER.casefold(): _UNDER}
_MAIN_LINE_TYPES = frozenset({"", "main"})
_FULL_GAME_PERIODS = frozenset(
    {"", "full_game", "full game", "game", "regulation", "ft", "none"}
)
_PLAYER_NAME_SUFFIXES = frozenset({"jr", "sr", "ii", "iii", "iv", "v"})
_NON_PLAYER_PROP_KEYS = frozenset({"goalie_saves"})


def _is_player_prop_quote(quote: dict[str, Any]) -> bool:
    if quote.get("is_player_prop") is True:
        return True
    base = (
        str(quote.get("market_key") or quote.get("market") or "")
        .split(":", 1)[0]
        .casefold()
    )
    return base.startswith("player_") or base in _NON_PLAYER_PROP_KEYS


def _normalize_player_name(value: Any) -> str:
    text = " ".join(str(value or "").split())
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    # Some feeds append a team tag ("Peyton Watson (CLE)"); it is not part of
    # the player's name and would block a cross-book match.
    text = re.sub(r"\s*\([^)]*\)\s*$", "", text)
    parts = text.split()
    while parts and parts[-1].casefold().rstrip(".") in _PLAYER_NAME_SUFFIXES:
        parts.pop()
    return " ".join(parts).casefold()


def _base_market(quote: dict[str, Any]) -> str:
    return (
        str(quote.get("market_key") or quote.get("market") or "")
        .split(":", 1)[0]
        .casefold()
    )


def _effective_line_type(quote: dict[str, Any]) -> str:
    """Outcome-level line_type wins over the market-level one.

    Kalshi and Polymarket US attach ``line_type`` per outcome, so a market-level
    ``main`` (or a missing value) can still contain an alternate outcome.
    """
    value = quote.get("outcome_line_type")
    if value in (None, ""):
        value = quote.get("line_type")
    return str(value or "").strip().casefold()


def _line_value(quote: dict[str, Any]) -> float | None:
    raw = quote.get("point") if quote.get("point") is not None else quote.get("line")
    try:
        number = float(raw)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _kickoff(quote: dict[str, Any]) -> datetime | None:
    raw = quote.get("commence_time") or quote.get("kickoff")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if value.tzinfo is None:
        return None
    return value.astimezone(timezone.utc)


def _quote_time(quote: dict[str, Any]) -> datetime | None:
    """Freshest usable timestamp, mirroring scanner_logic._quote_time."""
    for field in ("last_seen_at", "last_update", "book_updated_at", "last_change_at"):
        raw = quote.get(field)
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    return None


def _quote_is_stale(quote: dict[str, Any], now: datetime, max_age_seconds: int) -> bool:
    """True when the quote carries a timestamp older than the age limit.

    Untimestamped quotes are kept (PropLine's usual 2-5 minute quote ages
    would otherwise discard most props); only positively-old quotes drop,
    matching the mainline scan's stale_quote semantics.
    """
    timestamp = _quote_time(quote)
    return bool(
        timestamp is not None
        and (now - timestamp).total_seconds() > max_age_seconds
    )


def devig_multiplicative(
    over_decimal: float, under_decimal: float
) -> tuple[float, float]:
    """Proportional de-vig: implied probabilities normalized to sum to 1."""
    if (
        not math.isfinite(over_decimal)
        or not math.isfinite(under_decimal)
        or over_decimal <= 1
        or under_decimal <= 1
    ):
        raise ValueError("Both decimal prices must be finite and greater than 1.")
    over = 1 / over_decimal
    under = 1 / under_decimal
    total = over + under
    if total <= 0:
        raise ValueError("Implied probability sum must be positive.")
    return over / total, under / total


def devig_power(
    over_decimal: float, under_decimal: float
) -> tuple[float, float] | None:
    """Power de-vig: solve ``p_over**k + p_under**k == 1``.

    Returns ``None`` when the market is not overround (no root above 1), which
    callers treat as "fall back to multiplicative".
    """
    if (
        not math.isfinite(over_decimal)
        or not math.isfinite(under_decimal)
        or over_decimal <= 1
        or under_decimal <= 1
    ):
        raise ValueError("Both decimal prices must be finite and greater than 1.")
    over = 1 / over_decimal
    under = 1 / under_decimal
    total = over + under
    if total <= 1 + 1e-12:
        # Already fair or arbitrage; implied prices need no vig removal.
        return over, under
    if abs(total - 1) <= 1e-12:
        return over, under
    if over**10 + under**10 > 1:
        return None
    low, high = 1.0, 10.0
    for _ in range(100):
        exponent = (low + high) / 2
        if over**exponent + under**exponent > 1:
            low = exponent
        else:
            high = exponent
    exponent = (low + high) / 2
    result = (over**exponent, under**exponent)
    if (
        not math.isfinite(result[0])
        or not math.isfinite(result[1])
        or result[0] <= 0
        or result[1] <= 0
    ):
        return None
    return result


def conservative_fair_probabilities(
    over_decimal: float, under_decimal: float
) -> tuple[float, float]:
    """Return (Over, Under) fair probabilities using the lower devig result."""
    multiplicative = devig_multiplicative(over_decimal, under_decimal)
    power = devig_power(over_decimal, under_decimal)
    if power is None:
        power = multiplicative
    return (
        min(multiplicative[0], power[0]),
        min(multiplicative[1], power[1]),
    )


def weighted_median(samples: list[tuple[float, float]]) -> float | None:
    """Weighted median of ``(probability, weight)`` samples."""
    if not samples:
        return None
    ordered = sorted(samples, key=lambda item: item[0])
    total_weight = sum(weight for _, weight in ordered)
    if total_weight <= 0:
        return None
    half = total_weight / 2.0
    cumulative = 0.0
    for index, (probability, weight) in enumerate(ordered):
        cumulative += weight
        if cumulative > half:
            return probability
        if math.isclose(cumulative, half) and index + 1 < len(ordered):
            return probability
    return ordered[-1][0]


def consensus_probability(
    samples: list[tuple[float, float]], clamp: float
) -> float | None:
    """Weighted mean after clamping outliers around the weighted median."""
    median = weighted_median(samples)
    if median is None:
        return None
    lower = max(0.0, median - clamp)
    upper = min(1.0, median + clamp)
    clamped = [
        (min(max(probability, lower), upper), weight)
        for probability, weight in samples
    ]
    total_weight = sum(weight for _, weight in clamped)
    if total_weight <= 0:
        return None
    return sum(probability * weight for probability, weight in clamped) / total_weight


def _book_weight(bookmaker_key: str, config=CONFIG) -> float:
    key = bookmaker_key.casefold()
    for name, weight in config.prop_book_weights:
        if name.casefold() == key:
            return float(weight)
    return 0.0


def _is_excluded_book(bookmaker_key: str, config=CONFIG) -> bool:
    key = bookmaker_key.casefold()
    return any(key == item.casefold() for item in config.prop_excluded_bookmakers)


def _is_alertable_book(bookmaker_key: str, config=CONFIG) -> bool:
    """True only for books the user can legally bet in NC.

    Prop-only feeds still price the consensus, but an alert that names Kalshi,
    Bovada, BetRivers, Unibet, or Underdog would not be actionable for this
    account.
    """
    key = bookmaker_key.casefold()
    return any(
        key == item.casefold() for item in config.prop_alert_bookmakers
    )


def _reported_liquidity_below_floor(quote: dict[str, Any], config=CONFIG) -> bool:
    """True when the feed reports size at the price below the liquidity floor.

    Mirrors the mainline scan: only an explicitly reported, finite liquidity
    below the floor drops the quote; unreported size never drops it.
    """
    liquidity = quote.get("liquidity")
    if liquidity is None or isinstance(liquidity, bool):
        return False
    try:
        value = float(liquidity)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(value):
        return False
    floor = float(config.min_liquidity_dollars)
    if str(quote.get("sport") or "").casefold() == "ncaab":
        floor = max(
            floor, float(getattr(config, "ncaab_min_liquidity_dollars", floor))
        )
    return value < floor


def _net_decimal(quote: dict[str, Any], config=CONFIG) -> float:
    """Post-fee decimal, preferring the feed's own price_after_fees."""
    gross = float(quote["odds_decimal"])
    net = quote.get("odds_decimal_net")
    try:
        net_value = float(net)
    except (TypeError, ValueError):
        net_value = math.nan
    if math.isfinite(net_value) and net_value > 1:
        return net_value
    fee = 0.0
    sportsbook = str(quote.get("sportsbook") or "")
    for name, configured_fee in config.book_fee_pct:
        if name == sportsbook:
            fee = float(configured_fee)
            break
    return 1 + (gross - 1) * (1 - fee)


def _is_prizepicks_flat(quote: dict[str, Any]) -> bool:
    """PrizePicks quotes both sides at +100; that is not a priced market."""
    if str(quote.get("bookmaker_key") or "").casefold() != "prizepicks":
        return False
    try:
        return float(quote.get("odds_american")) == 100.0
    except (TypeError, ValueError):
        return False


def _is_boosted_underdog(quote: dict[str, Any]) -> bool:
    """Underdog only reaches consensus at its clean ``payout_multiplier`` 1.0.

    Its quoted price already includes the multiplier, so mixing boosted and
    standard lines would compare different payout structures.
    """
    if str(quote.get("bookmaker_key") or "").casefold() != "underdog":
        return False
    try:
        multiplier = float(quote.get("payout_multiplier"))
    except (TypeError, ValueError):
        return True
    return abs(multiplier - 1.0) > 1e-9


def _selection(quote: dict[str, Any]) -> str | None:
    return _OVER_UNDER.get(str(quote.get("selection") or "").strip().casefold())


def _freshest(quote: dict[str, Any], current: dict[str, Any] | None) -> bool:
    if current is None:
        return True
    try:
        new_update = str(quote.get("last_update") or "")
        old_update = str(current.get("last_update") or "")
    except Exception:
        return True
    if new_update and old_update and new_update != old_update:
        return new_update > old_update
    try:
        return float(quote["odds_decimal"]) > float(current["odds_decimal"])
    except (KeyError, TypeError, ValueError):
        return False


def _build_player_aliases(quotes: list[dict[str, Any]]) -> dict[str, str]:
    """Map normalized names to an exact player_id when one is available."""
    aliases: dict[str, str] = {}
    ambiguous: set[str] = set()
    for quote in quotes:
        player_id = str(quote.get("player_id") or "").strip()
        name = _normalize_player_name(quote.get("player_name"))
        if not player_id or not name:
            continue
        existing = aliases.get(name)
        if existing is not None and existing != player_id:
            ambiguous.add(name)
        else:
            aliases[name] = player_id
    for name in ambiguous:
        aliases.pop(name, None)
    return aliases


def _player_identity(
    quote: dict[str, Any], aliases: dict[str, str]
) -> str:
    player_id = str(quote.get("player_id") or "").strip()
    if player_id:
        return f"id:{player_id}"
    name = _normalize_player_name(quote.get("player_name"))
    if not name:
        return ""
    alias = aliases.get(name)
    return f"id:{alias}" if alias else f"name:{name}"


def _group_key(
    quote: dict[str, Any], aliases: dict[str, str]
) -> tuple[Any, ...] | None:
    player = _player_identity(quote, aliases)
    line = _line_value(quote)
    market = _base_market(quote)
    event_id = quote.get("event_id")
    if not player or line is None or not market or event_id in (None, ""):
        return None
    period = str(quote.get("period") or "").strip().casefold()
    if period in _FULL_GAME_PERIODS:
        period = ""
    # Round the line so 13.5 and 13.5000001 from different feeds group together.
    return (
        str(event_id),
        str(quote.get("sport") or "").casefold(),
        market,
        player,
        round(line, 4),
        period,
    )


def _opportunity(
    quote: dict[str, Any],
    *,
    fair_probability: float,
    ev_pct: float,
    net_decimal: float,
    consensus_books: list[str],
    consensus_over: float,
    consensus_under: float,
    book_weight: float,
    config=CONFIG,
) -> dict[str, Any]:
    selection = _selection(quote)
    flags = ["prop-consensus"]
    if "post-fee" in str(quote.get("fee_rule") or "").casefold() or (
        quote.get("odds_decimal_net") is not None
        and float(quote["odds_decimal_net"]) < float(quote["odds_decimal"]) - 1e-9
    ):
        flags.append("post-fee")
    if book_weight >= 1.5:
        flags.append("sharp-book")
    else:
        flags.append("soft-book")
    if ev_pct >= float(getattr(config, "prop_verify_ev_pct", 12.0)):
        # Very large reported edges are a stale-line signature in settled
        # data; flag for verification (still alerted, like mainlines).
        flags.append("verify")
    line = _line_value(quote)
    row = {
        **quote,
        "market_key": _base_market(quote),
        # Keep the full per-player market identity for persistence and dedupe;
        # ``market_key`` itself stays the base market for filtering/display.
        "prop_market_key": str(quote.get("market_key") or ""),
        "line": line,
        "fair_probability": fair_probability,
        "win_probability": fair_probability,
        "lose_probability": 1 - fair_probability,
        "push_probability": 0.0,
        "ev_pct": ev_pct,
        "ev_per_100": ev_pct,
        "odds_decimal_net": net_decimal,
        "odds_decimal_executable": net_decimal,
        "odds_american_executable": quote.get("odds_american"),
        "executable_ev_pct": ev_pct,
        "execution_levels_used": 0,
        "execution_slippage_pct": 0.0,
        "execution_size_unknown": False,
        "pricing_method": "prop-consensus",
        "reference": f"Multi-book consensus ({len(consensus_books)} books)",
        "reference_book_count": len(consensus_books),
        "consensus_book_count": len(consensus_books),
        "consensus_books": consensus_books,
        "consensus_over_probability": consensus_over,
        "consensus_under_probability": consensus_under,
        "prop_consensus_probability": fair_probability,
        "prop_devig_methods": "multiplicative+power (lower)",
        "flags": ", ".join(flags),
    }
    # ``selection`` is already normalized to Over/Under by the caller.
    row["selection"] = selection
    return row


def scan_prop_ev(
    quotes: list[dict[str, Any]],
    config=CONFIG,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Find +EV player props against a multi-book consensus fair price.

    Returns ``{"opportunities": [...], "diagnostics": {...}}``. Every
    opportunity is already inside the configured prop EV floor and odds band;
    the worker applies its own schedule/dedup/alert gates afterwards.
    """
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    current = current.astimezone(timezone.utc)

    diagnostics: dict[str, Any] = {
        "quotes_seen": 0,
        "prop_quotes": 0,
        "groups": 0,
        "groups_with_consensus": 0,
        "opportunities": 0,
        "dropped": defaultdict(int),
    }

    prop_quotes = [quote for quote in quotes if _is_player_prop_quote(quote)]
    diagnostics["quotes_seen"] = len(quotes)
    diagnostics["prop_quotes"] = len(prop_quotes)
    if not prop_quotes:
        diagnostics["dropped"] = dict(diagnostics["dropped"])
        return {"opportunities": [], "diagnostics": diagnostics}

    aliases = _build_player_aliases(prop_quotes)
    grouped: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for quote in prop_quotes:
        if _selection(quote) is None:
            diagnostics["dropped"]["not_over_under"] += 1
            continue
        line_type = _effective_line_type(quote)
        if line_type not in _MAIN_LINE_TYPES:
            diagnostics["dropped"]["not_main_line"] += 1
            continue
        bookmaker_key = str(quote.get("bookmaker_key") or "").casefold()
        if not bookmaker_key:
            diagnostics["dropped"]["missing_bookmaker"] += 1
            continue
        if _is_excluded_book(bookmaker_key, config):
            diagnostics["dropped"]["excluded_bookmaker"] += 1
            continue
        if _book_weight(bookmaker_key, config) <= 0:
            diagnostics["dropped"]["unweighted_bookmaker"] += 1
            continue
        if _is_prizepicks_flat(quote):
            diagnostics["dropped"]["prizepicks_flat"] += 1
            continue
        if _is_boosted_underdog(quote):
            diagnostics["dropped"]["underdog_boosted"] += 1
            continue
        kickoff = _kickoff(quote)
        if kickoff is None:
            diagnostics["dropped"]["missing_commence_time"] += 1
            continue
        if quote.get("is_live") is True or quote.get("completed") is True:
            diagnostics["dropped"]["started"] += 1
            continue
        if kickoff <= current:
            diagnostics["dropped"]["started"] += 1
            continue
        if _quote_is_stale(quote, current, int(config.max_quote_age_seconds)):
            diagnostics["dropped"]["stale_quote"] += 1
            continue
        key = _group_key(quote, aliases)
        if key is None:
            diagnostics["dropped"]["missing_identity"] += 1
            continue
        grouped[key].append(quote)

    diagnostics["groups"] = len(grouped)
    opportunities: list[dict[str, Any]] = []

    for key, group_quotes in grouped.items():
        by_book: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        for quote in group_quotes:
            side = _selection(quote)
            if side is None:
                continue
            bookmaker_key = str(quote.get("bookmaker_key") or "").casefold()
            existing = by_book[bookmaker_key].get(side)
            if _freshest(quote, existing):
                by_book[bookmaker_key][side] = quote

        samples_over: list[tuple[float, float]] = []
        samples_under: list[tuple[float, float]] = []
        books_used: list[str] = []
        for bookmaker_key in sorted(by_book):
            sides = by_book[bookmaker_key]
            over_quote = sides.get(_OVER)
            under_quote = sides.get(_UNDER)
            if over_quote is None or under_quote is None:
                diagnostics["dropped"]["one_sided_book"] += 1
                continue
            weight = _book_weight(bookmaker_key, config)
            if weight <= 0:
                continue
            try:
                over_decimal = float(over_quote["odds_decimal"])
                under_decimal = float(under_quote["odds_decimal"])
            except (KeyError, TypeError, ValueError):
                diagnostics["dropped"]["invalid_price"] += 1
                continue
            try:
                fair_over, fair_under = conservative_fair_probabilities(
                    over_decimal, under_decimal
                )
            except ValueError:
                diagnostics["dropped"]["invalid_market"] += 1
                continue
            samples_over.append((fair_over, weight))
            samples_under.append((fair_under, weight))
            books_used.append(bookmaker_key)

        if len(books_used) < int(config.prop_min_consensus_books):
            diagnostics["dropped"]["insufficient_books"] += 1
            continue

        raw_over = consensus_probability(samples_over, config.prop_outlier_clamp)
        raw_under = consensus_probability(samples_under, config.prop_outlier_clamp)
        if raw_over is None or raw_under is None:
            diagnostics["dropped"]["invalid_consensus"] += 1
            continue
        total = raw_over + raw_under
        if total <= 0:
            diagnostics["dropped"]["invalid_consensus"] += 1
            continue
        consensus_over = raw_over / total
        consensus_under = raw_under / total
        diagnostics["groups_with_consensus"] += 1

        for bookmaker_key in sorted(by_book):
            sides = by_book[bookmaker_key]
            weight = _book_weight(bookmaker_key, config)
            if weight <= 0:
                continue
            for side in (_OVER, _UNDER):
                quote = sides.get(side)
                if quote is None:
                    continue
                # Prop-only feeds price the consensus above but can never be
                # the alert/stake target.
                if not _is_alertable_book(bookmaker_key, config):
                    diagnostics["dropped"]["non_alertable_bookmaker"] += 1
                    continue
                if _reported_liquidity_below_floor(quote, config):
                    diagnostics["dropped"]["below_min_liquidity"] += 1
                    continue
                try:
                    gross_decimal = float(quote["odds_decimal"])
                except (KeyError, TypeError, ValueError):
                    diagnostics["dropped"]["invalid_price"] += 1
                    continue
                if not math.isfinite(gross_decimal) or gross_decimal <= 1:
                    diagnostics["dropped"]["invalid_price"] += 1
                    continue
                try:
                    american = float(quote.get("odds_american"))
                except (TypeError, ValueError):
                    diagnostics["dropped"]["invalid_price"] += 1
                    continue
                if not (
                    config.prop_ev_american_min
                    <= american
                    <= config.prop_ev_american_max
                ):
                    diagnostics["dropped"]["outside_odds_band"] += 1
                    continue
                fair_probability = (
                    consensus_over if side == _OVER else consensus_under
                )
                net_decimal = _net_decimal(quote, config)
                ev_pct = (
                    fair_probability * (net_decimal - 1)
                    - (1 - fair_probability)
                ) * 100
                side_floor = float(config.prop_min_ev_pct)
                if side == _OVER:
                    side_floor += float(config.prop_over_min_ev_premium_pct)
                if ev_pct < side_floor:
                    diagnostics["dropped"]["below_min_ev"] += 1
                    continue
                opportunities.append(
                    _opportunity(
                        quote,
                        fair_probability=fair_probability,
                        ev_pct=ev_pct,
                        net_decimal=net_decimal,
                        consensus_books=books_used,
                        consensus_over=consensus_over,
                        consensus_under=consensus_under,
                        book_weight=weight,
                        config=config,
                    )
                )

    # One row per (event, player, market, line, book, side); keep the best EV.
    best: dict[tuple[Any, ...], dict[str, Any]] = {}
    for row in opportunities:
        identity = (
            row.get("event_id"),
            str(row.get("player_id") or "")
            or _normalize_player_name(row.get("player_name")),
            row.get("market_key"),
            row.get("line"),
            row.get("bookmaker_key"),
            row.get("selection"),
        )
        current_row = best.get(identity)
        if current_row is None or row["ev_pct"] > current_row["ev_pct"]:
            best[identity] = row

    final_rows = sorted(
        best.values(), key=lambda row: float(row.get("ev_pct", 0.0)), reverse=True
    )
    diagnostics["opportunities"] = len(final_rows)
    diagnostics["dropped"] = dict(diagnostics["dropped"])
    if final_rows:
        ev_values = [row["ev_pct"] for row in final_rows]
        diagnostics["ev_pct"] = {
            "min": min(ev_values),
            "max": max(ev_values),
        }
    return {"opportunities": final_rows, "diagnostics": diagnostics}
