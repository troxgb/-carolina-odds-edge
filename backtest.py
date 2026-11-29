"""Backtest +EV alerts and scanned opportunities by CLV and settled outcomes.

Supports:
1. Analyzing ``data/bets.db`` (``alert_ledger`` joined to ``ev_opportunity_log``
   and ``game_results``) broken down by sport, market type (including
   ``team_totals`` vs game ``totals``), sportsbook, ET band, and kickoff window.
2. Summarizing ``alert_history.json`` or a Telegram Desktop ``result.json``
   export when running away from the VPS database.

Usage:
    python backtest.py [--db data/bets.db] [--alert-history alert_history.json]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

import database

ET_ZONE = ZoneInfo("America/New_York")


def classify_market(market_key: Any, market_label: Any) -> str:
    """Distinguish h2h, spreads, game totals, and team totals."""
    key = str(market_key or "").split(":", 1)[0].strip().casefold()
    label = str(market_label or "").strip().casefold()
    if "team)" in label or "team total" in label:
        return "team_totals"
    if key in {"h2h", "spreads", "totals"}:
        return key
    if "moneyline" in label or label == "h2h":
        return "h2h"
    if "spread" in label:
        return "spreads"
    if "total" in label:
        return "totals"
    return "other"


def kickoff_bucket(minutes: float | None) -> str:
    if minutes is None:
        return "unknown"
    if minutes < 30:
        return "<30m"
    if minutes < 60:
        return "30-60m"
    if minutes < 180:
        return "1-3h"
    return "3h+"


def _american_to_decimal(american: Any) -> float | None:
    try:
        value = int(american)
    except (TypeError, ValueError):
        return None
    if value > 0:
        return 1.0 + value / 100.0
    if value < 0:
        return 1.0 - 100.0 / value
    return None


def _new_bucket() -> dict[str, Any]:
    return {
        "count": 0,
        "ev_sum": 0.0,
        "exec_ev_sum": 0.0,
        "exec_ev_count": 0,
        "clv_count": 0,
        "clv_sum": 0.0,
        "beat_close": 0,
        "won": 0,
        "lost": 0,
        "push": 0,
        "units_pl": 0.0,
    }


def _accumulate(bucket: dict[str, Any], row: dict[str, Any]) -> None:
    bucket["count"] += 1
    ev = row.get("ev_pct")
    if ev is not None:
        bucket["ev_sum"] += float(ev)
    exec_ev = row.get("executable_ev_pct")
    if exec_ev is not None:
        bucket["exec_ev_sum"] += float(exec_ev)
        bucket["exec_ev_count"] += 1
    clv = row.get("clv_pct")
    if clv is not None:
        clv_val = float(clv)
        bucket["clv_count"] += 1
        bucket["clv_sum"] += clv_val
        if clv_val > 0:
            bucket["beat_close"] += 1
    status = row.get("outcome_status")
    if status == "Won":
        bucket["won"] += 1
        bucket["units_pl"] += float(row.get("outcome_pl") or 0.0)
    elif status == "Lost":
        bucket["lost"] += 1
        bucket["units_pl"] += float(row.get("outcome_pl") or -1.0)
    elif status == "Push":
        bucket["push"] += 1


def _finalize_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
    graded = bucket["won"] + bucket["lost"] + bucket["push"]
    risked = bucket["won"] + bucket["lost"]
    return {
        "count": bucket["count"],
        "mean_ev_pct": round(bucket["ev_sum"] / bucket["count"], 2) if bucket["count"] else None,
        "mean_exec_ev_pct": (
            round(bucket["exec_ev_sum"] / bucket["exec_ev_count"], 2)
            if bucket["exec_ev_count"]
            else None
        ),
        "clv_count": bucket["clv_count"],
        "mean_clv_pct": (
            round(bucket["clv_sum"] / bucket["clv_count"], 2)
            if bucket["clv_count"]
            else None
        ),
        "beat_close_pct": (
            round(bucket["beat_close"] / bucket["clv_count"] * 100.0, 1)
            if bucket["clv_count"]
            else None
        ),
        "graded": graded,
        "record": f"{bucket['won']}-{bucket['lost']}-{bucket['push']}",
        "units_pl": round(bucket["units_pl"], 2),
        "roi_pct": round(bucket["units_pl"] / risked * 100.0, 2) if risked else None,
    }


def _aggregate_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    overall = _new_bucket()
    dims: dict[str, dict[str, dict[str, Any]]] = {
        "sport": defaultdict(_new_bucket),
        "market_type": defaultdict(_new_bucket),
        "sportsbook": defaultdict(_new_bucket),
        "et_band": defaultdict(_new_bucket),
        "kickoff_bucket": defaultdict(_new_bucket),
    }
    for row in rows:
        _accumulate(overall, row)
        _accumulate(dims["sport"][row.get("sport") or "unknown"], row)
        _accumulate(dims["market_type"][row.get("market_type") or "other"], row)
        _accumulate(dims["sportsbook"][row.get("sportsbook") or "unknown"], row)
        _accumulate(dims["et_band"][row.get("et_band") or "unknown"], row)
        _accumulate(dims["kickoff_bucket"][row.get("kickoff_bucket") or "unknown"], row)

    return {
        "overall": _finalize_bucket(overall),
        **{
            dim: {
                key: _finalize_bucket(val)
                for key, val in sorted(buckets.items(), key=lambda kv: -kv[1]["count"])
            }
            for dim, buckets in dims.items()
        },
    }


def backtest_database(db_path: str = database.DB_PATH) -> dict[str, Any]:
    """Backtest both dispatched ``alert_ledger`` +EV alerts and deduped ``ev_opportunity_log``."""
    if not os.path.exists(db_path):
        return {"error": f"Database not found: {db_path}"}

    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        results_map: dict[tuple[str, str], sqlite3.Row] = {}
        if "game_results" in tables:
            for res in conn.execute(
                "SELECT * FROM game_results WHERE completed = 1"
            ).fetchall():
                results_map[(res["sport"], res["event_id"])] = res

        opp_rows: list[dict[str, Any]] = []
        opp_by_key: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
        if "ev_opportunity_log" in tables:
            raw_opps = conn.execute(
                """
                SELECT * FROM ev_opportunity_log
                ORDER BY observed_at ASC
                """
            ).fetchall()
            seen_edges: set[tuple[Any, ...]] = set()
            for row in raw_opps:
                item = dict(row)
                effective_odds = (
                    item.get("odds_decimal_net")
                    if item.get("odds_decimal_net") is not None
                    else item.get("odds_decimal")
                )
                item["market_type"] = classify_market(
                    item.get("market_key"), item.get("market")
                )
                item["et_band"] = "all"
                item["kickoff_bucket"] = "unknown"
                try:
                    obs = datetime.fromisoformat(str(item["observed_at"]).replace("Z", "+00:00"))
                    kick = datetime.fromisoformat(str(item["commence_time"]).replace("Z", "+00:00"))
                    item["kickoff_bucket"] = kickoff_bucket(
                        (kick - obs).total_seconds() / 60.0
                    )
                except (TypeError, ValueError):
                    pass
                res = results_map.get((item.get("sport") or "", item.get("event_id") or ""))
                if res is not None and effective_odds:
                    graded = database.grade_bet_outcome(
                        item.get("market_key") or "",
                        item.get("market") or "",
                        item.get("selection") or "",
                        item.get("line"),
                        float(effective_odds),
                        res["home_team"],
                        res["away_team"],
                        res["home_score"],
                        res["away_score"],
                        team_scope=item.get("team") or "",
                    )
                    if graded is not None:
                        item["outcome_status"], item["outcome_pl"] = graded

                opp_by_key[
                    (
                        item.get("sport") or "",
                        item.get("event_id") or "",
                        item.get("market") or "",
                        item.get("selection") or "",
                        item.get("sportsbook") or "",
                    )
                ].append(item)

                edge_key = (
                    item.get("sport"),
                    item.get("event_id"),
                    item.get("market"),
                    item.get("period"),
                    item.get("selection"),
                    item.get("sportsbook"),
                    item.get("line"),
                )
                if edge_key not in seen_edges:
                    seen_edges.add(edge_key)
                    opp_rows.append(item)

        alert_rows: list[dict[str, Any]] = []
        if "alert_ledger" in tables:
            raw_alerts = conn.execute(
                """
                SELECT * FROM alert_ledger
                WHERE kind = 'ev'
                ORDER BY ts_utc ASC
                """
            ).fetchall()
            for alert in raw_alerts:
                item = dict(alert)
                item["market_type"] = classify_market(
                    item.get("market_key"), item.get("market")
                )
                item["kickoff_bucket"] = kickoff_bucket(item.get("minutes_to_kickoff"))
                candidates = opp_by_key.get(
                    (
                        item.get("sport") or "",
                        item.get("event_id") or "",
                        item.get("market") or "",
                        item.get("selection") or "",
                        item.get("sportsbook") or "",
                    ),
                    [],
                )
                matched = next(
                    (c for c in reversed(candidates) if (c.get("observed_at") or "") <= (item.get("ts_utc") or "")),
                    candidates[-1] if candidates else None,
                )
                if matched is not None:
                    item["clv_pct"] = matched.get("clv_pct")
                    item["outcome_status"] = matched.get("outcome_status")
                    item["outcome_pl"] = matched.get("outcome_pl")
                else:
                    res = results_map.get((item.get("sport") or "", item.get("event_id") or ""))
                    dec = _american_to_decimal(item.get("odds_american"))
                    if res is not None and dec is not None:
                        graded = database.grade_bet_outcome(
                            item.get("market_key") or "",
                            item.get("market") or "",
                            item.get("selection") or "",
                            item.get("line"),
                            dec,
                            res["home_team"],
                            res["away_team"],
                            res["home_score"],
                            res["away_score"],
                        )
                        if graded is not None:
                            item["outcome_status"], item["outcome_pl"] = graded
                alert_rows.append(item)

    return {
        "alerts": _aggregate_rows(alert_rows),
        "opportunities": _aggregate_rows(opp_rows),
    }


def summarize_alert_history_json(path: str) -> dict[str, Any]:
    """Summarize ``alert_history.json`` by sportsbook and market type."""
    if not os.path.exists(path):
        return {"error": f"File not found: {path}"}
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    ev_rows = []
    arb_count = 0
    for key, val in (data or {}).items():
        if str(key).startswith("__daily__|"):
            continue
        if str(key).startswith("arb_"):
            arb_count += 1
            continue
        parts = str(key).split("_")
        market = parts[1] if len(parts) > 1 else ""
        book = parts[-1] if len(parts) > 4 else ""
        ev_rows.append(
            {
                "market_type": classify_market("", market),
                "sportsbook": book,
                "ev_pct": val.get("ev") if isinstance(val, dict) else None,
            }
        )
    return {
        "ev_count": len(ev_rows),
        "arb_count": arb_count,
        "summary": _aggregate_rows(ev_rows),
    }


_TG_EV_RE = re.compile(
    r"(?P<sport>[A-Z0-9]+)\s*\|\s*(?P<book>.+?)\n.*?\+(?P<ev>[0-9.]+)%\s*EV",
    re.DOTALL,
)


def summarize_telegram_export(path: str) -> dict[str, Any]:
    """Parse a Telegram Desktop ``result.json`` export for +EV alert volume."""
    if not os.path.exists(path):
        return {"error": f"File not found: {path}"}
    with open(path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    rows = []
    for msg in payload.get("messages", []):
        text = msg.get("text")
        if isinstance(text, list):
            text = "".join(
                part.get("text", "") if isinstance(part, dict) else str(part)
                for part in text
            )
        if not isinstance(text, str) or "+EV" not in text:
            continue
        match = _TG_EV_RE.search(text)
        if not match:
            continue
        et_band = "unknown"
        date_str = msg.get("date")
        if isinstance(date_str, str):
            try:
                dt = datetime.fromisoformat(date_str).astimezone(ET_ZONE)
                et_band = f"{dt.hour:02d}:00 ET"
            except ValueError:
                pass
        rows.append(
            {
                "sport": match.group("sport").strip(),
                "sportsbook": match.group("book").strip(),
                "ev_pct": float(match.group("ev")),
                "market_type": classify_market("", text),
                "et_band": et_band,
            }
        )
    return {"parsed_ev_alerts": len(rows), "summary": _aggregate_rows(rows)}


def _print_section(title: str, report: dict[str, Any]) -> None:
    print(f"\n=== {title} ===")
    if "error" in report:
        print(report["error"])
        return
    print("Overall:", json.dumps(report.get("overall", {}), indent=2))
    for dim in ("sport", "market_type", "sportsbook", "et_band", "kickoff_bucket"):
        buckets = report.get(dim) or {}
        if not buckets:
            continue
        print(f"\n-- By {dim} --")
        for key, stats in buckets.items():
            print(
                f"  {key:<16} n={stats['count']:<4} "
                f"ev={stats['mean_ev_pct']}% clv={stats['mean_clv_pct']}% "
                f"(n_clv={stats['clv_count']}, beat={stats['beat_close_pct']}%) "
                f"rec={stats['record']} roi={stats['roi_pct']}%"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="Backtest +EV alerts by CLV and outcomes.")
    parser.add_argument("--db", default=database.DB_PATH, help="Path to SQLite bets.db")
    parser.add_argument("--alert-history", help="Optional path to alert_history.json")
    parser.add_argument("--telegram-export", help="Optional path to Telegram Desktop result.json")
    args = parser.parse_args()

    db_report = backtest_database(args.db)
    if "error" in db_report:
        print(db_report["error"])
    else:
        _print_section("Dispatched +EV Alerts (alert_ledger)", db_report["alerts"])
        _print_section("All Deduped +EV Edges (ev_opportunity_log)", db_report["opportunities"])

    if args.alert_history:
        hist_report = summarize_alert_history_json(args.alert_history)
        if "summary" in hist_report:
            _print_section(
                f"alert_history.json (ev={hist_report['ev_count']}, arb={hist_report['arb_count']})",
                hist_report["summary"],
            )
    if args.telegram_export:
        tg_report = summarize_telegram_export(args.telegram_export)
        if "summary" in tg_report:
            _print_section(
                f"Telegram Export (n={tg_report['parsed_ev_alerts']})",
                tg_report["summary"],
            )


if __name__ == "__main__":
    main()
