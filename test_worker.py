import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from worker import (
    ACTIVE_SPORTS,
    DEFAULT_MAX_EV_THRESHOLD,
    DEFAULT_MIN_ARB_ROI,
    DEFAULT_MIN_EV_THRESHOLD,
    MAX_HISTORY_AGE_SECONDS,
    MAX_SINGLE_BET,
    _atomic_write_json,
    apply_arbitrage_size_limits,
    filter_eligible_arbs,
    exchange_capacity_rejection,
    filter_exchange_capacity_arbs,
    filter_exchange_capacity_ev,
    is_p2p_exchange,
    build_alert_key,
    build_arbitrage_alert_key,
    build_ev_alert_slates,
    check_and_welcome_new_members,
    clean_expired_history,
    cycles_remaining_before_reset,
    detect_surge_moved_props,
    ev_slate_log_line,
    fetch_odds_with_fallback,
    format_kelly_units,
    format_telegram_alert,
    format_telegram_arbitrage_alert,
    format_welcome_guide,
    _ev_rank,
    _alert_grade,
    _ev_grade_base,
    _max_retry_after_seconds,
    alert_window_label,
    get_api_keys,
    in_ev_odds_range,
    is_game_started,
    load_alert_history,
    load_cached_odds,
    load_poll_state,
    plan_cycle_budget,
    poll_cooldown_seconds,
    poll_tier,
    refresh_game_results,
    run_worker,
    save_alert_history,
    save_cached_odds,
    save_poll_state,
    select_ev_alerts,
    send_telegram_message,
    should_alert,
    should_alert_arbitrage,
    scan_lead_hours,
    sport_alert_lead_window,
    sport_has_event_in_window,
    sport_minutes_to_next_start,
    sport_scan_priority,
    sport_window_priority,
    surge_remaining_seconds,
    weighted_cycles_remaining,
    worker_ev_settings,
)
from scanner_config import CONFIG
from propline_api import SPORT_CONFIG


class WorkerTests(unittest.TestCase):
    def setUp(self):
        # run_worker tests must never touch the real data/bets.db.
        self._tmp = tempfile.TemporaryDirectory()
        self._db_patch = patch.dict(
            os.environ,
            {"BETS_DB_PATH": os.path.join(self._tmp.name, "test-bets.db")},
        )
        self._db_patch.start()
        # run_worker tests must never call the live free scores endpoint.
        self._results_patch = patch("worker.refresh_game_results", return_value=0)
        self._results_patch.start()

    def tearDown(self):
        self._results_patch.stop()
        self._db_patch.stop()
        self._tmp.cleanup()

    def test_active_sports_configuration(self):
        self.assertEqual(
            ACTIVE_SPORTS,
            ["NCAAB", "NBA", "WNBA", "NHL", "NFL", "NCAAF", "UFC"],
        )
        self.assertNotIn("MLB", ACTIVE_SPORTS)
        # Every auto-scanned sport needs a PropLine sport key, otherwise it is
        # silently never selected (WNBA was missing basketball_wnba).
        for sport in ACTIVE_SPORTS:
            self.assertIn(sport, SPORT_CONFIG)
        self.assertEqual(SPORT_CONFIG["WNBA"], "basketball_wnba")
        self.assertEqual(SPORT_CONFIG["UFC"], "mma_ufc")

    def test_max_single_bet_cap_constant(self):
        self.assertEqual(MAX_SINGLE_BET, 300.0)
        self.assertEqual(DEFAULT_MIN_ARB_ROI, 1.0)

    def test_freshness_windows_are_split(self):
        # API payload stays small; local scan tolerates PropLine's typical
        # 2-5 minute last_update lag.
        self.assertEqual(CONFIG.api_max_age_seconds, 60)
        self.assertEqual(CONFIG.max_quote_age_seconds, 300)

    def test_filter_eligible_arbs_drops_profit_below_floor_after_cap(self):
        now = datetime(2026, 11, 20, 22, 0, tzinfo=timezone.utc)
        kickoff = (now + timedelta(hours=3)).isoformat()

        def arb(odds):
            return {
                "kickoff": kickoff,
                "total_stake": 600,
                "roi_pct": 5.0,
                "legs": [
                    {"odds_decimal": odds, "stake": 300},
                    {"odds_decimal": odds, "stake": 300},
                ],
            }

        # 2.05/2.05 is a real 2.4% arb, but $300 total only guarantees ~$7.32,
        # below the $10 floor. 2.40/2.40 clears it comfortably.
        thin = arb(2.05)
        fat = arb(2.40)

        kept = filter_eligible_arbs(
            [thin, fat], now, min_arb_roi=1.0, max_bet_cap=300.0
        )

        self.assertEqual(kept, [fat])
        self.assertLess(thin["profit"], 10.0)
        self.assertGreaterEqual(fat["profit"], 10.0)
        self.assertLessEqual(fat["total_stake"], 300.0)

    def test_is_game_started(self):
        now = datetime(2026, 11, 17, 20, 0, 0, tzinfo=timezone.utc)
        past = (now - timedelta(minutes=5)).isoformat()
        future = (now + timedelta(hours=2)).isoformat()

        self.assertTrue(is_game_started(past, now))
        self.assertTrue(is_game_started(now.isoformat(), now))
        self.assertFalse(is_game_started(future, now))
        self.assertFalse(is_game_started(None, now))
        self.assertFalse(is_game_started("invalid-time", now))

    def test_prestart_guard_blocks_imminent_kickoffs(self):
        # Provider clocks can run ~30 minutes late, so events inside the guard
        # window must be treated as unbetable rather than as upcoming.
        now = datetime(2026, 11, 21, 19, 56, 0, tzinfo=timezone.utc)
        soon = (now + timedelta(minutes=4)).isoformat()
        later = (now + timedelta(minutes=45)).isoformat()

        self.assertFalse(is_game_started(soon, now))
        self.assertTrue(is_game_started(soon, now, guard_minutes=30))
        self.assertFalse(is_game_started(later, now, guard_minutes=30))
        self.assertEqual(CONFIG.prestart_guard_minutes, 30)

    def test_build_alert_key_with_point_and_line(self):
        opp1 = {
            "event_id": "game-101",
            "market": "Spread -3.5",
            "selection": "North Carolina",
            "line": -3.5,
            "sportsbook": "DraftKings",
        }
        self.assertEqual(
            build_alert_key(opp1),
            "game-101_Spread -3.5_North Carolina_-3.5",
        )

        opp2 = {
            "game_id": "game-202",
            "market_key": "h2h",
            "selection": "Duke",
            "sportsbook": "FanDuel",
        }
        self.assertEqual(
            build_alert_key(opp2),
            "game-202_h2h_Duke_None",
        )

    def test_build_alert_key_separates_two_prop_players(self):
        base = {
            "event_id": "game-1",
            "market": "Player Points",
            "market_key": "player_points",
            "selection": "Over",
            "line": 20.5,
            "sportsbook": "FanDuel",
            "is_player_prop": True,
        }
        first = build_alert_key({**base, "player_id": "p1"})
        second = build_alert_key({**base, "player_id": "p2"})
        self.assertNotEqual(first, second)
        self.assertIn("p1", first)
        self.assertIn("p2", second)

    def test_build_alert_key_is_unchanged_for_mainlines(self):
        opp = {
            "event_id": "game-1",
            "market": "Moneyline",
            "selection": "Home",
            "sportsbook": "DraftKings",
            "player_name": "",
        }
        self.assertEqual(
            build_alert_key(opp), "game-1_Moneyline_Home_None"
        )

    def test_in_ev_odds_range_uses_the_prop_band(self):
        mainline = {"odds_american": -160}
        prop = {"odds_american": -240, "is_player_prop": True}
        self.assertFalse(in_ev_odds_range(mainline))
        self.assertTrue(in_ev_odds_range(prop))
        self.assertTrue(
            in_ev_odds_range({"odds_american": 200, "is_player_prop": True})
        )
        self.assertFalse(
            in_ev_odds_range({"odds_american": 210, "is_player_prop": True})
        )
        self.assertFalse(
            in_ev_odds_range({"odds_american": -260, "is_player_prop": True})
        )

    def test_select_ev_alerts_prefers_the_soonest_game_within_an_ev_band(self):
        now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

        def opportunity(event_id, minutes, ev):
            return {
                "event_id": event_id,
                "sport": "NBA",
                "kickoff": (now + timedelta(minutes=minutes)).isoformat(),
                "market": "Moneyline",
                "market_key": "h2h",
                "selection": "Home",
                "line": None,
                "sportsbook": "DraftKings",
                "odds_american": 120,
                "odds_decimal": 2.2,
                "ev_pct": ev,
            }

        soon = opportunity("soon", 30, 3.6)
        later = opportunity("later", 100, 3.9)
        sharpest = opportunity("sharpest", 120, 5.0)
        candidates = [soon, later, sharpest]
        slates = build_ev_alert_slates(candidates)
        chosen = select_ev_alerts(candidates, {}, now, slates)
        self.assertEqual(
            [row["event_id"] for row in chosen],
            ["sharpest", "soon", "later"],
        )

    def test_build_arbitrage_alert_key(self):
        arb = {
            "event_id": "game-999",
            "market": "Moneyline",
            "legs": [
                {"selection": "Home", "sportsbook": "FanDuel"},
                {"selection": "Away", "sportsbook": "DraftKings"},
            ],
        }
        key = build_arbitrage_alert_key(arb)
        self.assertEqual(key, "arb_game-999_Moneyline_Away_DraftKings-Home_FanDuel")

    def test_should_alert_new_key(self):
        history = {}
        self.assertTrue(should_alert("key1", 3.5, history))

    def test_should_alert_unchanged_or_lower_ev(self):
        history = {"key1": {"ev": 4.0, "timestamp": time.time()}}
        self.assertFalse(should_alert("key1", 4.0, history))
        self.assertFalse(should_alert("key1", 3.5, history))
        self.assertFalse(should_alert("key1", 5.4, history))

    def test_should_alert_significant_ev_increase(self):
        history = {"key1": {"ev": 4.0, "timestamp": time.time()}}
        self.assertTrue(should_alert("key1", 5.5, history))
        self.assertTrue(should_alert("key1", 6.0, history))

    def test_should_alert_arbitrage(self):
        history = {}
        self.assertTrue(should_alert_arbitrage("arb1", 2.0, history))

        history["arb1"] = {"roi": 2.0, "timestamp": time.time()}
        self.assertFalse(should_alert_arbitrage("arb1", 2.0, history))
        self.assertFalse(should_alert_arbitrage("arb1", 2.3, history))
        self.assertTrue(should_alert_arbitrage("arb1", 2.6, history))

    def test_format_kelly_units_and_cap_at_300(self):
        # Default bankroll is 1000, 1 unit = $10
        self.assertEqual(format_kelly_units(0.0), "0u")
        # Sub-unit positive stake floors to 0.25u minimum
        self.assertEqual(format_kelly_units(1.0), "0.25u")
        # 0.25u increments
        self.assertEqual(format_kelly_units(2.5), "0.25u")
        self.assertEqual(format_kelly_units(5.0), "0.5u")
        self.assertEqual(format_kelly_units(7.5), "0.75u")
        self.assertEqual(format_kelly_units(10.0), "1u")
        self.assertEqual(format_kelly_units(12.5), "1.25u")
        self.assertEqual(format_kelly_units(15.0), "1.5u")
        self.assertEqual(format_kelly_units(17.5), "1.75u")
        self.assertEqual(format_kelly_units(20.0), "2u")
        self.assertEqual(format_kelly_units(300.0), "30u")
        # Over $300 should be capped at 30u ($300)
        self.assertEqual(format_kelly_units(500.0), "30u")

    def test_clean_expired_history(self):
        now = 1000000.0
        history = {
            "fresh": {"ev": 3.5, "timestamp": now - 3600},
            "borderline": {"ev": 4.0, "timestamp": now - MAX_HISTORY_AGE_SECONDS},
            "expired": {"ev": 5.0, "timestamp": now - (MAX_HISTORY_AGE_SECONDS + 10)},
            "malformed": {"ev": 3.0},
        }
        cleaned = clean_expired_history(history, now)
        self.assertIn("fresh", cleaned)
        self.assertIn("borderline", cleaned)
        self.assertNotIn("expired", cleaned)
        self.assertNotIn("malformed", cleaned)

    def test_format_telegram_alert_is_concise_and_caps_at_300(self):
        opp = {
            "sport": "NBA",
            "matchup": "Boston Celtics vs Dallas Mavericks",
            "market": "Spread -4.5",
            "selection": "Boston Celtics",
            "line": -4.5,
            "odds_american": -110,
            "odds_decimal": 1.91,
            "sportsbook": "DraftKings",
            "fair_probability": 0.55,
            "ev_pct": 5.2,
            "kelly_stake": 500.0,  # Exceeds $300 cap -> should be capped at $300 (30u)
        }
        text = format_telegram_alert(opp)
        self.assertIn("+EV Mainline", text)
        self.assertIn("🏀 <b>NBA</b> · Boston Celtics vs Dallas Mavericks", text)
        self.assertIn("🎯 Boston Celtics -4.5 (Spread)", text)
        self.assertIn("💰 <b>DraftKings</b> -110 · <b>+5.2% EV</b>", text)
        self.assertIn("💵 <b>30u</b>", text)
        self.assertNotIn("($300.00)", text)
        # The old verbose fields are gone.
        self.assertNotIn("Fair Odds", text)
        self.assertNotIn("Recommended Stake", text)

    def test_verify_flag_shows_compact_marker(self):
        opp = {
            "sport": "NBA",
            "matchup": "Boston Celtics vs Dallas Mavericks",
            "market": "Moneyline",
            "selection": "Boston Celtics",
            "odds_american": 130,
            "odds_decimal": 2.30,
            "odds_decimal_executable": 2.2875,
            "executable_ev_pct": 3.10,
            "liquidity": 153.0,
            "sportsbook": "ProphetX",
            "fair_probability": 0.50,
            "ev_pct": 3.50,
            "kelly_stake": 10.0,
            "flags": "verify",
        }
        text = format_telegram_alert(opp)
        self.assertIn("⚠️ verify", text)
        self.assertNotIn("Executable Odds", text)

    def test_ev_rank_prefers_executable_ev(self):
        self.assertEqual(
            _ev_rank({"ev_pct": 6.0, "executable_ev_pct": 1.5}), 1.5
        )
        self.assertEqual(_ev_rank({"ev_pct": 6.0}), 6.0)
        self.assertEqual(_ev_rank({"ev_pct": None, "executable_ev_pct": 2.0}), 2.0)

    def test_prop_alert_is_concise(self):
        opp = {
            "sport": "NBA",
            "matchup": "Boston Celtics vs Dallas Mavericks",
            "market": "Player Points",
            "market_key": "player_points",
            "selection": "Over",
            "line": 24.5,
            "player_name": "Jayson Tatum",
            "is_player_prop": True,
            "odds_american": 120,
            "odds_decimal": 2.2,
            "odds_decimal_net": 2.15,
            "sportsbook": "FanDuel",
            "fair_probability": 0.474,
            "ev_pct": 4.2,
            "kelly_stake": 12.0,
            "consensus_book_count": 3,
            "consensus_books": ["pinnacle", "draftkings", "fanduel"],
            "flags": "prop-consensus, post-fee, soft-book",
        }
        text = format_telegram_alert(opp)
        self.assertIn("+EV Prop", text)
        self.assertIn("🏀 <b>NBA</b> · Boston Celtics vs Dallas Mavericks", text)
        self.assertIn("🎯 Jayson Tatum — Over 24.5 Points", text)
        self.assertIn("💰 <b>FanDuel</b> +120 · <b>+4.2% EV</b>", text)
        self.assertNotIn("Consensus:", text)

    def test_novig_and_prophetx_alerts_show_decimal_in_parentheses(self):
        base = {
            "sport": "NBA",
            "matchup": "Boston Celtics vs San Antonio Spurs",
            "market": "Player Points",
            "market_key": "player_points",
            "selection": "Over",
            "line": 5.5,
            "player_name": "Mitchell Robinson",
            "player_id": "nba:1629011",
            "is_player_prop": True,
            "fair_probability": 0.55,
            "ev_pct": 10.4,
            "kelly_stake": 10.0,
        }
        prophetx = format_telegram_alert(
            {
                **base,
                "sportsbook": "ProphetX",
                "odds_american": 129,
                "odds_decimal": 2.2931,
            }
        )
        self.assertIn("💰 <b>ProphetX</b> +129 (2.29) · <b>+10.4% EV</b>", prophetx)
        self.assertNotIn("(+129)", prophetx)

        novig = format_telegram_alert(
            {**base, "sportsbook": "Novig", "odds_american": 170, "odds_decimal": 2.70}
        )
        self.assertIn("💰 <b>Novig</b> +170 (2.70) · <b>+10.4% EV</b>", novig)
        self.assertNotIn("(+170)", novig)

        fanduel = format_telegram_alert(
            {**base, "sportsbook": "FanDuel", "odds_american": 120, "odds_decimal": 2.20}
        )
        self.assertIn("💰 <b>FanDuel</b> +120 · <b>+10.4% EV</b>", fanduel)
        self.assertNotIn("(2.20)", fanduel)

    def _grade_fixture(self, **overrides):
        opp = {
            "sport": "NBA",
            "matchup": "Boston Celtics vs Dallas Mavericks",
            "market": "Player Points",
            "market_key": "player_points",
            "selection": "Over",
            "line": 24.5,
            "player_name": "Jayson Tatum",
            "player_id": "nba:1629029",
            "is_player_prop": True,
            "odds_american": 120,
            "odds_decimal": 2.2,
            "sportsbook": "FanDuel",
            "bookmaker_key": "fanduel",
            "ev_pct": 10.0,
            "fair_probability": 0.5,
            "kelly_stake": 12.0,
        }
        opp.update(overrides)
        return opp

    def test_ev_grade_base_is_inverted_u(self):
        # Ramps up through the 6-12% sweet spot, decays past 12% (stale-line
        # signature in settled data).
        self.assertAlmostEqual(_ev_grade_base(4.0), 30.0)
        self.assertAlmostEqual(_ev_grade_base(6.0), 57.5)
        self.assertAlmostEqual(_ev_grade_base(8.0), 85.0)
        self.assertAlmostEqual(_ev_grade_base(12.0), 88.0)
        self.assertAlmostEqual(_ev_grade_base(16.0), 66.5)
        self.assertAlmostEqual(_ev_grade_base(25.0), 45.0)
        self.assertGreater(_ev_grade_base(10.0), _ev_grade_base(5.0))
        self.assertLess(_ev_grade_base(20.0), _ev_grade_base(10.0))

    def test_alert_grade_applies_book_side_and_market_adjustments(self):
        base = _alert_grade(self._grade_fixture())
        # 10% EV base ~86.5, Over -4, NBA player_points -4 -> ~78
        self.assertEqual(base, 78)

        under = _alert_grade(self._grade_fixture(selection="Under"))
        self.assertEqual(under, base + 4)

        prophetx = _alert_grade(
            self._grade_fixture(
                sportsbook="ProphetX", bookmaker_key="prophetx", selection="Under"
            )
        )
        self.assertLess(prophetx, under)

        threes = _alert_grade(
            self._grade_fixture(market_key="player_threes", selection="Under")
        )
        self.assertGreater(threes, under)

        cheap = _alert_grade(self._grade_fixture(ev_pct=5.0))
        self.assertLess(cheap, base)
        self.assertTrue(0 <= cheap <= 100)

    def test_alert_grade_skips_bad_ev_and_grades_mainlines(self):
        mainline = self._grade_fixture(is_player_prop=False, market_key="h2h")
        # Mainlines grade on the EV curve + settled-mainline adjustments
        # (NBA h2h +5 from the first refit): 10% EV base 86.5 + 5 = 91.5
        # -> 92 (banker's rounding), no prop book/side penalties.
        self.assertEqual(_alert_grade(mainline), 92)
        self.assertIsNone(_alert_grade(self._grade_fixture(ev_pct="bad")))

    def test_prop_and_mainline_alerts_both_show_grade(self):
        text = format_telegram_alert(self._grade_fixture())
        self.assertIn("· Grade 78", text)

        mainline_text = format_telegram_alert(
            self._grade_fixture(is_player_prop=False, market_key="h2h")
        )
        self.assertIn("· Grade ", mainline_text)

    def test_alert_lists_required_min_bet(self):
        opp = {
            "sport": "NBA",
            "matchup": "Boston Celtics vs Dallas Mavericks",
            "market": "Moneyline",
            "selection": "Boston Celtics",
            "odds_american": -110,
            "odds_decimal": 1.91,
            "sportsbook": "DraftKings",
            "fair_probability": 0.55,
            "ev_pct": 5.05,
            "kelly_stake": 12.0,
            "required_stake": 42.5,
        }
        text = format_telegram_alert(opp)
        self.assertIn("min $42.50", text)

    def test_exchange_capacity_uses_buffer_and_requires_liquidity(self):
        self.assertTrue(is_p2p_exchange({"bookmaker_key": "prophetx"}))
        self.assertTrue(is_p2p_exchange({"sportsbook": "Novig"}))
        self.assertFalse(is_p2p_exchange({"sportsbook": "DraftKings"}))

        entry = {"sportsbook": "ProphetX", "liquidity": 100.0}
        self.assertIsNone(exchange_capacity_rejection(entry, 85.0))
        reason = exchange_capacity_rejection(entry, 85.01)
        self.assertIsNotNone(reason)
        self.assertIn("only $85.00 is available", reason)
        self.assertIn(
            "no liquidity",
            exchange_capacity_rejection({"sportsbook": "Novig", "liquidity": None}, 10),
        )
        self.assertIsNone(
            exchange_capacity_rejection({"sportsbook": "DraftKings"}, 1000)
        )

    def test_ev_filter_drops_only_unfillable_exchange_bets(self):
        rows = [
            {"sportsbook": "ProphetX", "liquidity": 100.0, "required_stake": 90.0},
            {"sportsbook": "Novig", "liquidity": 100.0, "required_stake": 50.0},
            {"sportsbook": "DraftKings", "required_stake": 500.0},
        ]
        kept = filter_exchange_capacity_ev(rows)
        self.assertEqual(
            [row["sportsbook"] for row in kept], ["Novig", "DraftKings"]
        )

    def test_arb_filter_drops_when_exchange_hedge_exceeds_liquidity(self):
        arb = {
            "matchup": "A vs B",
            "legs": [
                {"sportsbook": "ProphetX", "stake": 120.0, "liquidity": 100.0},
                {"sportsbook": "DraftKings", "stake": 80.0},
            ],
        }
        self.assertEqual(filter_exchange_capacity_arbs([arb]), [])

        arb["legs"][0]["stake"] = 80.0
        kept = filter_exchange_capacity_arbs([arb])
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["legs"][0]["required_stake"], 80.0)

    def test_sport_scan_lead_windows(self):
        now = datetime(2026, 11, 23, 18, 0, tzinfo=timezone.utc)
        self.assertEqual(scan_lead_hours("NBA"), 24)
        self.assertEqual(scan_lead_hours("NFL"), 72)
        self.assertEqual(scan_lead_hours("NCAAF"), 48)
        self.assertEqual(scan_lead_hours("UFC"), 24)
        self.assertTrue(
            sport_has_event_in_window(
                "NBA", [{"commence_time": "2026-11-24T12:00:00Z"}], now
            )
        )
        self.assertFalse(
            sport_has_event_in_window(
                "NBA", [{"commence_time": "2026-11-25T00:00:00Z"}], now
            )
        )
        self.assertFalse(
            sport_has_event_in_window(
                "UFC", [{"commence_time": "2026-11-28T00:00:00Z"}], now
            )
        )
        self.assertTrue(
            sport_has_event_in_window(
                "UFC", [{"commence_time": "2026-11-24T12:00:00Z"}], now
            )
        )
        self.assertTrue(sport_has_event_in_window("NBA", [{"live": True}], now))
        self.assertFalse(
            sport_has_event_in_window(
                "NBA", [{"completed": True, "live": True}], now
            )
        )

    def test_format_welcome_guide_content(self):
        guide = format_welcome_guide("Alex")
        self.assertIn("Welcome to Not Your Bookie Edge, Alex!", guide)
        self.assertIn("What is +EV (Expected Value)?", guide)
        self.assertIn("What is a 'Unit' (u)?", guide)
        self.assertIn("1 unit (1u) = 1% of your total betting bankroll.", guide)
        self.assertIn("What is an Arbitrage Alert", guide)
        self.assertIn("How to Read Alerts:", guide)
        self.assertIn("Pro-Tip:", guide)

    def test_check_and_welcome_new_members(self):
        with patch("worker._new_telegram_session") as mock_session_factory:
            mock_session = MagicMock()
            mock_session.get.return_value = MagicMock(
                status_code=200,
                json=lambda: {
                    "result": [
                        {
                            "update_id": 1001,
                            "message": {
                                "chat": {"id": 12345},
                                "new_chat_members": [
                                    {"id": 999, "first_name": "Jordan", "is_bot": False}
                                ],
                            },
                        }
                    ]
                },
            )
            mock_session.post.return_value = MagicMock(status_code=200)
            mock_session_factory.return_value = mock_session

            welcomed = check_and_welcome_new_members("fake_token", "12345")
            self.assertEqual(welcomed, 1)
            mock_session.post.assert_called_once()
            call_kwargs = mock_session.post.call_args[1]
            self.assertIn("Jordan", call_kwargs["json"]["text"])

    def test_format_telegram_arbitrage_alert(self):
        arb = {
            "sport": "NBA",
            "matchup": "Lakers vs Warriors",
            "market": "Moneyline",
            "total_stake": 500.0,
            "profit": 12.25,
            "roi_pct": 2.4,
            "locked_payout": 512.25,
            "legs": [
                {
                    "selection": "Lakers",
                    "sportsbook": "FanDuel",
                    "odds_decimal": 2.15,
                    "odds_american": 115,
                    "stake": 238.0,
                    "payout": 511.70,
                },
                {
                    "selection": "Warriors",
                    "sportsbook": "DraftKings",
                    "odds_decimal": 1.95,
                    "odds_american": -105,
                    "stake": 262.0,
                    "payout": 510.90,
                },
            ],
        }
        text = format_telegram_arbitrage_alert(arb)
        self.assertIn("⚡ <b>ARB</b>", text)
        self.assertIn("🏀 <b>NBA</b> · Lakers vs Warriors", text)
        self.assertIn("🎯 Moneyline", text)
        self.assertIn("+$12.25 (+2.4% ROI)", text)
        self.assertIn("$500 staked", text)
        self.assertIn("1️⃣ Lakers · FanDuel +115 · $238", text)
        self.assertIn("2️⃣ Warriors · DraftKings -105 · $262", text)
        self.assertNotIn("Locked Payout", text)
        self.assertNotIn("Leg 1:", text)

    def test_send_telegram_message_success_and_failure(self):
        with patch("worker._new_telegram_session") as mock_session_factory:
            mock_session = MagicMock()
            mock_session.post.return_value = MagicMock(status_code=200)
            mock_session_factory.return_value = mock_session
            self.assertTrue(send_telegram_message("test_token", "test_chat", "Hello"))

        with patch("worker._new_telegram_session") as mock_session_factory:
            mock_session = MagicMock()
            mock_session.post.return_value = MagicMock(status_code=400, text="Bad Request")
            mock_session_factory.return_value = mock_session
            self.assertFalse(send_telegram_message("test_token", "test_chat", "Hello"))

        self.assertFalse(send_telegram_message("", "test_chat", "Hello"))
        self.assertFalse(send_telegram_message("test_token", "", "Hello"))

    def test_save_and_load_alert_history(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = os.path.join(tmpdir, "alert_history.json")
            data = {"game_1": {"ev": 4.5, "timestamp": 123456.7}}
            save_alert_history(data, file_path)
            loaded = load_alert_history(file_path)
            self.assertEqual(loaded, data)

    def test_save_and_load_cached_odds(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            file_path = os.path.join(tmpdir, "cached_odds.json")
            quotes = [
                {
                    "event_id": "1",
                    "odds_decimal": 2.0,
                    "odds_american_net": 166,
                    "odds_decimal_net": 2.66,
                    "fee_rule": "0.03 x price x (1 - price)",
                }
            ]
            opps = [{"event_id": "1", "ev_pct": 5.0}]
            arbs = [{"event_id": "1", "profit": 20.0}]
            now = datetime.now(timezone.utc)
            save_cached_odds(quotes, opps, arbs, ["NBA"], now, file_path)

            loaded = load_cached_odds(file_path)
            self.assertIsNotNone(loaded)
            self.assertEqual(len(loaded["quotes"]), 1)
            self.assertEqual(len(loaded["opportunities"]), 1)
            self.assertEqual(len(loaded["arbitrage"]), 1)
            self.assertEqual(loaded["sports"], ["NBA"])
            # Post-fee fields must survive the cache trim for CLV/display.
            self.assertEqual(loaded["quotes"][0]["odds_decimal_net"], 2.66)
            self.assertEqual(loaded["quotes"][0]["odds_american_net"], 166)
            self.assertEqual(
                loaded["quotes"][0]["fee_rule"], "0.03 x price x (1 - price)"
            )

    def test_run_worker_e2e_flow_with_ev_and_arbitrage(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            hist_file = os.path.join(tmpdir, "alert_history.json")
            cache_file = os.path.join(tmpdir, "cached_odds.json")

            future_kickoff = (
                datetime.now(timezone.utc) + timedelta(hours=2)
            ).isoformat()
            past_kickoff = (
                datetime.now(timezone.utc) - timedelta(hours=1)
            ).isoformat()

            mock_quotes = [
                {"event_id": "event_1", "kickoff": future_kickoff},
                {"event_id": "event_2", "kickoff": past_kickoff},
            ]

            mock_opps = [
                {
                    "event_id": "event_1",
                    "sport": "NBA",
                    "matchup": "Team A vs Team B",
                    "market": "Spread -2.5",
                    "selection": "Team A",
                    "line": -2.5,
                    "sportsbook": "FanDuel",
                    "odds_american": -110,
                    "odds_decimal": 1.91,
                    "fair_probability": 0.56,
                    "ev_pct": 4.5,
                    "kickoff": future_kickoff,
                },
            ]

            mock_arbs = [
                {
                    "sport": "NBA",
                    "event_id": "event_1",
                    "matchup": "Team A vs Team B",
                    "market": "Moneyline",
                    "kickoff": future_kickoff,
                    "total_stake": 500.0,
                    "implied_probability_sum": 0.9307,
                    "profit": 37.2,
                    "roi_pct": 7.44,
                    "locked_payout": 537.2,
                    "legs": [
                        {
                            "selection": "Team A",
                            "sportsbook": "FanDuel",
                            "odds_decimal": 2.2,
                            "stake": 244.0,
                            "payout": 536.8,
                        },
                        {
                            "selection": "Team B",
                            "sportsbook": "DraftKings",
                            "odds_decimal": 2.1,
                            "stake": 256.0,
                            "payout": 537.6,
                        },
                    ],
                },
                {
                    "sport": "NBA",
                    "event_id": "event_low",
                    "matchup": "Low ROI",
                    "market": "Moneyline",
                    "kickoff": future_kickoff,
                    "total_stake": 500.0,
                    "profit": 2.0,
                    "roi_pct": 0.4,  # Under 1.0% min ROI -> must be filtered
                    "legs": [
                        {"selection": "A", "sportsbook": "FanDuel", "odds_decimal": 2.0, "stake": 250.0},
                        {"selection": "B", "sportsbook": "DraftKings", "odds_decimal": 2.02, "stake": 250.0},
                    ],
                },
            ]

            with patch("worker.run_api") as mock_run_api, patch(
                "worker.scan_pinnacle_ev"
            ) as mock_scan, patch(
                "worker.find_arbitrage_opportunities"
            ) as mock_find_arb, patch(
                "worker.send_telegram_message"
            ) as mock_send:
                mock_run_api.return_value = {
                    "quotes": mock_quotes,
                    "errors": [],
                    "warnings": [],
                }
                mock_scan.return_value = {"opportunities": mock_opps}
                mock_find_arb.return_value = mock_arbs
                mock_send.return_value = True

                with patch.dict(
                    os.environ,
                    {
                        "PROPLINE_API_KEY": "test_api_key",
                        "TELEGRAM_BOT_TOKEN": "bot_token",
                        "TELEGRAM_CHAT_ID": "chat_id",
                    },
                ):
                    result = run_worker(
                        sports=["NBA"],
                        min_ev=3.0,
                        min_arb_roi=1.0,
                        history_file=hist_file,
                        cache_file=cache_file,
                    )

            self.assertTrue(result["success"])
            self.assertEqual(result["eligible_opportunities"], 1)
            # Fixture arb is 7.4% ROI / $37.20 profit: clears the 1% ROI floor and $10 profit minimum.
            self.assertEqual(result["eligible_arbitrages"], 1)
            self.assertEqual(result["ev_alerts_sent"], 1)
            self.assertEqual(result["arb_alerts_sent"], 1)
            self.assertEqual(mock_send.call_count, 2)

    def test_dry_run_does_not_poison_alert_history(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            hist_file = os.path.join(tmpdir, "alert_history.json")
            cache_file = os.path.join(tmpdir, "cached_odds.json")
            seed = {"sentinel": {"ev": 1.0, "timestamp": 1.0}}
            save_alert_history(seed, hist_file)

            future_kickoff = (
                datetime.now(timezone.utc) + timedelta(hours=2)
            ).isoformat()
            mock_opps = [
                {
                    "event_id": "dry-event",
                    "sport": "NBA",
                    "matchup": "Team A vs Team B",
                    "market": "Spread -2.5",
                    "selection": "Team A",
                    "line": -2.5,
                    "sportsbook": "FanDuel",
                    "odds_american": -110,
                    "odds_decimal": 1.91,
                    "fair_probability": 0.56,
                    "ev_pct": 4.5,
                    "kickoff": future_kickoff,
                }
            ]
            mock_arbs = [
                {
                    "sport": "NBA",
                    "event_id": "dry-event",
                    "matchup": "Team A vs Team B",
                    "market": "Moneyline",
                    "kickoff": future_kickoff,
                    "total_stake": 500.0,
                    "implied_probability_sum": 0.9307,
                    "profit": 37.2,
                    "roi_pct": 7.44,
                    "locked_payout": 537.2,
                    "legs": [
                        {
                            "selection": "Team A",
                            "sportsbook": "FanDuel",
                            "odds_decimal": 2.2,
                            "stake": 244.0,
                            "payout": 536.8,
                        },
                        {
                            "selection": "Team B",
                            "sportsbook": "DraftKings",
                            "odds_decimal": 2.1,
                            "stake": 256.0,
                            "payout": 537.6,
                        },
                    ],
                }
            ]

            with (
                patch("worker.run_api") as mock_run_api,
                patch("worker.scan_pinnacle_ev") as mock_scan,
                patch("worker.find_arbitrage_opportunities") as mock_find_arb,
                patch("worker.send_telegram_message") as mock_send,
            ):
                mock_run_api.return_value = {
                    "quotes": [{"event_id": "dry-event", "kickoff": future_kickoff}],
                    "errors": [],
                    "warnings": [],
                }
                mock_scan.return_value = {"opportunities": mock_opps}
                mock_find_arb.return_value = mock_arbs
                mock_send.return_value = True

                with patch.dict(
                    os.environ,
                    {
                        "PROPLINE_API_KEY": "test_api_key",
                        "TELEGRAM_BOT_TOKEN": "bot_token",
                        "TELEGRAM_CHAT_ID": "chat_id",
                    },
                ):
                    with redirect_stdout(io.StringIO()):
                        result = run_worker(
                            sports=["NBA"],
                            min_ev=3.0,
                            min_arb_roi=1.0,
                            history_file=hist_file,
                            cache_file=cache_file,
                            dry_run=True,
                        )

            self.assertTrue(result["success"])
            self.assertEqual(result["ev_alerts_sent"], 1)
            self.assertEqual(result["arb_alerts_sent"], 1)
            mock_send.assert_not_called()
            self.assertEqual(load_alert_history(hist_file), seed)

    def test_dispatched_alerts_are_ledgered_and_clv_is_finalized(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            hist_file = os.path.join(tmpdir, "alert_history.json")
            cache_file = os.path.join(tmpdir, "cached_odds.json")
            kickoff = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
            mock_opps = [
                {
                    "event_id": "ledger-ev",
                    "sport": "NBA",
                    "matchup": "Team A vs Team B",
                    "market": "Moneyline",
                    "market_key": "h2h",
                    "selection": "Team A",
                    "line": None,
                    "sportsbook": "FanDuel",
                    "bookmaker_key": "fanduel",
                    "odds_american": 150,
                    "odds_decimal": 2.5,
                    "fair_probability": 0.52,
                    "ev_pct": 4.5,
                    "executable_ev_pct": 4.1,
                    "kickoff": kickoff,
                }
            ]
            mock_arbs = [
                {
                    "event_id": "ledger-arb",
                    "sport": "NBA",
                    "matchup": "Team C vs Team D",
                    "market": "Moneyline",
                    "kickoff": kickoff,
                    "total_stake": 500.0,
                    "profit": 37.2,
                    "roi_pct": 7.44,
                    "legs": [
                        {"selection": "C", "sportsbook": "FanDuel", "odds_decimal": 2.2, "stake": 244.0},
                        {"selection": "D", "sportsbook": "DraftKings", "odds_decimal": 2.1, "stake": 256.0},
                    ],
                }
            ]
            with (
                patch("worker.run_api") as mock_run_api,
                patch("worker.scan_pinnacle_ev") as mock_scan,
                patch("worker.find_arbitrage_opportunities") as mock_find_arb,
                patch("worker.send_telegram_message", return_value=True),
                patch("worker.persist_alerts_to_ledger") as mock_ledger,
                patch("worker.finalize_pending_opportunities") as mock_finalize,
            ):
                mock_run_api.return_value = {"quotes": [], "errors": [], "warnings": []}
                mock_scan.return_value = {"opportunities": mock_opps}
                mock_find_arb.return_value = mock_arbs
                with patch.dict(
                    os.environ,
                    {
                        "PROPLINE_API_KEY": "test_api_key",
                        "TELEGRAM_BOT_TOKEN": "bot_token",
                        "TELEGRAM_CHAT_ID": "chat_id",
                    },
                ), patch(
                    "worker.alert_band", return_value="peak"
                ), redirect_stdout(io.StringIO()):
                    result = run_worker(
                        sports=["NBA"],
                        min_ev=3.5,
                        min_arb_roi=1.0,
                        history_file=hist_file,
                        cache_file=cache_file,
                    )

            self.assertTrue(result["success"])
            mock_finalize.assert_called_once()
            mock_ledger.assert_called_once()
            rows = mock_ledger.call_args.args[0]
            self.assertEqual([row["kind"] for row in rows], ["ev", "arb"])
            self.assertEqual(rows[0]["et_band"], "peak")
            self.assertEqual(rows[0]["alert_key"], "ledger-ev_Moneyline_Team A_None")
            self.assertAlmostEqual(rows[0]["executable_ev_pct"], 4.1)
            self.assertTrue(119.0 <= rows[0]["minutes_to_kickoff"] <= 120.0)
            self.assertAlmostEqual(rows[1]["roi_pct"], 7.1)

    def test_dry_run_neither_ledgers_nor_finalizes(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            hist_file = os.path.join(tmpdir, "alert_history.json")
            cache_file = os.path.join(tmpdir, "cached_odds.json")
            kickoff = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
            mock_opps = [
                {
                    "event_id": "dry-ledger",
                    "sport": "NBA",
                    "matchup": "Team A vs Team B",
                    "market": "Moneyline",
                    "market_key": "h2h",
                    "selection": "Team A",
                    "line": None,
                    "sportsbook": "FanDuel",
                    "odds_american": 150,
                    "odds_decimal": 2.5,
                    "fair_probability": 0.52,
                    "ev_pct": 4.5,
                    "kickoff": kickoff,
                }
            ]
            with (
                patch("worker.run_api") as mock_run_api,
                patch("worker.scan_pinnacle_ev") as mock_scan,
                patch("worker.find_arbitrage_opportunities") as mock_find_arb,
                patch("worker.persist_alerts_to_ledger") as mock_ledger,
                patch("worker.finalize_pending_opportunities") as mock_finalize,
            ):
                mock_run_api.return_value = {"quotes": [], "errors": [], "warnings": []}
                mock_scan.return_value = {"opportunities": mock_opps}
                mock_find_arb.return_value = []
                with patch.dict(
                    os.environ,
                    {
                        "PROPLINE_API_KEY": "test_api_key",
                        "TELEGRAM_BOT_TOKEN": "bot_token",
                        "TELEGRAM_CHAT_ID": "chat_id",
                    },
                ), redirect_stdout(io.StringIO()):
                    result = run_worker(
                        sports=["NBA"],
                        min_ev=3.5,
                        min_arb_roi=1.0,
                        history_file=hist_file,
                        cache_file=cache_file,
                        dry_run=True,
                    )

            self.assertTrue(result["success"])
            mock_ledger.assert_not_called()
            mock_finalize.assert_not_called()

    def test_get_api_keys_ordering_and_fallback(self):
        with patch.dict(
            os.environ,
            {
                "PROPLINE_API_KEY": "primary_key",
                "PROPLINE_API_KEY_BACKUP": "backup_key",
            },
            clear=True,
        ):
            keys = get_api_keys()
            self.assertEqual(keys, ["primary_key", "backup_key"])

    def test_plan_cycle_budget_skips_when_daily_budget_is_exhausted(self):
        now = datetime(2026, 1, 1, 6, 0, tzinfo=timezone.utc)
        with patch("worker.remaining_quota_for_key", return_value=0), patch(
            "worker._load_cached_json", return_value={}
        ):
            plan = plan_cycle_budget(["key_1"], ["NBA", "NHL"], now, None)
        self.assertTrue(plan["skipped"])
        self.assertEqual(plan["sports"], [])
        self.assertIn("exhausted", plan["reason"])

    def test_plan_cycle_budget_trims_sports_to_fit_remaining_credits(self):
        now = datetime(2026, 1, 1, 6, 0, tzinfo=timezone.utc)  # 01:00 ET
        sports = ["NBA", "NHL", "NFL", "NCAAF", "NCAAB", "UFC"]
        with patch("worker.remaining_quota_for_key", return_value=2), patch(
            "worker._load_cached_json", return_value={}
        ):
            plan = plan_cycle_budget(["key_1"], sports, now, None)
        self.assertFalse(plan["skipped"])
        # 2 credits / 1.5 per call = 1 sport.
        self.assertEqual(plan["sports"], ["NBA"])
        self.assertEqual(plan["reserve"], 0)

    def test_plan_cycle_budget_holds_credits_for_prime_ramp(self):
        # 13:00 ET on 2026-01-01 is 18:00 UTC (EST), inside the 12:00-17:00 ET
        # ramp where prime-hours quota is held back.
        now = datetime(2026, 1, 1, 18, 0, tzinfo=timezone.utc)
        sports = ["NBA", "NHL", "NFL", "NCAAF", "NCAAB", "UFC"]
        with patch("worker.remaining_quota_for_key", return_value=604), patch(
            "worker._load_cached_json", return_value={}
        ):
            plan = plan_cycle_budget(["key_1"], sports, now, None)
        self.assertFalse(plan["skipped"])
        self.assertEqual(plan["reserve"], CONFIG.quota_prime_reserve_requests)
        # 604 - 600 reserve = 4 credits. Two calls technically fit, but pacing
        # across the 60 cycles left before the 00:00 UTC reset allows one.
        self.assertEqual(len(plan["sports"]), 1)

    def test_plan_cycle_budget_keeps_free_aux_refreshes(self):
        now = datetime(2026, 1, 1, 6, 0, tzinfo=timezone.utc)
        sports = ["NBA", "NHL", "NFL"]
        # Injuries and scores are free-tier, so a thin odds budget must not
        # disable them; only the /odds sport list is trimmed.
        with patch("worker.remaining_quota_for_key", return_value=2), patch(
            "worker._load_cached_json", return_value=None
        ):
            plan = plan_cycle_budget(["key_1"], sports, now, None)
        self.assertFalse(plan["skipped"])
        self.assertTrue(plan["allow_injuries"])
        self.assertTrue(plan["allow_scores"])
        self.assertEqual(plan["sports"], ["NBA"])

    def test_plan_cycle_budget_never_exceeds_total_daily_budget(self):
        now = datetime(2026, 1, 1, 6, 0, tzinfo=timezone.utc)
        sports = ["NBA", "NHL", "NFL", "NCAAF", "NCAAB", "UFC"]
        with patch("worker.remaining_quota_for_key", return_value=1000), patch(
            "worker._load_cached_json", return_value={}
        ):
            plan = plan_cycle_budget(["key_1", "key_2"], sports, now, None)
        # 2 keys x 950 soft budget = 1,900 usable, under the 2,000 account cap.
        self.assertEqual(plan["available"], 1900)
        self.assertLessEqual(plan["available"], CONFIG.quota_daily_total_budget)

    def test_cycles_remaining_before_reset_counts_the_full_day(self):
        # 00:00 UTC is 19:00 ET on Monday 2026-01-05, so the quota day spans
        # Monday evening and Tuesday with no day-specific extras: 214 cycles.
        now = datetime(2026, 1, 6, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(cycles_remaining_before_reset(now), 214)

    def test_cycles_remaining_includes_day_specific_cron_additions(self):
        # 2026-01-11 00:00 UTC is Saturday 19:00 ET; the next quota day
        # includes Sunday's */5 11-12 inactive-list runs (+18 cycles).
        now = datetime(2026, 1, 11, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(cycles_remaining_before_reset(now), 232)

    def test_ev_slate_log_line_reports_a_stable_betting_day(self):
        # The old "no active slate" line flickered as the earliest game
        # started. The replacement names the betting day and the count inside
        # the per-bet window, so a quiet cycle is not read as suppression.
        slates = build_ev_alert_slates(
            [
                {"event_id": "g1", "kickoff": "2026-11-20T00:00:00+00:00"},
                {"event_id": "g2", "kickoff": "2026-11-20T03:00:00+00:00"},
                # A far-future game in the odds feed must not add its date.
                {"event_id": "g3", "kickoff": "2026-12-25T00:00:00+00:00"},
            ]
        )
        evening = datetime(2026, 11, 19, 22, 0, tzinfo=timezone.utc)  # 17:00 ET
        late = datetime(2026, 11, 20, 1, 0, tzinfo=timezone.utc)  # 20:00 ET
        line = ev_slate_log_line(slates, [], evening)
        self.assertIn("EV slate 2026-11-19", line)
        self.assertIn("0 of 0", line)
        self.assertNotIn("2026-12-25", line)
        # Same betting day even after the earliest game has tipped.
        self.assertIn("EV slate 2026-11-19", ev_slate_log_line(slates, [], late))

        # When an edge is alertable, the label names its betting day and the
        # count rises to 1.
        opp = {
            "event_id": "g1",
            "sport": "NBA",
            "market": "Spread",
            "selection": "Home",
            "line": -3.5,
            "sportsbook": "DraftKings",
            "ev_pct": 6.0,
            "odds_american": 150,
            "kickoff": "2026-11-20T00:00:00+00:00",
        }
        active = ev_slate_log_line(slates, [opp], evening)
        self.assertIn("EV slate 2026-11-19", active)
        self.assertIn("1 of 1", active)

    def test_plan_cycle_budget_paces_spend_instead_of_burning_it_all(self):
        # 01:00 ET with 40 credits left: 40 / ~174 cycles is well under one
        # 1.5-credit call, so the planner must scan a single sport per cycle
        # rather than spending 40 credits in 27 cycles before the evening.
        now = datetime(2026, 1, 1, 6, 0, tzinfo=timezone.utc)
        sports = ["NBA", "NHL", "NFL", "NCAAF", "NCAAB", "UFC"]
        with patch("worker.remaining_quota_for_key", return_value=40), patch(
            "worker._load_cached_json", return_value={}
        ):
            plan = plan_cycle_budget(["key_1"], sports, now, None)
        self.assertFalse(plan["skipped"])
        self.assertEqual(plan["sports"], ["NBA"])

    def test_sport_window_priority_matches_et_windows(self):
        # Tuesday 2026-01-06: 10:00 ET is the NBA opener window, 15:00 ET is
        # still inside the afternoon block (the live +EV log shows no real
        # lull there), and 17:15 ET is the injury-report window. 08:00 ET is
        # before the first window.
        self.assertEqual(
            sport_window_priority(
                "NBA", datetime(2026, 1, 6, 15, 0, tzinfo=timezone.utc)
            ),
            1.0,
        )
        self.assertEqual(
            sport_window_priority(
                "NBA", datetime(2026, 1, 6, 20, 0, tzinfo=timezone.utc)
            ),
            1.0,
        )
        self.assertEqual(
            sport_window_priority(
                "NBA", datetime(2026, 1, 6, 13, 0, tzinfo=timezone.utc)
            ),
            0.0,
        )
        self.assertEqual(
            sport_window_priority(
                "NBA", datetime(2026, 1, 6, 22, 15, tzinfo=timezone.utc)
            ),
            1.0,
        )

    def test_sport_window_priority_uses_nfl_day_override(self):
        # Sunday 11:30 ET is the inactive-list window; the same clock on a
        # Wednesday is not.
        self.assertEqual(
            sport_window_priority(
                "NFL", datetime(2026, 1, 11, 16, 30, tzinfo=timezone.utc)
            ),
            1.0,
        )
        self.assertEqual(
            sport_window_priority(
                "NFL", datetime(2026, 1, 7, 16, 30, tzinfo=timezone.utc)
            ),
            0.0,
        )
        # Thursday 16:00 ET is a prop-opener window.
        self.assertEqual(
            sport_window_priority(
                "NFL", datetime(2026, 1, 8, 21, 0, tzinfo=timezone.utc)
            ),
            1.0,
        )

    def test_sport_scan_priority_adds_imminent_game(self):
        # 08:00 ET is outside the static NBA block, but a 09:30 tip is inside
        # the slate's alert lead, so the widened window and proximity stack.
        now = datetime(2026, 1, 6, 13, 0, tzinfo=timezone.utc)  # 08:00 ET
        soon = [{"commence_time": "2026-01-06T14:30:00Z"}]
        later = [{"commence_time": "2026-01-06T23:00:00Z"}]
        self.assertEqual(sport_scan_priority("NBA", soon, now, 3.0), 2.0)
        self.assertEqual(sport_scan_priority("NBA", later, now, 3.0), 0.0)

    def test_sport_scan_priority_stacks_window_and_imminent_game(self):
        # 10:00 ET is the NBA opener window and a 12:00 ET tip is inside the
        # 3h lead, so the two signals stack to the 2.0 cap.
        now = datetime(2026, 1, 6, 15, 0, tzinfo=timezone.utc)  # 10:00 ET
        soon = [{"commence_time": "2026-01-06T17:00:00Z"}]  # 12:00 ET
        self.assertEqual(sport_scan_priority("NBA", soon, now, 3.0), 2.0)

    # ------------------------------------------------------------------
    # Dynamic polling tiers / surge mode
    # ------------------------------------------------------------------

    def test_poll_tier_crunch_within_90_minutes_of_kickoff(self):
        # 14:00 ET scan, 14:30 ET tip -> 30 min out: crunch, cooldown 0.
        now = datetime(2026, 1, 6, 19, 0, tzinfo=timezone.utc)
        events = [{"commence_time": "2026-01-06T19:30:00Z"}]
        self.assertEqual(poll_tier("NBA", events, now), "crunch")
        self.assertEqual(poll_cooldown_seconds("crunch"), 0.0)

    def test_poll_tier_uses_90_to_240_minute_pregame_boundary(self):
        # The 90-minute mark is crunch; anything past it is pregame until 240 min.
        now = datetime(2026, 1, 6, 19, 0, tzinfo=timezone.utc)
        self.assertEqual(
            poll_tier("NBA", [{"commence_time": "2026-01-06T20:30:00Z"}], now),
            "crunch",
        )
        self.assertEqual(
            poll_tier("NBA", [{"commence_time": "2026-01-06T20:31:00Z"}], now),
            "pregame",
        )
        self.assertEqual(poll_cooldown_seconds("pregame"), 360.0)

    def test_poll_tier_standard_between_4h_and_24h_before_kickoff(self):
        now = datetime(2026, 1, 6, 19, 0, tzinfo=timezone.utc)
        events = [{"commence_time": "2026-01-07T00:30:00Z"}]  # 330 min out (~5.5h)
        self.assertEqual(poll_tier("NBA", events, now), "standard")
        self.assertEqual(poll_cooldown_seconds("standard"), 900.0)

    def test_poll_tier_idle_beyond_scan_window(self):
        now = datetime(2026, 1, 6, 19, 0, tzinfo=timezone.utc)
        events = [{"commence_time": "2026-01-08T02:00:00Z"}]  # ~31h out, past the 24h scan
        self.assertEqual(poll_tier("NBA", events, now), "idle")

    def test_poll_tier_surge_overrides_countdown(self):
        now = datetime(2026, 1, 6, 19, 0, tzinfo=timezone.utc)
        events = [{"commence_time": "2026-01-06T19:30:00Z"}]
        self.assertEqual(poll_tier("NBA", events, now, surge_remaining=600.0), "surge")
        self.assertEqual(poll_cooldown_seconds("surge"), 0.0)

    def test_surge_remaining_seconds_counts_down_and_expires(self):
        now = datetime(2026, 1, 6, 19, 0, tzinfo=timezone.utc)
        self.assertEqual(surge_remaining_seconds(None, now), 0.0)
        self.assertEqual(surge_remaining_seconds(now.timestamp() - 60, now), 0.0)
        self.assertEqual(surge_remaining_seconds(now.timestamp() + 30, now), 30.0)

    def test_poll_state_roundtrip(self):
        path = os.path.join(self._tmp.name, "poll_state.json")
        save_poll_state(path, {"NBA": {"last_scanned_at": 1790000000.0, "surge_until": None}})
        state = load_poll_state(path)
        self.assertEqual(state.get("NBA", {}).get("last_scanned_at"), 1790000000.0)

    @staticmethod
    def _prop_quote(
        event_id,
        market,
        player,
        line,
        odds_american,
        sport="NBA",
        book="draftkings",
        side="Over",
    ):
        return {
            "sport": sport,
            "event_id": event_id,
            "market": market,
            "is_player_prop": True,
            "player_id": player,
            "player_name": f"{player} (LAL)",
            "point": line,
            "bookmaker_key": book,
            "selection": side,
            "odds_american": odds_american,
        }

    def test_surge_detection_counts_confirmed_multi_book_move(self):
        previous = [
            self._prop_quote("g1", "Player Points", "Jokic", 22.5, -110, book="draftkings"),
            self._prop_quote("g1", "Player Points", "Jokic", 22.5, -110, book="fanduel"),
            self._prop_quote("g1", "Player Points", "Murray", 20.5, -105, book="draftkings"),
        ]
        current = [
            self._prop_quote("g1", "Player Points", "Jokic", 22.5, -95, book="draftkings"),
            self._prop_quote("g1", "Player Points", "Jokic", 22.5, -95, book="fanduel"),
            self._prop_quote("g1", "Player Points", "Murray", 20.5, -105, book="draftkings"),
        ]
        moved = detect_surge_moved_props(current, previous)
        self.assertEqual(moved.get("NBA"), 1)

    def test_surge_detection_ignores_single_book_move(self):
        # One book repricing on its own is not consensus movement.
        previous = [self._prop_quote("g1", "Player Points", "Jokic", 22.5, -110, book="draftkings")]
        current = [self._prop_quote("g1", "Player Points", "Jokic", 22.5, -95, book="draftkings")]
        self.assertEqual(detect_surge_moved_props(current, previous), {})

    def test_surge_detection_ignores_unmoved_props(self):
        previous = [self._prop_quote("g1", "Player Points", "Jokic", 22.5, -110)]
        current = [self._prop_quote("g1", "Player Points", "Jokic", 22.5, -105)]
        self.assertEqual(detect_surge_moved_props(current, previous), {})

    def test_surge_detection_ignores_cross_book_price_differences(self):
        # Same two books, same prices, but the quote order flips between
        # cycles. Book-to-book comparison must see no movement.
        previous = [
            self._prop_quote("g1", "Player Points", "Jokic", 22.5, -110, book="draftkings"),
            self._prop_quote("g1", "Player Points", "Jokic", 22.5, -120, book="fanduel"),
        ]
        current = [
            self._prop_quote("g1", "Player Points", "Jokic", 22.5, -120, book="fanduel"),
            self._prop_quote("g1", "Player Points", "Jokic", 22.5, -110, book="draftkings"),
        ]
        self.assertEqual(detect_surge_moved_props(current, previous), {})

    def test_surge_detection_counts_confirmed_line_change(self):
        previous = [
            self._prop_quote("g1", "Player Points", "Jokic", 22.5, -110, book="draftkings"),
            self._prop_quote("g1", "Player Points", "Jokic", 22.5, -110, book="fanduel"),
        ]
        current = [
            self._prop_quote("g1", "Player Points", "Jokic", 23.5, -110, book="draftkings"),
            self._prop_quote("g1", "Player Points", "Jokic", 23.5, -110, book="fanduel"),
        ]
        self.assertEqual(detect_surge_moved_props(current, previous).get("NBA"), 1)

    def test_surge_detection_ignores_ladder_rungs(self):
        # Kalshi lists a ladder (0.5 and 1.5) all marked main. Comparing one
        # rung's price to another's must never read as movement, and Kalshi is
        # ignored for surge entirely.
        previous = [
            self._prop_quote("g1", "Player Points", "Jokic", 0.5, 194, book="kalshi"),
            self._prop_quote("g1", "Player Points", "Jokic", 1.5, 900, book="kalshi"),
            self._prop_quote("g1", "Player Points", "Jokic", 0.5, -223, book="kalshi", side="Under"),
            self._prop_quote("g1", "Player Points", "Jokic", 1.5, -1567, book="kalshi", side="Under"),
        ]
        current = [
            self._prop_quote("g1", "Player Points", "Jokic", 1.5, 900, book="kalshi"),
            self._prop_quote("g1", "Player Points", "Jokic", 0.5, 194, book="kalshi"),
            self._prop_quote("g1", "Player Points", "Jokic", 1.5, -1567, book="kalshi", side="Under"),
            self._prop_quote("g1", "Player Points", "Jokic", 0.5, -223, book="kalshi", side="Under"),
        ]
        self.assertEqual(detect_surge_moved_props(current, previous), {})

    def test_surge_detection_ignores_exchange_only_move(self):
        previous = [
            self._prop_quote("g1", "Player Assists", "McDavid", 0.5, -525, sport="NHL", book="novig"),
            self._prop_quote("g1", "Player Assists", "McDavid", 0.5, -500, sport="NHL", book="prophetx"),
        ]
        current = [
            self._prop_quote("g1", "Player Assists", "McDavid", 0.5, -456, sport="NHL", book="novig"),
            self._prop_quote("g1", "Player Assists", "McDavid", 0.5, -300, sport="NHL", book="prophetx"),
        ]
        self.assertEqual(detect_surge_moved_props(current, previous), {})

    def test_surge_detection_does_not_compare_over_to_under(self):
        # Over and Under share one prop identity. Prices are identical across
        # cycles; only the quote order flips, so a side-blind key would compare
        # Under's price to Over's and report a phantom move.
        previous = [
            self._prop_quote("g1", "Player Assists", "McDavid", 0.5, 200, book="betrivers", side="Over"),
            self._prop_quote("g1", "Player Assists", "McDavid", 0.5, -250, book="betrivers", side="Under"),
        ]
        current = [
            self._prop_quote("g1", "Player Assists", "McDavid", 0.5, -250, book="betrivers", side="Under"),
            self._prop_quote("g1", "Player Assists", "McDavid", 0.5, 200, book="betrivers", side="Over"),
        ]
        self.assertEqual(detect_surge_moved_props(current, previous), {})

    def test_surge_detection_counts_prop_once_across_books(self):
        previous = [
            self._prop_quote("g1", "Player Points", "Jokic", 22.5, -110, book="draftkings"),
            self._prop_quote("g1", "Player Points", "Jokic", 22.5, -110, book="fanduel"),
        ]
        current = [
            self._prop_quote("g1", "Player Points", "Jokic", 22.5, -95, book="draftkings"),
            self._prop_quote("g1", "Player Points", "Jokic", 22.5, -95, book="fanduel"),
        ]
        self.assertEqual(detect_surge_moved_props(current, previous).get("NBA"), 1)

    def test_plan_cycle_budget_respects_surge_priority_within_budget(self):
        now = datetime(2026, 1, 1, 6, 0, tzinfo=timezone.utc)  # 01:00 ET
        with patch("worker.remaining_quota_for_key", return_value=2), patch(
            "worker._load_cached_json", return_value={}
        ):
            plan = plan_cycle_budget(
                ["key_1"],
                ["NBA", "NHL"],
                now,
                None,
                sport_priority={"NBA": 2.0, "NHL": 1.0},
            )
        self.assertFalse(plan["skipped"])
        # 2 credits / 1.5 per call = 1 sport, still trimmed by the remaining
        # budget; the surge boost cannot bypass the daily quota.
        self.assertEqual(plan["sports"], ["NBA"])

    def test_sport_alert_lead_window_covers_first_and_last_kickoff(self):
        now = datetime(2026, 1, 6, 15, 0, tzinfo=timezone.utc)  # 10:00 ET
        events = [
            {"commence_time": "2026-01-06T23:00:00Z"},  # 18:00 ET
            {"commence_time": "2026-01-07T03:00:00Z"},  # 22:00 ET
        ]
        start, end = sport_alert_lead_window("NBA", events, now)
        self.assertEqual(start, datetime(2026, 1, 6, 20, 0, tzinfo=timezone.utc))
        self.assertEqual(end, datetime(2026, 1, 7, 2, 30, tzinfo=timezone.utc))

    def test_sport_window_priority_uses_alert_lead_past_the_clock_block(self):
        # 23:00 ET is past the static NBA block (ends 22:00), but a 01:00 ET
        # tip is inside its alert lead, so the dynamic window still boosts it.
        now = datetime(2026, 1, 7, 4, 0, tzinfo=timezone.utc)  # 23:00 ET
        events = [{"commence_time": "2026-01-07T06:00:00Z"}]  # 01:00 ET
        self.assertEqual(sport_window_priority("NBA", now, events), 1.0)

    def test_alert_window_label_distinguishes_openers_from_lineups(self):
        self.assertEqual(
            alert_window_label(
                "NBA", datetime(2026, 1, 6, 15, 0, tzinfo=timezone.utc)
            ),
            "opener",
        )
        self.assertEqual(
            alert_window_label(
                "NBA", datetime(2026, 1, 6, 22, 15, tzinfo=timezone.utc)
            ),
            "lineup/news",
        )
        self.assertEqual(
            alert_window_label(
                "NBA", datetime(2026, 1, 6, 13, 0, tzinfo=timezone.utc)
            ),
            "",
        )
        # A game inside the final 90 minutes is a lineup/news window even
        # outside the sport's clock window.
        self.assertEqual(
            alert_window_label(
                "NBA",
                datetime(2026, 1, 6, 13, 0, tzinfo=timezone.utc),
                kickoff_minutes=45,
            ),
            "lineup/news",
        )
        self.assertEqual(
            alert_window_label(
                "NBA",
                datetime(2026, 1, 6, 13, 0, tzinfo=timezone.utc),
                kickoff_minutes=180,
            ),
            "",
        )

    def test_alert_window_label_covers_late_kickoffs(self):
        # 20:00 ET is inside the widened NBA block, so a 22:00 tip is tagged
        # instead of being silently blank.
        self.assertEqual(
            alert_window_label(
                "NBA", datetime(2026, 1, 7, 1, 0, tzinfo=timezone.utc)
            ),
            "lineup/news",
        )

    def test_alert_window_label_uses_the_slate_alert_lead(self):
        # 23:00 ET is past the static block, but a 01:00 ET tip is inside its
        # alert lead, so the dynamic window tags the bet.
        now = datetime(2026, 1, 7, 4, 0, tzinfo=timezone.utc)  # 23:00 ET
        events = [{"commence_time": "2026-01-07T06:00:00Z"}]  # 01:00 ET
        self.assertEqual(
            alert_window_label("NBA", now, events=events), "lineup/news"
        )

    def test_plan_cycle_budget_keeps_window_sport_when_trimming(self):
        # 10:00 ET, only one sport's worth of credits: NBA is in its opener
        # window, so it must win the slot over the first-listed NHL.
        now = datetime(2026, 1, 6, 15, 0, tzinfo=timezone.utc)
        with patch("worker.remaining_quota_for_key", return_value=2), patch(
            "worker._load_cached_json", return_value={}
        ):
            plan = plan_cycle_budget(
                ["key_1"],
                ["NHL", "NBA"],
                now,
                None,
                sport_priority={"NHL": 0.0, "NBA": 1.0},
            )
        self.assertFalse(plan["skipped"])
        self.assertEqual(plan["sports"], ["NBA"])

    def test_weighted_cycles_favour_the_evening_over_the_lull(self):
        # The weighted total from the lull includes the high-value evening, so
        # it must exceed the weighted total measured once the evening starts.
        lull = datetime(2026, 1, 6, 20, 0, tzinfo=timezone.utc)  # 15:00 ET
        evening = datetime(2026, 1, 6, 23, 0, tzinfo=timezone.utc)  # 18:00 ET
        self.assertGreater(
            weighted_cycles_remaining(lull), weighted_cycles_remaining(evening)
        )

    def test_fetch_odds_with_fallback_success_on_first_key(self):
        with patch("worker.run_api") as mock_run_api:
            mock_run_api.return_value = {
                "quotes": [{"odds_decimal": 2.0}],
                "errors": [],
                "warnings": [],
                "quota": {"X-Daily-Remaining": "500"},
            }
            res, used_key = fetch_odds_with_fallback(["NBA"], ["key_1", "key_2"])
            self.assertEqual(used_key, "key_1")
            self.assertEqual(mock_run_api.call_count, 1)

    def test_fetch_odds_with_fallback_rollover_on_429(self):
        with patch("worker.run_api") as mock_run_api:
            # First key returns 429 quota error, second key succeeds
            mock_run_api.side_effect = [
                {
                    "quotes": [],
                    "errors": ["NBA: PropLine rate or daily quota limit reached (HTTP 429)."],
                    "warnings": [],
                    "quota": {"X-Daily-Remaining": "0"},
                },
                {
                    "quotes": [{"odds_decimal": 2.1}],
                    "errors": [],
                    "warnings": [],
                    "quota": {"X-Daily-Remaining": "995"},
                },
            ]
            res, used_key = fetch_odds_with_fallback(["NBA"], ["key_1", "key_2"])
            self.assertEqual(used_key, "key_2")
            self.assertEqual(mock_run_api.call_count, 2)
            self.assertEqual(len(res["quotes"]), 1)

    def test_fetch_odds_with_fallback_uses_key_with_a_few_credits_left(self):
        # The planner trimmed the sport list; a key with 14 left must still be
        # used instead of being benched and forcing a 429 on an empty backup.
        with patch("worker.remaining_quota_for_key", return_value=14), patch(
            "worker.run_api"
        ) as mock_run_api:
            mock_run_api.return_value = {
                "quotes": [{"odds_decimal": 2.0}],
                "errors": [],
                "warnings": [],
                "quota": {"X-Daily-Remaining": "12"},
            }
            res, used_key = fetch_odds_with_fallback(["NBA"], ["key_1", "key_2"])
        self.assertEqual(used_key, "key_1")
        self.assertEqual(mock_run_api.call_count, 1)
        self.assertEqual(len(res["quotes"]), 1)

    def test_fetch_odds_with_fallback_skips_empty_key_without_calling(self):
        with patch("worker.remaining_quota_for_key", return_value=0), patch(
            "worker.run_api"
        ) as mock_run_api:
            res, _used_key = fetch_odds_with_fallback(["NBA"], ["key_1"])
        self.assertEqual(mock_run_api.call_count, 0)
        self.assertIn("exhausted", res["errors"][0].lower())

    def test_max_retry_after_seconds_reads_the_largest_value(self):
        self.assertEqual(
            _max_retry_after_seconds(
                [
                    "NBA: PropLine rate or daily quota limit reached (HTTP 429). "
                    "Retry after 5596 seconds. No automatic retry was made.",
                    "NHL: PropLine rate or daily quota limit reached (HTTP 429). "
                    "Retry after 60 seconds. No automatic retry was made.",
                ]
            ),
            5596,
        )
        self.assertEqual(_max_retry_after_seconds(["no header"]), 0)

    def test_default_ev_floor_is_4_percent_with_no_upper_cap(self):
        self.assertEqual(DEFAULT_MIN_EV_THRESHOLD, 4.0)
        self.assertEqual(CONFIG.worker_min_ev_pct, 4.0)
        self.assertIsNone(DEFAULT_MAX_EV_THRESHOLD)
        self.assertIsNone(CONFIG.worker_max_ev_pct)

    def test_prop_floor_and_expanded_markets(self):
        self.assertEqual(CONFIG.prop_min_ev_pct, 6.0)
        self.assertEqual(CONFIG.prop_over_min_ev_premium_pct, 1.0)
        self.assertEqual(CONFIG.prop_verify_ev_pct, 12.0)
        nba = CONFIG.player_prop_markets_for_sport("basketball_nba")
        self.assertIn("player_threes", nba)
        self.assertIn("player_points_rebounds_assists", nba)
        nfl = CONFIG.player_prop_markets_for_sport("football_nfl")
        self.assertIn("player_pass_attempts", nfl)
        self.assertIn("player_pass_interceptions", nfl)
        self.assertIn("player_rush_reception_yds", nfl)
        ncaab = CONFIG.player_prop_markets_for_sport("basketball_ncaab")
        self.assertIn("player_threes", ncaab)
        nhl = CONFIG.player_prop_markets_for_sport("hockey_nhl")
        self.assertIn("player_shots_on_goal", nhl)
        self.assertIn("player_blocked_shots", nhl)
        self.assertIn("player_power_play_points", nhl)

    def test_worker_ev_settings_allow_uncapped_environment(self):
        with patch.dict(
            os.environ,
            {"WORKER_MIN_EV_PCT": "4.25", "WORKER_MAX_EV_PCT": "none"},
            clear=False,
        ):
            self.assertEqual(worker_ev_settings(), (4.25, None))

    def test_telegram_ev_alert_escapes_feed_text(self):
        opportunity = {
            "sport": "NBA",
            "matchup": "<b>Home</b> & Away",
            "market": "Moneyline",
            "selection": "Home <script>",
            "sportsbook": "Book & Co",
            "odds_american": 120,
            "odds_decimal": 2.2,
            "fair_probability": 0.5,
            "ev_pct": 10.0,
            "kelly_stake": 10.0,
        }
        message = format_telegram_alert(opportunity)
        self.assertIn("&lt;b&gt;Home&lt;/b&gt; &amp; Away", message)
        self.assertIn("Home &lt;script&gt;", message)
        self.assertIn("Book &amp; Co", message)
        self.assertNotIn("<script>", message)
        self.assertNotIn("<b>Home</b>", message)

    def test_apply_arbitrage_size_limits_enforces_the_per_leg_maximum(self):
        # Lopsided stakes exceed the $300 per-leg rule; the helper scales the
        # total down without applying any profit cap.
        arb = {
            "total_stake": 1000,
            "legs": [
                {
                    "selection": "Home",
                    "sportsbook": "DraftKings",
                    "odds_decimal": 2.5,
                    "stake": 625,
                    "payout": 1562.5,
                },
                {
                    "selection": "Away",
                    "sportsbook": "FanDuel",
                    "odds_decimal": 1.7,
                    "stake": 375,
                    "payout": 637.5,
                },
            ],
        }
        self.assertTrue(
            apply_arbitrage_size_limits(
                arb,
                max_leg_stake=300.0,
                rounding_step=1,
            )
        )
        self.assertLess(arb["total_stake"], 1000)
        self.assertTrue(arb["stake_reduced"])
        self.assertGreater(arb["profit"], 0)
        self.assertLessEqual(max(leg["stake"] for leg in arb["legs"]), 300)
        payouts = [leg["payout"] for leg in arb["legs"]]
        self.assertGreaterEqual(min(payouts), arb["total_stake"])
        self.assertEqual(
            round(min(payouts) - arb["total_stake"], 2), arb["profit"]
        )

    def test_atomic_json_write_leaves_no_temporary_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = os.path.join(tmpdir, "state.json")
            _atomic_write_json(path, {"ok": True})

            self.assertTrue(os.path.exists(path))
            self.assertFalse(os.path.exists(f"{path}.tmp"))
            with open(path, "r", encoding="utf-8") as handle:
                self.assertEqual(json.load(handle), {"ok": True})

    def test_refresh_game_results_stores_only_finals_and_caches(self):
        events = [
            {
                "id": "1",
                "sport_key": "basketball_ncaab",
                "home_team": "Home",
                "away_team": "Away",
                "home_score": 70,
                "away_score": 60,
            },
            {
                "id": "2",
                "sport_key": "basketball_ncaab",
                "home_team": "Home 2",
                "away_team": "Away 2",
                "home_score": None,
                "away_score": None,
            },
        ]
        with (
            patch("worker._load_cached_json", return_value=None),
            patch("worker.fetch_scores", side_effect=[events] + [[] for _ in range(6)]) as fetch,
            patch("worker.persist_game_results", return_value=1) as persist,
            patch("worker._save_cached_json") as cache,
            redirect_stdout(io.StringIO()),
        ):
            stored = refresh_game_results("test-key")

        self.assertEqual(stored, 1)
        self.assertGreaterEqual(fetch.call_count, 1)
        rows = persist.call_args[0][0]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["event_id"], "1")
        self.assertEqual(rows[0]["sport"], "NCAAB")
        self.assertEqual(rows[0]["source"], "propline_scores")
        cache.assert_called_once()

    def test_refresh_game_results_skips_work_when_cache_is_fresh(self):
        with (
            patch("worker._load_cached_json", return_value={"results": []}),
            patch("worker.fetch_scores") as fetch,
            patch("worker.persist_game_results") as persist,
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(refresh_game_results("test-key"), 0)
        fetch.assert_not_called()
        persist.assert_not_called()


if __name__ == "__main__":
    unittest.main()
