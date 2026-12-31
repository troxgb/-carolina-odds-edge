import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from oddsjam_devig import (
    conservative_fair_probabilities,
    consensus_probability,
    devig_multiplicative,
    devig_power,
    scan_prop_ev,
    weighted_median,
)
from scanner_config import CONFIG

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
KICKOFF = (NOW + timedelta(hours=8)).isoformat()

_DISPLAY = {
    "pinnacle": "Pinnacle",
    "draftkings": "DraftKings",
    "fanduel": "FanDuel",
    "betmgm": "BetMGM",
    "prophetx": "ProphetX",
    "novig": "Novig",
    "kalshi": "Kalshi",
    "betrivers": "BetRivers",
    "bovada": "Bovada",
    "unibet": "Unibet",
    "underdog": "Underdog",
    "prizepicks": "PrizePicks",
}


def decimal(american):
    return 1 + (american / 100 if american > 0 else 100 / abs(american))


def prop_quote(
    book,
    side,
    american,
    *,
    player="Player One",
    player_id="p1",
    line=20.5,
    market="player_points",
    event_id="evt1",
    kickoff=KICKOFF,
    **overrides,
):
    identity = player_id or player
    quote = {
        "event_id": event_id,
        "sport": "NBA",
        "matchup": "Home vs Away",
        "kickoff": kickoff,
        "is_live": False,
        "completed": False,
        "market": "Player Points",
        "market_key": f"{market}:{line}:player:id:{identity}",
        "period": "",
        "team": None,
        "point": line,
        "selection": side,
        "sportsbook": _DISPLAY.get(book, book.title()),
        "bookmaker_key": book,
        "odds_american": american,
        "odds_decimal": decimal(american),
        "odds_decimal_net": None,
        "fee_rule": None,
        "line_type": "main",
        "outcome_line_type": None,
        "is_player_prop": True,
        "player_id": player_id,
        "player_name": player,
        "last_update": "2026-01-01T11:55:00Z",
    }
    quote.update(overrides)
    return quote


def base_quotes(third_book="fanduel", third_over=120, third_under=-150):
    return [
        prop_quote("pinnacle", "Over", -110),
        prop_quote("pinnacle", "Under", -110),
        prop_quote("draftkings", "Over", -110),
        prop_quote("draftkings", "Under", -110),
        prop_quote(third_book, "Over", third_over),
        prop_quote(third_book, "Under", third_under),
    ]


class DevigTests(unittest.TestCase):
    def test_multiplicative_fair_market_is_half(self):
        self.assertAlmostEqual(devig_multiplicative(1.9090909, 1.9090909)[0], 0.5)
        self.assertAlmostEqual(devig_multiplicative(1.9090909, 1.9090909)[1], 0.5)

    def test_power_fair_market_is_half(self):
        over, under = devig_power(1.9090909, 1.9090909)
        self.assertAlmostEqual(over, 0.5)
        self.assertAlmostEqual(under, 0.5)

    def test_conservative_probability_is_the_lower_of_both_methods(self):
        over_decimal, under_decimal = decimal(-120), decimal(100)
        multiplicative = devig_multiplicative(over_decimal, under_decimal)
        power = devig_power(over_decimal, under_decimal)
        conservative = conservative_fair_probabilities(over_decimal, under_decimal)
        self.assertLessEqual(conservative[0], multiplicative[0] + 1e-12)
        self.assertLessEqual(conservative[0], power[0] + 1e-12)
        self.assertLessEqual(conservative[1], multiplicative[1] + 1e-12)
        self.assertLessEqual(conservative[1], power[1] + 1e-12)

    def test_arbitrage_two_way_falls_back_to_implied_probabilities(self):
        # +110/+110 has an implied sum below 1; power has no root, so it
        # returns the implied probabilities and the conservative (lower) value
        # wins instead of raising.
        over, under = conservative_fair_probabilities(decimal(110), decimal(110))
        self.assertAlmostEqual(over, 100 / 210)
        self.assertAlmostEqual(under, 100 / 210)
        self.assertLess(over + under, 1)


class ConsensusTests(unittest.TestCase):
    def test_weighted_median_uses_weights(self):
        self.assertEqual(weighted_median([(0.5, 1.0), (0.6, 2.0)]), 0.6)

    def test_sharp_weight_pulls_consensus_toward_sharp(self):
        consensus = consensus_probability(
            [(0.60, 1.5), (0.50, 1.0), (0.50, 1.0)], 0.05
        )
        self.assertGreater(consensus, 0.50)
        self.assertAlmostEqual(consensus, (0.55 * 1.5 + 0.5 + 0.5) / 3.5)

    def test_outlier_is_clamped_before_averaging(self):
        consensus = consensus_probability(
            [(0.90, 1.0), (0.50, 1.0), (0.50, 1.0)], 0.05
        )
        # Clamped to 0.55, not the raw 0.633 average.
        self.assertAlmostEqual(consensus, (0.55 + 0.5 + 0.5) / 3)
        self.assertLess(consensus, 0.53)


class PropScanTests(unittest.TestCase):
    def test_requires_three_two_sided_books(self):
        two_books = [
            prop_quote("pinnacle", "Over", -110),
            prop_quote("pinnacle", "Under", -110),
            prop_quote("draftkings", "Over", -110),
            prop_quote("draftkings", "Under", -110),
        ]
        result = scan_prop_ev(two_books, now=NOW)
        self.assertEqual(result["opportunities"], [])
        self.assertGreaterEqual(
            result["diagnostics"]["dropped"]["insufficient_books"], 1
        )

    def test_one_sided_book_does_not_count_toward_consensus(self):
        quotes = base_quotes()
        quotes = [
            quote
            for quote in quotes
            if not (
                quote["bookmaker_key"] == "fanduel"
                and quote["selection"] == "Under"
            )
        ]
        result = scan_prop_ev(quotes, now=NOW)
        self.assertEqual(result["opportunities"], [])
        self.assertGreaterEqual(
            result["diagnostics"]["dropped"]["insufficient_books"], 1
        )

    def test_positive_ev_opportunity_against_consensus(self):
        result = scan_prop_ev(base_quotes(), now=NOW)
        rows = result["opportunities"]
        over = next(
            row
            for row in rows
            if row["bookmaker_key"] == "fanduel"
            and row["selection"] == "Over"
        )
        self.assertGreaterEqual(over["ev_pct"], 3.5)
        self.assertEqual(over["consensus_book_count"], 3)
        self.assertEqual(over["market_key"], "player_points")
        self.assertTrue(over["is_player_prop"])
        self.assertIn("prop-consensus", over["flags"])
        self.assertAlmostEqual(
            over["consensus_over_probability"]
            + over["consensus_under_probability"],
            1.0,
        )

    def test_prop_only_feeds_price_consensus_but_are_never_alert_targets(self):
        quotes = base_quotes() + [
            prop_quote("kalshi", "Over", -105),
            prop_quote("kalshi", "Under", -105),
        ]
        result = scan_prop_ev(quotes, now=NOW)
        rows = result["opportunities"]
        self.assertTrue(rows)
        self.assertTrue(all(row["bookmaker_key"] != "kalshi" for row in rows))
        self.assertTrue(
            all(
                row["bookmaker_key"]
                in {
                    "draftkings",
                    "fanduel",
                    "betmgm",
                    "fanatics",
                    "thescorebet",
                    "novig",
                    "prophetx",
                }
                for row in rows
            )
        )
        over = next(
            row
            for row in rows
            if row["bookmaker_key"] == "fanduel"
            and row["selection"] == "Over"
        )
        self.assertEqual(over["consensus_book_count"], 4)
        self.assertIn("kalshi", over["consensus_books"])
        self.assertGreaterEqual(
            result["diagnostics"]["dropped"]["non_alertable_bookmaker"], 1
        )

    def test_legal_third_tier_books_can_be_alert_targets(self):
        # BetMGM Over +135 clears the Over floor (6.0 + 1.0 premium) against
        # the -110/-110 consensus; this test targets book eligibility, not
        # the floor, so widen the price to stay clear of both.
        result = scan_prop_ev(
            base_quotes(third_book="betmgm", third_over=135, third_under=-165),
            now=NOW,
        )
        self.assertTrue(
            any(
                row["bookmaker_key"] == "betmgm"
                and row["selection"] == "Over"
                for row in result["opportunities"]
            )
        )

    def test_odds_band_is_minus_250_to_plus_200_inclusive(self):
        high = scan_prop_ev(
            base_quotes(third_over=250, third_under=-400), now=NOW
        )
        self.assertFalse(
            any(row["odds_american"] == 250 for row in high["opportunities"])
        )
        low = scan_prop_ev(
            base_quotes(third_over=-260, third_under=200), now=NOW
        )
        self.assertFalse(
            any(row["odds_american"] == -260 for row in low["opportunities"])
        )

    def test_alternate_and_outcome_alternate_lines_are_ignored(self):
        quotes = base_quotes()
        for quote in quotes:
            quote["line_type"] = "alternate"
        alternate = scan_prop_ev(quotes, now=NOW)
        self.assertEqual(alternate["opportunities"], [])
        self.assertGreaterEqual(
            alternate["diagnostics"]["dropped"]["not_main_line"], 1
        )

        quotes = base_quotes()
        for quote in quotes:
            if quote["bookmaker_key"] == "fanduel":
                quote["outcome_line_type"] = "alternate"
        outcome_alternate = scan_prop_ev(quotes, now=NOW)
        self.assertEqual(outcome_alternate["opportunities"], [])
        self.assertGreaterEqual(
            outcome_alternate["diagnostics"]["dropped"]["not_main_line"], 1
        )

    def test_milestone_selection_is_ignored(self):
        quotes = base_quotes()
        quotes.append(
            prop_quote("fanduel", "30+", 100, line=30.5)
        )
        result = scan_prop_ev(quotes, now=NOW)
        self.assertGreaterEqual(
            result["diagnostics"]["dropped"]["not_over_under"], 1
        )
        self.assertFalse(
            any(row["selection"] == "30+" for row in result["opportunities"])
        )

    def test_player_id_and_normalized_name_fall_back_to_the_same_player(self):
        quotes = base_quotes()
        for quote in quotes:
            if quote["bookmaker_key"] == "fanduel":
                quote["player_id"] = None
                quote["player_name"] = "Player One"
        result = scan_prop_ev(quotes, now=NOW)
        over = next(
            row
            for row in result["opportunities"]
            if row["bookmaker_key"] == "fanduel"
            and row["selection"] == "Over"
        )
        self.assertEqual(over["consensus_book_count"], 3)

    def test_team_tag_on_a_player_name_still_matches_by_name(self):
        quotes = base_quotes()
        for quote in quotes:
            if quote["bookmaker_key"] == "fanduel":
                quote["player_id"] = None
                quote["player_name"] = "Player One (CLE)"
        result = scan_prop_ev(quotes, now=NOW)
        over = next(
            row
            for row in result["opportunities"]
            if row["bookmaker_key"] == "fanduel"
            and row["selection"] == "Over"
        )
        self.assertEqual(over["consensus_book_count"], 3)

    def test_underdog_requires_a_clean_payout_multiplier(self):
        # The clean Underdog case drags the consensus so the alertable
        # book sits just under the 5.0% prop floor; this test targets the
        # multiplier rule, not the floor, so lower it for the check.
        config = replace(CONFIG, prop_min_ev_pct=4.0)

        def with_underdog(multiplier):
            return base_quotes() + [
                prop_quote(
                    "underdog", "Over", 120, payout_multiplier=multiplier
                ),
                prop_quote(
                    "underdog", "Under", -150, payout_multiplier=multiplier
                ),
            ]

        clean = scan_prop_ev(with_underdog(1.0), config=config, now=NOW)
        over = next(
            row
            for row in clean["opportunities"]
            if row["bookmaker_key"] == "fanduel"
            and row["selection"] == "Over"
        )
        # Underdog prices the consensus but is never the alert target.
        self.assertEqual(over["consensus_book_count"], 4)
        self.assertIn("underdog", over["consensus_books"])
        self.assertFalse(
            any(
                row["bookmaker_key"] == "underdog"
                for row in clean["opportunities"]
            )
        )

        boosted = scan_prop_ev(with_underdog(1.17), config=config, now=NOW)
        over = next(
            row
            for row in boosted["opportunities"]
            if row["bookmaker_key"] == "fanduel"
            and row["selection"] == "Over"
        )
        self.assertEqual(over["consensus_book_count"], 3)
        self.assertNotIn("underdog", over["consensus_books"])
        self.assertGreaterEqual(
            boosted["diagnostics"]["dropped"]["underdog_boosted"], 1
        )

    def test_missing_payout_multiplier_is_not_treated_as_clean(self):
        quotes = base_quotes() + [
            prop_quote("underdog", "Over", 120),
            prop_quote("underdog", "Under", -150),
        ]
        result = scan_prop_ev(quotes, now=NOW)
        over = next(
            row
            for row in result["opportunities"]
            if row["bookmaker_key"] == "fanduel"
            and row["selection"] == "Over"
        )
        self.assertNotIn("underdog", over["consensus_books"])
        self.assertGreaterEqual(
            result["diagnostics"]["dropped"]["underdog_boosted"], 1
        )

    def test_prizepicks_is_excluded(self):
        quotes = base_quotes()
        quotes.extend(
            [
                prop_quote("prizepicks", "Over", 100),
                prop_quote("prizepicks", "Under", 100),
            ]
        )
        result = scan_prop_ev(quotes, now=NOW)
        over = next(
            row
            for row in result["opportunities"]
            if row["bookmaker_key"] == "fanduel"
            and row["selection"] == "Over"
        )
        self.assertEqual(over["consensus_book_count"], 3)
        self.assertFalse(
            any(row["bookmaker_key"] == "prizepicks" for row in result["opportunities"])
        )

    def test_past_kickoff_is_excluded(self):
        past = (NOW - timedelta(hours=1)).isoformat()
        quotes = base_quotes()
        for quote in quotes:
            quote["kickoff"] = past
        result = scan_prop_ev(quotes, now=NOW)
        self.assertEqual(result["opportunities"], [])
        self.assertGreaterEqual(result["diagnostics"]["dropped"]["started"], 1)

    def test_stale_quote_is_excluded_from_consensus_and_targets(self):
        # DraftKings' pair is 20 minutes old: it must not shape consensus
        # (leaving only 2 fresh books -> below the 3-book minimum) and must
        # not be an alert target either.
        stale_time = (NOW - timedelta(minutes=20)).isoformat().replace("+00:00", "Z")
        quotes = base_quotes()
        for quote in quotes:
            if quote["bookmaker_key"] == "draftkings":
                quote["last_update"] = stale_time
                quote.pop("last_seen_at", None)
        result = scan_prop_ev(quotes, now=NOW)
        self.assertEqual(result["opportunities"], [])
        self.assertEqual(result["diagnostics"]["dropped"]["stale_quote"], 2)

    def test_untimestamped_quote_is_kept(self):
        # No timestamps at all: kept (fail-open), so the +EV row still fires
        # instead of the whole prop scan going dark on feeds that omit them.
        quotes = base_quotes()
        for quote in quotes:
            for field in (
                "last_update",
                "last_seen_at",
                "book_updated_at",
                "last_change_at",
            ):
                quote.pop(field, None)
        result = scan_prop_ev(quotes, now=NOW)
        self.assertTrue(result["opportunities"])
        self.assertEqual(result["diagnostics"]["dropped"].get("stale_quote", 0), 0)

    def test_thin_reported_liquidity_drops_prop_target(self):
        quotes = base_quotes()
        for quote in quotes:
            if quote["bookmaker_key"] == "fanduel" and quote["selection"] == "Over":
                quote["liquidity"] = 10.0  # below the $25 floor
        result = scan_prop_ev(quotes, now=NOW)
        self.assertFalse(
            any(
                row["bookmaker_key"] == "fanduel" and row["selection"] == "Over"
                for row in result["opportunities"]
            )
        )
        self.assertEqual(
            result["diagnostics"]["dropped"].get("below_min_liquidity", 0), 1
        )

        # Unreported liquidity never drops the target.
        quotes = base_quotes()
        result = scan_prop_ev(quotes, now=NOW)
        self.assertTrue(
            any(row["bookmaker_key"] == "fanduel" for row in result["opportunities"])
        )

    def test_ncaab_prop_target_uses_higher_liquidity_floor(self):
        quotes = base_quotes()
        for quote in quotes:
            quote["sport"] = "NCAAB"
            if quote["bookmaker_key"] == "fanduel" and quote["selection"] == "Over":
                # $50 clears the generic $25 floor but not NCAAB's $100.
                quote["liquidity"] = 50.0
        result = scan_prop_ev(quotes, now=NOW)
        self.assertFalse(
            any(
                row["bookmaker_key"] == "fanduel" and row["selection"] == "Over"
                for row in result["opportunities"]
            )
        )

    def test_over_side_requires_floor_plus_premium(self):
        # Default config: floor 6.0, Over premium +1.0 -> Overs need 7.0%.
        # Construct a case where the target Over EV sits between 6 and 7:
        # it must be suppressed by the premium, while the mirrored Under
        # at the same EV clears the plain 6.0 floor. The premium is set to
        # zero as the control to prove the premium alone does the work.
        over_quotes = base_quotes(third_over=118, third_under=-152)
        with_premium = scan_prop_ev(over_quotes, now=NOW)
        over_ev = None
        without_premium = scan_prop_ev(
            over_quotes,
            config=replace(CONFIG, prop_over_min_ev_premium_pct=0.0),
            now=NOW,
        )
        row = next(
            (
                r
                for r in without_premium["opportunities"]
                if r["bookmaker_key"] == "fanduel" and r["selection"] == "Over"
            ),
            None,
        )
        self.assertIsNotNone(row)
        over_ev = row["ev_pct"]
        self.assertTrue(6.0 <= over_ev < 7.0, f"fixture EV={over_ev}")
        self.assertFalse(
            any(
                r["bookmaker_key"] == "fanduel" and r["selection"] == "Over"
                for r in with_premium["opportunities"]
            )
        )

        under_quotes = base_quotes(third_over=-152, third_under=118)
        under_result = scan_prop_ev(under_quotes, now=NOW)
        self.assertTrue(
            any(
                r["bookmaker_key"] == "fanduel" and r["selection"] == "Under"
                for r in under_result["opportunities"]
            )
        )

    def test_verify_flag_on_very_large_reported_ev(self):
        # +200 is the top of the prop odds band; against -110/-110
        # consensus it still prices above the 12% verify threshold.
        quotes = base_quotes(third_over=200, third_under=-350)
        result = scan_prop_ev(
            quotes, config=replace(CONFIG, prop_min_ev_pct=0.0), now=NOW
        )
        over = next(
            row
            for row in result["opportunities"]
            if row["bookmaker_key"] == "fanduel" and row["selection"] == "Over"
        )
        self.assertGreaterEqual(over["ev_pct"], CONFIG.prop_verify_ev_pct)
        self.assertIn("verify", over["flags"])

    def test_post_fee_price_reduces_ev(self):
        # Gross prophetx Over (+135) clears the lowered 4.0% floor against
        # the -110/-110 consensus; the post-fee net price (set to +110
        # decimal-equivalent below) drops its EV under the floor. This test
        # targets the fee, not the floor, so lower the floor for the check.
        config = replace(CONFIG, prop_min_ev_pct=4.0)
        gross = [
            prop_quote("pinnacle", "Over", -110),
            prop_quote("pinnacle", "Under", -110),
            prop_quote("draftkings", "Over", -110),
            prop_quote("draftkings", "Under", -110),
            prop_quote("prophetx", "Over", 135),
            prop_quote("prophetx", "Under", -150),
        ]
        gross_result = scan_prop_ev(gross, config=config, now=NOW)
        self.assertTrue(
            any(row["bookmaker_key"] == "prophetx" for row in gross_result["opportunities"])
        )

        for quote in gross:
            if quote["bookmaker_key"] == "prophetx" and quote["selection"] == "Over":
                quote["odds_decimal_net"] = decimal(110)
                quote["fee_rule"] = "ProphetX 2% of net winnings"
        net_result = scan_prop_ev(gross, config=config, now=NOW)
        self.assertFalse(
            any(row["bookmaker_key"] == "prophetx" for row in net_result["opportunities"])
        )

    def test_opportunity_flags_post_fee_and_book_tier(self):
        quotes = base_quotes()
        for quote in quotes:
            if quote["bookmaker_key"] == "fanduel" and quote["selection"] == "Over":
                quote["odds_decimal_net"] = decimal(115)
                quote["fee_rule"] = "test fee"
        # This case tests fee/tier flags, not the EV floor, so lower the floor
        # enough that the post-fee price still surfaces as an opportunity.
        result = scan_prop_ev(
            quotes,
            config=replace(CONFIG, prop_min_ev_pct=3.0),
            now=NOW,
        )
        over = next(
            row
            for row in result["opportunities"]
            if row["bookmaker_key"] == "fanduel"
            and row["selection"] == "Over"
        )
        self.assertIn("post-fee", over["flags"])
        self.assertIn("soft-book", over["flags"])


if __name__ == "__main__":
    unittest.main()
