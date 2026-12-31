import os
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

import requests

from propline_api import (
    APPROVED_BOOKMAKERS,
    EASTERN,
    LINEUP_SPORTS,
    PROP_BOOKMAKER_NAMES,
    _event_is_in_mode,
    american_to_decimal,
    benched_player_names,
    fetch_lineups,
    fetch_scores,
    get_rotating_api_keys,
    load_api_key_pair,
    load_quota_state,
    parse_odds_payload,
    record_quota,
    remaining_quota_for_key,
    run_api,
    select_api_keys,
    sport_markets,
)
from scanner_config import CONFIG


class PropLineApiTests(unittest.TestCase):
    def test_north_carolina_bookmaker_allowlist_is_exact(self):
        self.assertEqual(
            APPROVED_BOOKMAKERS,
            {
                "draftkings": "DraftKings",
                "fanduel": "FanDuel",
                "betmgm": "BetMGM",
                "fanatics": "Fanatics",
                "thescorebet": "theScore Bet",
                "novig": "Novig",
                "prophetx": "ProphetX",
            },
        )

    def test_prop_alert_books_match_the_nc_legal_allowlist(self):
        from scanner_config import CONFIG

        self.assertEqual(
            {name.casefold() for name in CONFIG.prop_alert_bookmakers},
            set(APPROVED_BOOKMAKERS),
        )
        self.assertTrue(
            all(
                name.casefold() in dict(CONFIG.prop_book_weights)
                for name in CONFIG.prop_alert_bookmakers
            )
        )

    def test_added_prop_only_books_are_parsed_and_weighted(self):
        from scanner_config import CONFIG

        added = (
            "stoiximan",
            "elabet",
            "sportzino",
            "superbet_ro",
            "hardrock",
            "tonybet",
            "rebet",
            "polymarket_us",
        )
        self.assertTrue(set(added).issubset(set(PROP_BOOKMAKER_NAMES)))
        weights = dict(CONFIG.prop_book_weights)
        for key in added:
            self.assertIn(key, weights)
            self.assertGreater(weights[key], 0.0)
            # Prop-only feeds are never alert targets.
            self.assertNotIn(key, CONFIG.prop_alert_bookmakers)
        # Weights follow the accuracy-derived tiers in scanner_config
        # (90-day PropLine skill_bp, 2026-12-31): Polymarket US is Tier A,
        # Elabet/Hard Rock Tier B, Sportzino/Tonybet/ReBet/Superbet RO
        # Tier C, and Stoiximan Tier D.
        expected_weights = {
            "polymarket_us": 1.50,
            "elabet": 1.25,
            "hardrock": 1.25,
            "sportzino": 1.00,
            "tonybet": 1.00,
            "rebet": 1.00,
            "superbet_ro": 1.00,
            "stoiximan": 0.75,
        }
        for key, expected in expected_weights.items():
            self.assertEqual(weights[key], expected)
        # The NC alert book set is unchanged.
        self.assertEqual(
            set(CONFIG.prop_alert_bookmakers),
            set(APPROVED_BOOKMAKERS),
        )

    def test_american_prices_and_invalid_values(self):
        self.assertAlmostEqual(american_to_decimal(-110), 1.9090909)
        self.assertEqual(american_to_decimal(150), 2.5)
        self.assertIsNone(american_to_decimal(0))
        self.assertIsNone(american_to_decimal("110"))

    def test_benched_player_names_detects_bench_and_inactive(self):
        games = [
            {
                "teams": [
                    {
                        "players": [
                            {"player_name": "Starter One", "role": "starter", "status": "confirmed"},
                            {"player_name": "Bench One", "role": "bench", "status": "expected"},
                            {"player_name": "Out One", "role": "active", "status": "inactive"},
                            {
                                "player_name": "Swing One",
                                "role": "bench",
                                "status": "expected",
                            },
                        ]
                    }
                ]
            },
            {
                "teams": [
                    {
                        "players": [
                            # Conflicting listing: a starter entry anywhere
                            # means the player is not benched.
                            {"player_name": "Swing One", "role": "starter", "status": "expected"},
                        ]
                    }
                ]
            },
        ]
        names = benched_player_names(games)
        self.assertEqual(names, {"bench one", "out one"})
        self.assertEqual(benched_player_names([]), set())
        self.assertEqual(benched_player_names(None), set())

    def test_fetch_lineups_parses_games_and_degrades_on_failure(self):
        self.assertEqual(LINEUP_SPORTS, frozenset({"NBA", "NFL", "NHL"}))
        self.assertEqual(fetch_lineups("NCAAB", "test-key"), [])
        self.assertEqual(fetch_lineups("NBA", ""), [])

        session = Mock()
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"games": [{"event_id": "g1", "teams": []}]}
        session.get.return_value = response
        with patch("propline_api.requests.Session", return_value=session):
            games = fetch_lineups("NBA", "test-key")
        self.assertEqual(games, [{"event_id": "g1", "teams": []}])

        failing = Mock()
        failing.get.side_effect = requests.exceptions.ConnectionError("down")
        with patch("propline_api.requests.Session", return_value=failing):
            self.assertEqual(fetch_lineups("NBA", "test-key"), [])

    def test_alternate_lines_and_unconfigured_props_are_dropped(self):
        events = [
            {
                "id": "event-lines",
                "home_team": "Home",
                "away_team": "Away",
                "bookmakers": [
                    {
                        "key": "draftkings",
                        "markets": [
                            {
                                "key": "totals",
                                "line_type": "main",
                                "outcomes": [
                                    {"name": "Over", "price": -110, "point": 44.5},
                                    {"name": "Under", "price": -110, "point": 44.5},
                                ],
                            },
                            {
                                "key": "totals",
                                "line_type": "alternate",
                                "outcomes": [
                                    {"name": "Over", "price": -105, "point": 52.5},
                                    {"name": "Under", "price": -115, "point": 52.5},
                                ],
                            },
                            {
                                "key": "player_turnovers",
                                "line_type": "main",
                                "outcomes": [
                                    {"name": "Over", "price": -110, "point": 2.5},
                                    {"name": "Under", "price": -110, "point": 2.5},
                                ],
                            },
                        ],
                    }
                ],
            }
        ]

        quotes = parse_odds_payload(events, "NBA")

        self.assertEqual({quote["point"] for quote in quotes}, {44.5})
        self.assertFalse(any(quote["is_player_prop"] for quote in quotes))

    def test_goalie_saves_is_parsed_as_a_two_sided_player_prop(self):
        # ``goalie_saves`` is a player prop whose feed key does not use the
        # ``player_`` prefix; it must still parse as a prop so the consensus
        # engine can evaluate it.
        events = [
            {
                "id": "event-goalie",
                "home_team": "Home",
                "away_team": "Away",
                "bookmakers": [
                    {
                        "key": "draftkings",
                        "markets": [
                            {
                                "key": "goalie_saves",
                                "line_type": "main",
                                "outcomes": [
                                    {
                                        "name": "Over",
                                        "description": "Igor Shesterkin",
                                        "price": -115,
                                        "point": 24.5,
                                    },
                                    {
                                        "name": "Under",
                                        "description": "Igor Shesterkin",
                                        "price": -105,
                                        "point": 24.5,
                                    },
                                ],
                            }
                        ],
                    }
                ],
            }
        ]

        quotes = parse_odds_payload(events, "NHL")

        self.assertEqual(len(quotes), 2)
        self.assertTrue(all(quote["is_player_prop"] for quote in quotes))
        self.assertEqual(
            {quote["player_name"] for quote in quotes}, {"Igor Shesterkin"}
        )
        self.assertEqual({quote["market"] for quote in quotes}, {"Goalie Saves"})

    def test_approved_bookmaker_quotes_keep_reported_liquidity(self):
        events = [
            {
                "id": "event-draftkings",
                "home_team": "Home",
                "away_team": "Away",
                "bookmakers": [
                    {
                        "key": "draftkings",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {
                                        "name": "Home",
                                        "side": "home",
                                        "price": 125,
                                        "liquidity": 40.5,
                                        "liquidity_updated_at": "2026-11-13T10:00:00Z",
                                    }
                                ],
                            }
                        ],
                    }
                ],
            }
        ]

        quotes = parse_odds_payload(events, "NFL")

        self.assertEqual(len(quotes), 1)
        self.assertEqual(quotes[0]["sportsbook"], "DraftKings")
        self.assertEqual(quotes[0]["selection"], "Home")
        self.assertEqual(quotes[0]["odds_american"], 125)
        self.assertEqual(quotes[0]["price_format"], "american")
        self.assertEqual(quotes[0]["odds_decimal"], 2.25)
        self.assertEqual(quotes[0]["liquidity"], 40.5)
        self.assertEqual(
            quotes[0]["liquidity_updated_at"], "2026-11-13T10:00:00Z"
        )
        # Books without a fee do not report a post-fee price.
        self.assertIsNone(quotes[0]["odds_decimal_net"])
        self.assertIsNone(quotes[0]["odds_american_net"])
        self.assertIsNone(quotes[0]["fee_rule"])

    def test_parser_keeps_post_fee_price_and_fee_rule(self):
        fee_rule = "0.03 x price x (1 - price) (pregame)"
        events = [
            {
                "id": "event-novig",
                "home_team": "Home",
                "away_team": "Away",
                "bookmakers": [
                    {
                        "key": "novig",
                        "fee_rule": fee_rule,
                        "markets": [
                            {
                                "key": "totals",
                                "line_type": "main",
                                "outcomes": [
                                    {
                                        "name": "Over",
                                        "price": 178,
                                        "price_after_fees": 166,
                                        "point": 44.5,
                                    },
                                    {
                                        "name": "Under",
                                        "price": -220,
                                        "price_after_fees": -232,
                                        "point": 44.5,
                                    },
                                ],
                            }
                        ],
                    }
                ],
            }
        ]

        quotes = parse_odds_payload(events, "NBA")
        over = next(quote for quote in quotes if quote["selection"] == "Over")

        # The quoted price is unchanged; the net price sits alongside it.
        self.assertEqual(over["odds_american"], 178)
        self.assertAlmostEqual(over["odds_decimal"], 2.78)
        self.assertEqual(over["odds_american_net"], 166)
        self.assertAlmostEqual(over["odds_decimal_net"], 2.66)
        self.assertEqual(over["fee_rule"], fee_rule)

    def test_parser_drops_suspended_markets_and_pregame_only_books(self):
        events = [
            {
                "id": "event-susp",
                "home_team": "Home",
                "away_team": "Away",
                "bookmakers": [
                    {
                        "key": "draftkings",
                        "markets": [
                            {
                                "key": "spreads",
                                "line_type": "main",
                                "last_update": "2026-11-23T18:00:00Z",
                                "suspended_at": "2026-11-23T18:00:00Z",
                                "outcomes": [
                                    {
                                        "name": "Home",
                                        "side": "home",
                                        "price": -110,
                                        "point": -2.5,
                                    },
                                    {
                                        "name": "Away",
                                        "side": "away",
                                        "price": -110,
                                        "point": 2.5,
                                    },
                                ],
                            },
                            {
                                "key": "h2h",
                                "line_type": "main",
                                "suspended_at": None,
                                "outcomes": [
                                    {"name": "Home", "side": "home", "price": -120},
                                    {"name": "Away", "side": "away", "price": 100},
                                ],
                            },
                        ],
                    },
                    {
                        "key": "fanduel",
                        "pregame_only": True,
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Home", "side": "home", "price": -115},
                                    {"name": "Away", "side": "away", "price": -105},
                                ],
                            }
                        ],
                    },
                    {
                        "key": "betmgm",
                        "pregame_only": False,
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Home", "side": "home", "price": -125},
                                    {"name": "Away", "side": "away", "price": 105},
                                ],
                            }
                        ],
                    },
                ],
            }
        ]

        quotes = parse_odds_payload(events, "NFL")

        self.assertEqual(
            {quote["sportsbook"] for quote in quotes}, {"DraftKings", "BetMGM"}
        )
        self.assertEqual({quote["market_key"] for quote in quotes}, {"h2h"})

    def test_schedule_filter_uses_current_eastern_time(self):
        now = datetime(2026, 11, 13, 16, 18, tzinfo=EASTERN)
        past_same_day = {
            "commence_time": "2026-11-13T21:17:00Z",
            "live": False,
        }
        future_same_day = {
            "commence_time": "2026-11-13T21:19:00Z",
            "live": False,
        }
        future_next_day = {
            "commence_time": "2026-11-14T15:00:00Z",
            "live": False,
        }

        self.assertFalse(_event_is_in_mode(past_same_day, "upcoming", now))
        self.assertTrue(_event_is_in_mode(future_same_day, "upcoming", now))
        self.assertTrue(_event_is_in_mode(future_next_day, "upcoming", now))
        self.assertFalse(_event_is_in_mode(future_same_day, "live", now))
        self.assertTrue(
            _event_is_in_mode(
                {"commence_time": "2026-11-13T20:00:00Z", "live": True},
                "live",
                now,
            )
        )
        self.assertFalse(
            _event_is_in_mode(
                {
                    "commence_time": "2026-11-13T20:00:00Z",
                    "live": True,
                    "completed": True,
                },
                "live",
                now,
            )
        )

    def test_parser_keeps_alternate_lines_separate(self):
        events = [
            {
                "id": "event-1",
                "home_team": "Home",
                "away_team": "Away",
                "bookmakers": [
                    {
                        "key": "draftkings",
                        "title": "DraftKings",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Home", "side": "home", "price": -110},
                                    {"name": "Away", "side": "away", "price": 100},
                                ],
                            },
                            {
                                "key": "totals",
                                "outcomes": [
                                    {"name": "Over", "price": -110, "point": 44.5},
                                    {"name": "Under", "price": -110, "point": 44.5},
                                ],
                            },
                        ],
                    }
                ],
            }
        ]

        quotes = parse_odds_payload(events, "NFL")

        self.assertEqual(len(quotes), 4)
        self.assertEqual(quotes[0]["market_key"], "h2h")
        self.assertEqual(quotes[2]["market_key"], "totals:44.5")
        self.assertEqual(quotes[2]["expected_outcomes"], ["Over", "Under"])
        self.assertAlmostEqual(quotes[0]["odds_decimal"], 1.9090909)

    def test_parser_keeps_signed_spread_sides_for_the_same_team(self):
        # A book can list both Home +4.5 and Home -4.5 as alternate lines. They
        # are different wagers and must not collapse into one quote during
        # deduplication, or the surviving side can pair with the wrong number.
        events = [
            {
                "id": "event-signed-spread",
                "home_team": "Home",
                "away_team": "Away",
                "bookmakers": [
                    {
                        "key": "draftkings",
                        "markets": [
                            {
                                "key": "spreads",
                                "outcomes": [
                                    {
                                        "name": "Home",
                                        "side": "home",
                                        "price": -110,
                                        "point": 4.5,
                                    },
                                    {
                                        "name": "Away",
                                        "side": "away",
                                        "price": -110,
                                        "point": -4.5,
                                    },
                                    {
                                        "name": "Home",
                                        "side": "home",
                                        "price": 320,
                                        "point": -4.5,
                                    },
                                ],
                            }
                        ],
                    }
                ],
            }
        ]

        quotes = parse_odds_payload(events, "NFL")

        self.assertEqual(len(quotes), 3)
        home_points = sorted(
            float(item["point"])
            for item in quotes
            if item["selection"] == "Home"
        )
        self.assertEqual(home_points, [-4.5, 4.5])
        self.assertTrue(
            all(item["market_key"] == "spreads:4.5" for item in quotes)
        )

    def test_parser_keeps_game_and_team_totals_separate(self):
        events = [
            {
                "id": "event-totals",
                "home_team": "Home",
                "away_team": "Away",
                "bookmakers": [
                    {
                        "key": "draftkings",
                        "markets": [
                            {
                                "key": "totals",
                                "outcomes": [
                                    {"name": side, "price": -110, "point": 110.5}
                                    for side in ("Over", "Under")
                                ],
                            },
                            {
                                "key": "totals",
                                "team": "Home",
                                "outcomes": [
                                    {"name": side, "price": price, "point": 110.5}
                                    for side, price in (("Over", -200), ("Under", 170))
                                ],
                            },
                            {
                                "key": "totals",
                                "team": "Away",
                                "outcomes": [
                                    {"name": side, "price": price, "point": 110.5}
                                    for side, price in (("Over", 150), ("Under", -170))
                                ],
                            },
                        ],
                    }
                ],
            }
        ]
        quotes = parse_odds_payload(events, "NBA")

        totals = {quote["market_key"]: quote for quote in quotes}
        self.assertEqual(
            set(totals),
            {"totals:110.5", "totals:110.5:team:home", "totals:110.5:team:away"},
        )
        self.assertEqual(
            totals["totals:110.5:team:home"]["market"], "Total 110.5 (Home team)"
        )
        self.assertEqual(
            totals["totals:110.5:team:away"]["market"], "Total 110.5 (Away team)"
        )

    def test_parser_uses_freshest_duplicate_market_row(self):
        events = [
            {
                "id": "event-freshness",
                "home_team": "Home",
                "away_team": "Away",
                "bookmakers": [
                    {
                        "key": "draftkings",
                        "markets": [
                            {
                                "key": "spreads",
                                "last_update": "2026-11-13T10:00:00Z",
                                "outcomes": [
                                    {
                                        "name": "Home",
                                        "side": "home",
                                        "price": 3300,
                                        "point": -3.5,
                                        "last_seen_at": "2026-11-13T10:00:00Z",
                                    },
                                    {
                                        "name": "Away",
                                        "side": "away",
                                        "price": 3300,
                                        "point": 3.5,
                                        "last_seen_at": "2026-11-13T10:00:00Z",
                                    },
                                ],
                            },
                            {
                                "key": "spreads",
                                "last_update": "2026-11-13T10:05:00Z",
                                "outcomes": [
                                    {
                                        "name": "Home",
                                        "side": "home",
                                        "price": -110,
                                        "point": -3.5,
                                        "last_seen_at": "2026-11-13T10:05:00Z",
                                    },
                                    {
                                        "name": "Away",
                                        "side": "away",
                                        "price": -110,
                                        "point": 3.5,
                                        "last_seen_at": "2026-11-13T10:05:00Z",
                                    },
                                ],
                            },
                        ],
                    }
                ],
            }
        ]

        quotes = parse_odds_payload(events, "NBA")

        self.assertEqual(len(quotes), 2)
        self.assertTrue(all(quote["odds_decimal"] < 2 for quote in quotes))
        self.assertTrue(
            all(quote["last_update"] == "2026-11-13T10:05:00Z" for quote in quotes)
        )

    def test_parser_drops_outcome_missing_from_latest_market_delivery(self):
        events = [
            {
                "id": "event-withdrawn",
                "home_team": "Home",
                "away_team": "Away",
                "bookmakers": [
                    {
                        "key": "draftkings",
                        "markets": [
                            {
                                "key": "h2h",
                                "last_update": "2026-11-13T10:05:00Z",
                                "outcomes": [
                                    {
                                        "name": "Home",
                                        "side": "home",
                                        "price": 110,
                                        "last_seen_at": "2026-11-13T10:00:00Z",
                                    },
                                    {
                                        "name": "Away",
                                        "side": "away",
                                        "price": -120,
                                        "last_seen_at": "2026-11-13T10:05:00Z",
                                    },
                                ],
                            }
                        ],
                    }
                ],
            }
        ]

        quotes = parse_odds_payload(events, "NBA")

        self.assertEqual([quote["selection"] for quote in quotes], ["Away"])

    def test_parser_keeps_only_approved_books_and_uses_team_side(self):
        events = [
            {
                "id": "event-2",
                "home_team": "Home",
                "away_team": "Away",
                "bookmakers": [
                    {
                        "key": "draftkings",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Home alias", "side": "home", "price": 120},
                                    {"name": "Away alias", "side": "away", "price": -130},
                                ],
                            }
                        ],
                    },
                    {
                        "key": "bovada",
                        "title": "Bovada",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Home", "price": 120},
                                    {"name": "Away", "price": -130},
                                ],
                            }
                        ],
                    },
                    {
                        "key": "betrivers",
                        "title": "BetRivers",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Home", "price": 120},
                                    {"name": "Away", "price": -130},
                                ],
                            }
                        ],
                    },
                    {
                        "key": "thescorebet",
                        "title": "theScore Bet",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Home", "price": 120},
                                    {"name": "Away", "price": -130},
                                ],
                            }
                        ],
                    },
                    {
                        "key": "novig",
                        "title": "Novig",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Home", "price": 120},
                                    {"name": "Away", "price": -130},
                                ],
                            }
                        ],
                    },
                    {
                        "key": "prophetx",
                        "title": "ProphetX",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Home", "price": 120},
                                    {"name": "Away", "price": -130},
                                ],
                            }
                        ],
                    },
                    {
                        "key": "unapproved_provider",
                        "title": "Unapproved Provider",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Home", "price": 120},
                                    {"name": "Away", "price": -130},
                                ],
                            }
                        ],
                    },
                ],
            }
        ]
        for bookmaker_key, title in (
            ("fanduel", "FanDuel"),
            ("betmgm", "BetMGM"),
            ("fanatics", "Fanatics"),
        ):
            events[0]["bookmakers"].append(
                {
                    "key": bookmaker_key,
                    "title": title,
                    "markets": [
                        {
                            "key": "h2h",
                            "outcomes": [
                                {"name": "Home", "price": 120},
                                {"name": "Away", "price": -130},
                            ],
                        }
                    ],
                }
            )

        quotes = parse_odds_payload(events, "NBA")

        self.assertEqual(APPROVED_BOOKMAKERS["draftkings"], "DraftKings")
        self.assertEqual(
            {quote["sportsbook"] for quote in quotes},
            {
                "DraftKings",
                "FanDuel",
                "BetMGM",
                "Fanatics",
                "theScore Bet",
                "Novig",
                "ProphetX",
            },
        )
        self.assertEqual({quote["selection"] for quote in quotes}, {"Home", "Away"})

    def test_prop_only_books_are_parsed_for_props_but_not_mainlines(self):
        def prop_market(outcomes):
            return {
                "key": "player_pass_yds",
                "line_type": "main",
                "outcomes": outcomes,
            }

        events = [
            {
                "id": "event-prop-books",
                "home_team": "Home",
                "away_team": "Away",
                "bookmakers": [
                    {
                        "key": "kalshi",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Home", "price": 120},
                                    {"name": "Away", "price": -130},
                                ],
                            },
                            prop_market(
                                [
                                    {
                                        "name": "Over",
                                        "description": "QB One",
                                        "player_id": "p1",
                                        "price": -110,
                                        "point": 250.5,
                                    },
                                    {
                                        "name": "Under",
                                        "description": "QB One",
                                        "player_id": "p1",
                                        "price": -110,
                                        "point": 250.5,
                                    },
                                ]
                            ),
                        ],
                    },
                    {
                        "key": "underdog",
                        "markets": [
                            prop_market(
                                [
                                    {
                                        "name": "Over",
                                        "description": "QB One",
                                        "player_id": "p1",
                                        "price": 120,
                                        "point": 250.5,
                                        "payout_multiplier": 1.0,
                                    },
                                    {
                                        "name": "Under",
                                        "description": "QB One",
                                        "player_id": "p1",
                                        "price": -150,
                                        "point": 250.5,
                                        "payout_multiplier": 1.0,
                                    },
                                ]
                            ),
                        ],
                    },
                ],
            }
        ]

        quotes = parse_odds_payload(events, "NFL")

        self.assertEqual({quote["bookmaker_key"] for quote in quotes}, {"kalshi", "underdog"})
        # Kalshi's mainline row is parsed only as a sharp-blend reference
        # input: it is tagged reference_only and must never become a
        # bettable mainline quote (scanner-side candidate/arb gates enforce
        # that; the parser only tags it).
        kalshi_mainlines = [
            quote
            for quote in quotes
            if quote["bookmaker_key"] == "kalshi" and not quote["is_player_prop"]
        ]
        self.assertTrue(kalshi_mainlines)
        self.assertTrue(
            all(quote.get("reference_only") for quote in kalshi_mainlines)
        )
        displays = {quote["bookmaker_key"]: quote["sportsbook"] for quote in quotes}
        self.assertEqual(displays["kalshi"], "Kalshi")
        self.assertEqual(displays["underdog"], "Underdog")
        underdog = [
            quote for quote in quotes if quote["bookmaker_key"] == "underdog"
        ]
        self.assertTrue(underdog)
        self.assertTrue(
            all(quote["payout_multiplier"] == 1.0 for quote in underdog)
        )

    def test_added_prop_only_book_elabet_parses_prop_quotes_only(self):
        def prop_market(outcomes):
            return {
                "key": "player_pass_yds",
                "line_type": "main",
                "outcomes": outcomes,
            }

        events = [
            {
                "id": "event-elabet-prop",
                "home_team": "Home",
                "away_team": "Away",
                "bookmakers": [
                    {
                        "key": "elabet",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Home", "price": 120},
                                    {"name": "Away", "price": -130},
                                ],
                            },
                            prop_market(
                                [
                                    {
                                        "name": "Over",
                                        "description": "QB One",
                                        "player_id": "p1",
                                        "price": -110,
                                        "point": 250.5,
                                    },
                                    {
                                        "name": "Under",
                                        "description": "QB One",
                                        "player_id": "p1",
                                        "price": -110,
                                        "point": 250.5,
                                    },
                                ]
                            ),
                        ],
                    },
                ],
            }
        ]

        quotes = parse_odds_payload(events, "NFL")

        self.assertEqual({quote["bookmaker_key"] for quote in quotes}, {"elabet"})
        self.assertFalse(
            any(not quote["is_player_prop"] for quote in quotes)
        )
        self.assertEqual(
            {quote["sportsbook"] for quote in quotes}, {"Elabet"}
        )

    def test_parser_prefers_reported_price_decimal(self):
        events = [
            {
                "id": "event-price-decimal",
                "home_team": "Home",
                "away_team": "Away",
                "bookmakers": [
                    {
                        "key": "prophetx",
                        "markets": [
                            {
                                "key": "player_points",
                                "line_type": "main",
                                "outcomes": [
                                    {
                                        "name": "Over",
                                        "description": "Player One",
                                        "player_id": "p1",
                                        "price": 144,
                                        "price_decimal": 2.439024,
                                        "point": 5.5,
                                    },
                                    {
                                        "name": "Under",
                                        "description": "Player One",
                                        "player_id": "p1",
                                        "price": -151,
                                        "point": 5.5,
                                    },
                                ],
                            },
                        ],
                    },
                ],
            }
        ]

        quotes = parse_odds_payload(events, "NBA")

        over = [quote for quote in quotes if quote["selection"] == "Over"]
        self.assertEqual(len(over), 1)
        self.assertAlmostEqual(over[0]["odds_decimal"], 2.439024, places=6)
        self.assertEqual(over[0]["odds_american"], 144)
        under = [quote for quote in quotes if quote["selection"] == "Under"]
        self.assertEqual(len(under), 1)
        # Without a reported decimal the parser falls back to the
        # American-to-decimal conversion.
        self.assertAlmostEqual(under[0]["odds_decimal"], 1 + 100 / 151, places=6)

    def test_parser_includes_pinnacle_without_mixing_three_way_books(self):
        events = [
            {
                "id": "event-pinnacle",
                "home_team": "Home",
                "away_team": "Away",
                "commence_time": "2026-11-14T15:00:00Z",
                "bookmakers": [
                    {
                        "key": "pinnacle",
                        "title": "Pinnacle",
                        "markets": [
                            {
                                "key": "h2h",
                                "last_update": "2026-11-13T10:00:00Z",
                                "outcomes": [
                                    {"name": "Home", "price": -110},
                                    {"name": "Away", "price": -110},
                                ],
                            }
                        ],
                    },
                    {
                        "key": "draftkings",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Home", "price": 140},
                                    {"name": "Away", "price": 130},
                                    {"name": "Draw", "price": 220},
                                ],
                            }
                        ],
                    },
                ],
            }
        ]

        quotes = parse_odds_payload(events, "Soccer")
        pinnacle_quotes = [
            item for item in quotes if item["bookmaker_key"] == "pinnacle"
        ]
        draftkings_quotes = [
            item for item in quotes if item["bookmaker_key"] == "draftkings"
        ]

        self.assertEqual(len(pinnacle_quotes), 2)
        self.assertTrue(
            all(item["expected_outcomes"] == ["Home", "Away"] for item in pinnacle_quotes)
        )
        self.assertTrue(
            all("Draw" in item["expected_outcomes"] for item in draftkings_quotes)
        )
        self.assertEqual({item["odds_american"] for item in pinnacle_quotes}, {-110})

    def test_bulk_scan_uses_one_request_for_selected_sport(self):
        response = Mock()
        response.status_code = 200
        response.headers = {
            "X-Daily-Remaining": "997",
            "X-Daily-Limit": "1000",
        }
        response.json.return_value = [
            {
                "id": "live-game",
                "home_team": "Home",
                "away_team": "Away",
                "live": True,
                "bookmakers": [
                    {
                        "key": "draftkings",
                        "title": "DraftKings",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Home", "price": 120},
                                    {"name": "Away", "price": -130},
                                ],
                            }
                        ],
                    }
                ],
            }
        ]

        session = Mock()
        session.get.return_value = response
        with patch("propline_api.requests.Session", return_value=session):
            result = run_api(["NBA"], "live", "test-key")

        self.assertEqual(result["request_count"], 1)
        self.assertEqual(result["quota"]["X-Daily-Remaining"], "997")
        self.assertEqual(len(result["quotes"]), 2)
        session.get.assert_called_once()
        self.assertEqual(
            session.get.call_args.kwargs["params"],
            {
                "markets": (
                    "h2h,spreads,totals,"
                    "player_points,player_rebounds,player_assists,"
                    "player_threes,player_points_rebounds_assists,"
                    "player_points_assists,player_points_rebounds,"
                    "player_rebounds_assists,player_steals,player_blocks,"
                    "player_blocks_steals"
                ),
                "bookmakers": ",".join(
                    [
                        *APPROVED_BOOKMAKERS,
                        "pinnacle",
                        *PROP_BOOKMAKER_NAMES,
                    ]
                ),
                "max_age": 60,
                "includeFees": "true",
            },
        )
        self.assertEqual(
            session.get.call_args.kwargs["headers"], {"X-API-Key": "test-key"}
        )
        session.close.assert_called_once()

    def test_transient_tls_handshake_gets_two_retries(self):
        response = Mock()
        response.status_code = 200
        response.headers = {}
        response.json.return_value = []
        initial_session = Mock()
        initial_session.get.side_effect = requests.exceptions.SSLError(
            "transient TLS failure"
        )
        retry_session = Mock()
        retry_session.get.side_effect = requests.exceptions.SSLError(
            "second transient TLS failure"
        )
        final_session = Mock()
        final_session.get.return_value = response

        with (
            patch(
                "propline_api.requests.Session",
                side_effect=[initial_session, retry_session, final_session],
            ) as make_session,
            patch("propline_api.time.sleep") as sleep,
        ):
            result = run_api(["NBA"], "live", "test-key")

        self.assertEqual(result["errors"], [])
        self.assertEqual(result["request_count"], 1)
        self.assertEqual(make_session.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        initial_session.close.assert_called_once()
        retry_session.close.assert_called_once()
        retry_session.get.assert_called_once()
        final_session.get.assert_called_once()
        final_session.close.assert_called_once()

    def test_read_timeout_retries_once_with_a_fresh_session(self):
        response = Mock()
        response.status_code = 200
        response.headers = {}
        response.json.return_value = []
        initial_session = Mock()
        initial_session.get.side_effect = requests.exceptions.ReadTimeout(
            "read timed out"
        )
        retry_session = Mock()
        retry_session.get.return_value = response

        with (
            patch("propline_api.CONFIG", replace(CONFIG, api_timeout_retries=1)),
            patch(
                "propline_api.requests.Session",
                side_effect=[initial_session, retry_session],
            ) as make_session,
            patch("propline_api.time.sleep") as sleep,
        ):
            result = run_api(["NCAAF"], "live", "test-key")

        self.assertEqual(result["errors"], [])
        self.assertEqual(result["request_count"], 1)
        self.assertEqual(make_session.call_count, 2)
        self.assertEqual(sleep.call_args.args, (0.5,))
        initial_session.get.assert_called_once()
        retry_session.get.assert_called_once()
        initial_session.close.assert_called_once()
        retry_session.close.assert_called_once()

    def test_read_timeout_reports_after_retry_exhausted(self):
        initial_session = Mock()
        retry_session = Mock()
        initial_session.get.side_effect = requests.exceptions.ReadTimeout(
            "first read timed out"
        )
        retry_session.get.side_effect = requests.exceptions.ReadTimeout(
            "second read timed out"
        )

        with (
            patch("propline_api.CONFIG", replace(CONFIG, api_timeout_retries=1)),
            patch(
                "propline_api.requests.Session",
                side_effect=[initial_session, retry_session],
            ),
            patch("propline_api.time.sleep"),
        ):
            result = run_api(["NCAAF"], "live", "test-key")

        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("request timed out after 2 attempt(s)", result["errors"][0])
        self.assertIn("NCAAF", result["errors"][0])
        initial_session.close.assert_called_once()
        retry_session.close.assert_called_once()

    def test_timeout_is_not_retried_by_default(self):
        # A generous timeout with no retry avoids re-downloading a 30-60 MB
        # payload that the server is still assembling; the old 10s timeout plus
        # one retry doubled load and still failed on slow-but-good responses.
        session = Mock()
        session.get.side_effect = requests.exceptions.ReadTimeout("slow")
        with patch("propline_api.requests.Session", return_value=session):
            result = run_api(["NCAAF"], "live", "test-key")

        self.assertEqual(len(result["errors"]), 1)
        self.assertIn("after 1 attempt(s)", result["errors"][0])
        session.get.assert_called_once()

    def test_batch_continues_to_next_sport_after_tls_failure(self):
        response = Mock()
        response.status_code = 200
        response.headers = {}
        response.json.return_value = []
        first_session = Mock()
        second_session = Mock()
        third_session = Mock()
        fourth_session = Mock()
        fifth_session = Mock()
        sixth_session = Mock()
        first_session.get.side_effect = requests.exceptions.SSLError(
            "transient TLS failure"
        )
        second_session.get.side_effect = requests.exceptions.SSLError(
            "retry TLS failure"
        )
        third_session.get.side_effect = requests.exceptions.SSLError(
            "final TLS failure"
        )
        fourth_session.get.side_effect = requests.exceptions.SSLError(
            "fourth TLS failure"
        )
        fifth_session.get.side_effect = requests.exceptions.SSLError(
            "fifth TLS failure"
        )
        sixth_session.get.return_value = response

        with (
            patch(
                "propline_api.requests.Session",
                side_effect=[
                    first_session,
                    second_session,
                    third_session,
                    fourth_session,
                    fifth_session,
                    sixth_session,
                ],
            ) as make_session,
            patch("propline_api.time.sleep"),
        ):
            result = run_api(["NBA", "NHL"], "live", "test-key")

        self.assertEqual(result["request_count"], 2)
        self.assertEqual(make_session.call_count, 6)
        self.assertIn("NBA: TLS handshake failed after 5 attempts", result["errors"][0])
        self.assertEqual(sixth_session.get.call_count, 1)
        first_session.close.assert_called_once()
        second_session.close.assert_called_once()
        third_session.close.assert_called_once()
        fourth_session.close.assert_called_once()
        fifth_session.close.assert_called_once()
        sixth_session.close.assert_called_once()

    def test_certificate_validation_error_is_not_retried(self):
        session = Mock()
        session.get.side_effect = requests.exceptions.SSLError(
            "certificate verify failed"
        )

        with (
            patch("propline_api.requests.Session", return_value=session) as make_session,
            patch("propline_api.time.sleep") as sleep,
        ):
            result = run_api(["NBA"], "live", "test-key")

        self.assertEqual(result["request_count"], 1)
        self.assertIn("TLS certificate validation failed", result["errors"][0])
        session.get.assert_called_once()
        make_session.assert_called_once()
        sleep.assert_not_called()
        session.close.assert_called_once()

    def test_missing_key_does_not_make_a_request(self):
        # With an empty explicit key, run_api consults the environment keys.
        # Stub that lookup so the test behaves the same on a host with a .env.
        with patch("propline_api.requests.Session") as make_session, patch(
            "propline_api.select_api_keys", return_value=[]
        ):
            result = run_api(["NBA"], api_key="")

        self.assertEqual(result["request_count"], 0)
        self.assertTrue(result["errors"])
        make_session.assert_not_called()

    def test_bulk_markets_include_player_props_per_sport(self):
        self.assertEqual(
            sport_markets("NBA"),
            "h2h,spreads,totals,player_points,player_rebounds,player_assists,"
            "player_threes,player_points_rebounds_assists,player_points_assists,"
            "player_points_rebounds,player_rebounds_assists,player_steals,"
            "player_blocks,player_blocks_steals",
        )
        self.assertEqual(
            sport_markets("NCAAB"),
            "h2h,spreads,totals,player_points,player_rebounds,player_assists,"
            "player_threes,player_points_rebounds_assists,player_points_assists,"
            "player_points_rebounds,player_steals",
        )
        self.assertEqual(
            sport_markets("NFL"),
            "h2h,spreads,totals,player_pass_yds,player_rush_yds,"
            "player_reception_yds,player_pass_tds,player_receptions,"
            "player_pass_completions,player_pass_attempts,"
            "player_pass_interceptions,player_rush_attempts,"
            "player_rush_reception_yds,player_reception_longest,"
            "player_field_goals_made,player_kicking_points,"
            "player_longest_completion,player_rush_longest,"
            "player_tackles_assists,player_solo_tackles,player_sacks,"
            "player_pass_rush_yds,player_extra_points_made",
        )
        self.assertEqual(
            sport_markets("NCAAF"),
            "h2h,spreads,totals,player_pass_yds,player_rush_yds,"
            "player_reception_yds,player_pass_tds,player_longest_completion,"
            "player_rush_longest,player_receptions",
        )
        self.assertEqual(
            sport_markets("NHL"),
            "h2h,spreads,totals,player_shots_on_goal,player_assists,"
            "player_points,player_blocked_shots,player_power_play_points,"
            "goalie_saves,player_goals",
        )
        # Non-prop sports keep the original three markets.
        self.assertEqual(sport_markets("MLB"), "h2h,spreads,totals")

    def test_dual_keys_rotate_at_noon_utc(self):
        with patch.dict(
            os.environ,
            {
                "PROPLINE_API_KEY_1": "key_one",
                "PROPLINE_API_KEY_2": "key_two",
            },
            clear=True,
        ):
            morning = datetime(2026, 1, 1, 11, 59, tzinfo=timezone.utc)
            afternoon = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
            self.assertEqual(
                get_rotating_api_keys(morning), ["key_one", "key_two"]
            )
            self.assertEqual(
                get_rotating_api_keys(afternoon), ["key_two", "key_one"]
            )

    def test_combined_api_keys_variable_is_parsed(self):
        with patch.dict(
            os.environ, {"PROPLINE_API_KEYS": "key_a, key_b"}, clear=True
        ):
            self.assertEqual(load_api_key_pair(), ("key_a", "key_b"))
        # Dedicated variables win over the combined list.
        with patch.dict(
            os.environ,
            {"PROPLINE_API_KEYS": "key_a,key_b", "PROPLINE_API_KEY_1": "key_c"},
            clear=True,
        ):
            self.assertEqual(load_api_key_pair(), ("key_c", "key_b"))

    def test_select_api_keys_prefers_the_key_with_more_remaining(self):
        afternoon = datetime(2026, 1, 1, 18, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            quota_file = os.path.join(tmpdir, "quota_state.json")
            future = int((afternoon + timedelta(hours=4)).timestamp())
            # The UTC-half primary (key_two) is nearly exhausted while the
            # secondary still has plenty, so remaining must win over the clock.
            record_quota(
                "key_two",
                {"X-Daily-Remaining": "11", "X-Daily-Reset": str(future)},
                quota_file,
                now=afternoon,
            )
            record_quota(
                "key_one",
                {"X-Daily-Remaining": "640", "X-Daily-Reset": str(future)},
                quota_file,
                now=afternoon,
            )
            with patch.dict(
                os.environ,
                {"PROPLINE_API_KEY_1": "key_one", "PROPLINE_API_KEY_2": "key_two"},
                clear=True,
            ):
                ordered = select_api_keys(afternoon, quota_file)
        self.assertEqual(ordered, ["key_one", "key_two"])

    def test_select_api_keys_keeps_clock_order_when_remaining_ties(self):
        afternoon = datetime(2026, 1, 1, 18, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            quota_file = os.path.join(tmpdir, "quota_state.json")
            future = int((afternoon + timedelta(hours=4)).timestamp())
            for key in ("key_one", "key_two"):
                record_quota(
                    key,
                    {"X-Daily-Remaining": "500", "X-Daily-Reset": str(future)},
                    quota_file,
                    now=afternoon,
                )
            with patch.dict(
                os.environ,
                {"PROPLINE_API_KEY_1": "key_one", "PROPLINE_API_KEY_2": "key_two"},
                clear=True,
            ):
                ordered = select_api_keys(afternoon, quota_file)
        # 18:00 UTC means key_two is the clock primary and wins the tie.
        self.assertEqual(ordered, ["key_two", "key_one"])

    def test_select_api_keys_treats_unknown_remaining_as_full(self):
        afternoon = datetime(2026, 1, 1, 18, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            quota_file = os.path.join(tmpdir, "quota_state.json")
            future = int((afternoon + timedelta(hours=4)).timestamp())
            # key_two has a low count cached for this window; key_one was never
            # charged, so its unknown count should be treated as a full budget.
            record_quota(
                "key_two",
                {"X-Daily-Remaining": "11", "X-Daily-Reset": str(future)},
                quota_file,
                now=afternoon,
            )
            with patch.dict(
                os.environ,
                {"PROPLINE_API_KEY_1": "key_one", "PROPLINE_API_KEY_2": "key_two"},
                clear=True,
            ):
                ordered = select_api_keys(afternoon, quota_file)
        self.assertEqual(ordered, ["key_one", "key_two"])

    def test_expired_quota_window_is_not_treated_as_exhausted(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            quota_file = os.path.join(tmpdir, "quota_state.json")
            now = datetime(2026, 11, 21, 18, 0, tzinfo=timezone.utc)
            past = int((now - timedelta(hours=1)).timestamp())
            future = int((now + timedelta(hours=6)).timestamp())

            record_quota(
                "key_a",
                {"X-Daily-Remaining": "2", "X-Daily-Reset": str(past)},
                quota_file,
                now=now,
            )
            # The count predates PropLine's 00:00 UTC reset, so it must not
            # bench the key for the new window.
            self.assertIsNone(remaining_quota_for_key("key_a", quota_file, now=now))

            record_quota(
                "key_b",
                {"X-Daily-Remaining": "2", "X-Daily-Reset": str(future)},
                quota_file,
                now=now,
            )
            self.assertEqual(
                remaining_quota_for_key("key_b", quota_file, now=now), 2
            )

    def test_low_primary_quota_fails_over_to_secondary_key(self):
        low_response = Mock()
        low_response.status_code = 200
        low_response.headers = {"X-Daily-Remaining": "5"}
        low_response.json.return_value = []

        healthy_response = Mock()
        healthy_response.status_code = 200
        healthy_response.headers = {"X-Daily-Remaining": "990"}
        healthy_response.json.return_value = []

        session = Mock()
        session.get.side_effect = [low_response, healthy_response]

        with tempfile.TemporaryDirectory() as tmpdir:
            quota_file = os.path.join(tmpdir, "quota_state.json")
            with patch("propline_api.requests.Session", return_value=session):
                result = run_api(
                    ["NBA"],
                    "live",
                    api_keys=["primary_key", "secondary_key"],
                    quota_state_file=quota_file,
                    failover_threshold=15,
                )

            used_keys = [
                call.kwargs["headers"]["X-API-Key"]
                for call in session.get.call_args_list
            ]
            self.assertEqual(used_keys, ["primary_key", "secondary_key"])
            self.assertTrue(result["failover_used"])
            self.assertEqual(result["request_count"], 2)

            state = load_quota_state(quota_file)
            self.assertEqual(len(state["keys"]), 2)

    def test_rate_limited_primary_fails_over_to_secondary_key(self):
        limited_response = Mock()
        limited_response.status_code = 429
        limited_response.headers = {
            "X-Daily-Remaining": "0",
            "Retry-After": "30",
        }

        healthy_response = Mock()
        healthy_response.status_code = 200
        healthy_response.headers = {"X-Daily-Remaining": "995"}
        healthy_response.json.return_value = []

        session = Mock()
        session.get.side_effect = [limited_response, healthy_response]

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch("propline_api.requests.Session", return_value=session):
                result = run_api(
                    ["NBA"],
                    "live",
                    api_keys=["primary_key", "secondary_key"],
                    quota_state_file=os.path.join(tmpdir, "quota_state.json"),
                )

        self.assertTrue(result["failover_used"])
        used_keys = [
            call.kwargs["headers"]["X-API-Key"]
            for call in session.get.call_args_list
        ]
        self.assertEqual(used_keys, ["primary_key", "secondary_key"])

    def test_rate_limit_is_reported_without_retrying_requests(self):
        response = Mock()
        response.status_code = 429
        response.headers = {
            "Retry-After": "30",
            "X-Daily-Remaining": "0",
            "X-Daily-Limit": "1000",
        }

        session = Mock()
        session.get.return_value = response
        with patch("propline_api.requests.Session", return_value=session):
            result = run_api(["NBA", "NHL"], "live", "test-key")

        self.assertEqual(result["request_count"], 2)
        self.assertEqual(result["quota"]["X-Daily-Remaining"], "0")
        self.assertEqual(len(result["errors"]), 2)
        self.assertTrue(all("No automatic retry" in error for error in result["errors"]))
        self.assertEqual(session.get.call_count, 2)

    def test_stale_book_keys_respects_market_class(self):
        from propline_api import stale_book_keys

        freshness = {
            "stale_threshold_seconds": 300,
            "bookmakers": [
                {
                    "key": "fanduel",
                    "is_stale": False,
                    "market_classes": {
                        "game_lines": {"staleness_seconds": 5, "is_stale": False},
                        "props": {"staleness_seconds": 900, "is_stale": False},
                    },
                }
            ],
        }
        self.assertEqual(stale_book_keys(freshness, market_class="game_lines"), set())
        self.assertEqual(stale_book_keys(freshness, market_class="props"), {"fanduel"})

    def test_fetch_scores_uses_free_endpoint_without_quota_accounting(self):
        session = Mock()
        response = Mock()
        response.json.return_value = [
            {
                "id": "123",
                "sport_key": "basketball_ncaab",
                "home_team": "Home",
                "away_team": "Away",
                "home_score": 70,
                "away_score": 60,
            }
        ]
        response.raise_for_status.return_value = None
        session.get.return_value = response
        with (
            patch("propline_api._new_api_session", return_value=session),
            patch("propline_api.record_quota") as quota,
        ):
            rows = fetch_scores("basketball_ncaab", "test-key", days_from=7)

        self.assertEqual(len(rows), 1)
        args, kwargs = session.get.call_args
        self.assertTrue(args[0].endswith("/sports/basketball_ncaab/scores"))
        self.assertEqual(kwargs["params"], {"days_from": 7})
        self.assertEqual(kwargs["headers"], {"X-API-Key": "test-key"})
        quota.assert_not_called()
        session.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
