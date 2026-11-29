import json
import os
import tempfile
import unittest

import backtest
import database


class BacktestTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "bets.db")
        self._orig_db_path = database.DB_PATH
        database.DB_PATH = self.db_path
        database.init_db()

    def tearDown(self):
        database.DB_PATH = self._orig_db_path
        self._tmp.cleanup()

    def test_classify_market_separates_team_totals(self):
        self.assertEqual(
            backtest.classify_market("totals", "Total 26.5 (Jacksonville Jaguars team)"),
            "team_totals",
        )
        self.assertEqual(backtest.classify_market("totals", "Total 47.5"), "totals")
        self.assertEqual(backtest.classify_market("spreads", "Spread -3.5"), "spreads")
        self.assertEqual(backtest.classify_market("h2h", "Moneyline"), "h2h")

    def test_backtest_database_joins_ledger_clv_and_outcomes(self):
        database.log_scan(
            "scan-1",
            "2026-11-28T17:00:00Z",
            [
                {
                    "sport": "NBA",
                    "event_id": "evt-1",
                    "matchup": "Celtics vs Heat",
                    "kickoff": "2026-11-28T18:00:00Z",
                    "market": "Total 215.5",
                    "market_key": "totals",
                    "period": "",
                    "team": "",
                    "selection": "Over",
                    "sportsbook": "FanDuel",
                    "bookmaker_key": "fanduel",
                    "line": 215.5,
                    "odds_american": -105,
                    "odds_decimal": 1.9524,
                    "odds_decimal_net": 1.9524,
                    "fair_probability": 0.53,
                    "ev_pct": 3.48,
                    "executable_ev_pct": 3.48,
                    "pinnacle_overround": 1.03,
                }
            ],
            [],
        )
        database.log_alerts(
            [
                {
                    "ts_utc": "2026-11-28T17:01:00Z",
                    "et_band": "peak",
                    "kind": "ev",
                    "alert_key": "evt-1_Total 215.5_Over_215.5_FanDuel",
                    "sport": "NBA",
                    "event_id": "evt-1",
                    "market": "Total 215.5",
                    "market_key": "totals",
                    "selection": "Over",
                    "line": 215.5,
                    "bookmaker_key": "fanduel",
                    "sportsbook": "FanDuel",
                    "odds_american": -105,
                    "ev_pct": 3.48,
                    "executable_ev_pct": 3.48,
                    "minutes_to_kickoff": 59.0,
                }
            ]
        )
        database.record_game_results(
            [
                {
                    "sport": "NBA",
                    "event_id": "evt-1",
                    "home_team": "Celtics",
                    "away_team": "Heat",
                    "home_score": 112,
                    "away_score": 108,
                    "completed": True,
                }
            ]
        )
        report = backtest.backtest_database(self.db_path)
        overall = report["alerts"]["overall"]
        self.assertEqual(overall["count"], 1)
        self.assertEqual(overall["record"], "1-0-0")
        self.assertGreater(overall["roi_pct"], 90.0)
        self.assertIn("totals", report["alerts"]["market_type"])
        self.assertIn("30-60m", report["alerts"]["kickoff_bucket"])

    def test_summarize_alert_history_json(self):
        hist_path = os.path.join(self._tmp.name, "alert_history.json")
        with open(hist_path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "1_Total 20.5 (Team A team)_Over_20.5_ProphetX": {"ev": 4.0, "timestamp": 1},
                    "arb_1_Moneyline_A_FD-B_DK": {"roi": 2.0, "timestamp": 1},
                },
                handle,
            )
        summary = backtest.summarize_alert_history_json(hist_path)
        self.assertEqual(summary["ev_count"], 1)
        self.assertEqual(summary["arb_count"], 1)
        self.assertIn("team_totals", summary["summary"]["market_type"])


if __name__ == "__main__":
    unittest.main()
