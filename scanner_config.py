from dataclasses import dataclass


@dataclass(frozen=True)
class ScannerConfig:
    pinnacle_bookmaker_key: str = "pinnacle"
    pinnacle_bookmaker_name: str = "Pinnacle"
    devig_method: str = "power"
    # Interactive board floor. The cron worker uses worker_min_ev_pct below.
    min_ev_pct: float = 2.0
    min_liquidity_dollars: float = 25.0
    verify_ev_pct: float = 15.0
    # Scanner staleness: PropLine last_update values are usually 2-5 minutes
    # old (only ~3% of quotes are <=60s), so a 60s window discarded ~97% of
    # candidates. In an A/B test 300s surfaced two 3.5%+ EV alerts that 60s
    # dropped entirely. Kept separate from the API-side max_age below.
    max_quote_age_seconds: int = 300
    # API-side max_age stays at 60s: raising it to 300s added 42% more quotes
    # (16k -> 25k, +55MB peak RSS) but produced no additional opportunities.
    api_max_age_seconds: int = 60
    # Stop alerting this many minutes before the feed's kickoff time. PropLine's
    # start times are sometimes 30 minutes late (e.g. Florida Atlantic vs South
    # Florida: feed said 3:00 PM ET, real kickoff 2:30 PM), which let alerts fire
    # after a game was live. Alerts this close to kickoff are also hard to act
    # on, so the buffer costs little.
    prestart_guard_minutes: int = 30
    # The free tier returns every alternate/milestone line, which made up ~94%
    # of each response (one NCAAF call was 41 MB / 83k quotes). Keeping only
    # "main" lines cut a scan from 4 minutes to ~15 seconds on the 1 GB VPS.
    # Set to False to also scan alternate lines (needs a much larger host).
    main_lines_only: bool = True
    # Order-book depth lets the app model the average fill price beyond the
    # top quote, but PropLine assembles it from exchange order books on every
    # request: measured on the VPS it took a tiny game-line call from ~1.5s to
    # ~10s and a full NBA call from ~4s to 20-32s (with gateway 504s). The cron
    # worker's alert paths do not need the extra levels: top-level `liquidity`
    # still drives stake caps and exchange capacity, and prop arbitrage only
    # uses that top level. Keep False for the worker; turn on for the app if
    # you want multi-level depth on a manual scan.
    include_depth: bool = False
    # Size used when measuring executable EV. PropLine's top-level `liquidity`
    # is the amount available at the quoted price, and `depth` holds the next
    # levels; a bet larger than the top level fills some of it at worse odds.
    executable_odds_probe_stake: float = 100.0
    include_book_ids: bool = False
    include_links: bool = False
    # Ask PropLine for post-fee prices on exchange/prediction books. This is
    # additive: `price` stays the quoted price and `price_after_fees` is added.
    # The scanner prefers `price_after_fees` and only falls back to book_fee_pct
    # when a book does not report one, so fees are never applied twice.
    include_fees: bool = True
    max_pinnacle_overround: float = 1.06
    # Mainline fair-price reference (OddsJam custom-formula style): devig each
    # sharp book multiplicatively at the exact same line, then blend the fair
    # probabilities with accuracy-tier weights renormalized over the books
    # that pass freshness/vig gates. Weights mirror the prop accuracy tiers
    # for these books. Kalshi/Polymarket US game lines are reference-only
    # inputs to this blend (never alert or arbitrage targets). Pinnacle
    # snapshots for CLV remain single-book Pinnacle power-devigged.
    mainline_sharp_weights: tuple[tuple[str, float], ...] = (
        ("pinnacle", 1.25),
        ("kalshi", 1.50),
        ("polymarket_us", 1.50),
        ("novig", 1.25),
    )
    mainline_min_sharp_books: int = 2
    mainline_exchange_max_overround: float = 1.035
    bankroll: float = 1000.0
    kelly_fraction: float = 0.25
    max_bet_pct: float = 0.01
    max_event_pct: float = 0.03
    enable_line_adjusted: bool = False
    max_line_diff: float = 1.5
    line_adjusted_kelly_fraction: float | None = None
    # Keyed by (sport, "spreads" | "totals"). A missing entry disables the
    # distribution path for that sport and market. Values are starting points;
    # refine them with calibrate_sd.py.
    line_adjusted_stddev_by_sport: tuple[tuple[tuple[str, str], float], ...] = (
        (("NFL", "spreads"), 13.0),
        (("NFL", "totals"), 13.0),
        (("NCAAF", "spreads"), 17.0),
        (("NCAAF", "totals"), 17.0),
        (("NBA", "spreads"), 15.0),
        (("NBA", "totals"), 15.0),
        (("NCAAB", "spreads"), 14.0),
        (("NCAAB", "totals"), 14.0),
        (("MLB", "spreads"), 2.8),
        (("MLB", "totals"), 2.8),
        (("NHL", "spreads"), 1.8),
        (("NHL", "totals"), 1.8),
    )
    football_key_number_probability_boosts: tuple[tuple[int, float], ...] = (
        (3, 0.04),
        (7, 0.025),
    )
    # A full NBA/NFL bulk response is 30-60 MB and can take 20s+ to assemble
    # server-side. One generous attempt is faster and cheaper than two short
    # ones; the server itself 504s around 30s, so keep this above that mark.
    api_timeout_seconds: int = 45
    api_timeout_retries: int = 0
    tls_retries: int = 4
    api_max_workers: int = 1
    arbitrage_rounding_step: int = 10
    max_close_lag_seconds: int = 900
    verify_stake_multiplier: float = 0.0
    liquidity_stake_fraction: float = 0.5
    book_fee_pct: tuple[tuple[str, float], ...] = (
        ("DraftKings", 0.0),
        ("FanDuel", 0.0),
        # Fallback only. With includeFees=true the parser stores PropLine's own
        # price_after_fees and the scanner derives the fee from that pair, so
        # these values are used solely when a book does not report a net price.
        # ProphetX charges 2% of NET WINNINGS on pre-game straight contracts.
        # Novig charges $0 pregame and 0.06 x P x (1-P) in play; PropLine's
        # price_after_fees already reflects the exact rule, so no flat fee is
        # guessed here.
        ("ProphetX", 0.02),
        ("Novig", 0.0),
    )
    # Peer-to-peer exchanges whose fill size must be verified before alerting.
    p2p_exchange_bookmaker_keys: tuple[str, ...] = ("prophetx", "novig")
    # Reject an exchange alert when the required stake exceeds this share of
    # the size available at the quoted price (headroom for race conditions).
    liquidity_buffer_multiplier: float = 0.85

    # --- Automated cron worker settings -------------------------------------
    # Every edge at or above this floor is alerted. There is intentionally no
    # upper cap: large edges remain visible and alertable (the UI still adds a
    # "verify" flag above verify_ev_pct).
    worker_min_ev_pct: float = 4.0
    worker_max_ev_pct: float | None = None
    # Spreads were the weakest market in backtests (negative ROI in peak and
    # off-hours samples). They must clear this higher floor before alerting.
    spread_min_ev_pct: float = 4.5
    # +EV alerts are schedule-driven instead of clock-driven. Each bet belongs
    # to the 06:00-05:59 ET betting day of its own kickoff. A day's slate opens
    # this many hours before that day's first game, and a bet must also be
    # within ev_alert_lead_hours of its own kickoff. The prestart guard still
    # closes both windows before the game starts.
    slate_lead_hours: float = 3.0
    ev_alert_lead_hours: float = 3.0
    # Per-sport alert leads (hours before kickoff). Defaults to
    # ev_alert_lead_hours; NFL opens Sunday lines early so its props and
    # mainlines alert up to 72h out, NCAAF 48h. The scan window follows the
    # alert lead per sport (see worker.SPORT_SCAN_LEAD_HOURS) so games are
    # actually fetched that early; quota gating still trims by priority.
    sport_alert_lead_hours: tuple[tuple[str, float], ...] = (
        ("NFL", 72.0),
        ("NCAAF", 48.0),
    )
    # Grade refit cadence (Option D): refit the empirical grade constants in
    # worker.py after this many newly settled bets (props + mainlines).
    # Enforced by refit_grades.py output + review, not at runtime.
    grading_refit_every_settled: int = 500
    # Arbitrage alerts are shown only when the rounded stakes still guarantee
    # at least this much profit. This is a floor, not a cap.
    min_arb_guaranteed_profit_dollars: float = 10.0
    # Maximum total stake (both legs) per arbitrage card. Protects bankroll
    # early on; the sizer scales down to fit.
    max_arb_total_stake_dollars: float = 300.0
    # NCAAB is the noisiest sport; use a stricter liquidity floor for it.
    ncaab_min_liquidity_dollars: float = 100.0

    # --- PropLine quota management ------------------------------------------
    quota_state_file: str = "quota_state.json"
    quota_failover_threshold: int = 15
    # Per-key daily request ceiling. The free tier allows 1,000/day; stopping
    # 50 short leaves room for retries and out-of-band calls (MCP, dashboard)
    # without a 429 landing in the middle of the evening slate.
    quota_daily_budget_per_key: int = 950
    # Absolute account-wide ceiling across every key (2 x 1,000 free tier).
    # The planner budgets in credits and refuses to plan past this number.
    quota_daily_total_budget: int = 2000
    # Effective PropLine credits consumed by one /odds sport call. Production
    # headers showed ~1.5 (player props + includeFees), not the 1.0 the old
    # planner assumed; budget in credits so the sport list is trimmed first.
    quota_credits_per_odds_call: float = 1.5
    # Credits held back for the 17:00-24:00 ET prime block. The gate applies
    # this during the 12:00-17:00 ET ramp, so midday scanning cannot spend the
    # evening's line-movement budget.
    quota_prime_reserve_requests: int = 600
    # Start treating a sport as "in its high-value window" this many minutes
    # before the window opens, so the first scan lands on the opener/release
    # instead of missing it by one cron tick.
    sport_window_pre_minutes: int = 15

    # --- Player prop +EV (multi-book consensus) -----------------------------
    # Props get their own +EV path because no single book prices every player.
    # Each two-sided main line is de-vigged (multiplicative + power, lower fair
    # probability) and blended with sharp-weighted consensus. The prop +EV
    # floor is 6.0% (higher than the 4.0% mainline +EV floor); see the
    # settled-results note above prop_book_weights for the calibration basis.
    prop_min_ev_pct: float = 6.0
    # Over-side props ran ~8pp behind Under-side in December settling
    # (Over -2.3% vs Under +6.2% ROI); Overs must clear floor + this premium.
    prop_over_min_ev_premium_pct: float = 1.0
    # Reported EV at/above this is flagged "verify" (possible stale line)
    # instead of being ranked as the best edge; it still alerts.
    prop_verify_ev_pct: float = 12.0
    prop_min_consensus_books: int = 3
    prop_ev_american_min: int = -250
    prop_ev_american_max: int = 200
    # Weighted-median outlier clamp, in probability points, before averaging.
    prop_outlier_clamp: float = 0.05
    # Consensus weights by book, re-derived 2026-12-31 from PropLine's 90-day
    # prop-pricing accuracy (skill_bp = Brier skill vs the market consensus;
    # higher is sharper; window rolled ~10 days since 2026-12-21):
    #   A (skill >= -1bp, weight 1.50): polymarket_us (+5.0), kalshi (+2.2)
    #   B (-3..-1bp, 1.25): novig (-1.6), hardrock (-2.1), pinnacle (-2.5),
    #       elabet (-2.7), thescorebet (-3.0 borderline)
    #   C (-7..-3bp, 1.00): draftkings, betmgm, fanatics, sportzino,
    #       superbet_ro, betrivers, prophetx, unibet, tonybet, rebet, bovada,
    #       and underdog (unscored by PropLine; kept at the 1.00 baseline)
    #   D (< -7bp, 0.75): fanduel (-9.1), stoiximan (-14.1)
    # Fanatics (-4.1, was B) and Bovada (-7.1, was C) crossed bands this
    # window; Novig rose to in_line overall (-1.6) on NHL strength.
    # Also settled December 2026 tracking results (940 props settled): the
    # full portfolio ran +1.85% ROI flat-stake vs 7.65% mean reported EV, and
    # the 5-6% reported-EV bucket lost -8.6% (n=400) while 6-12% ran
    # +13..+16% and 12%+ lost -11.8% (stale-line signature). Hence the prop
    # EV floor moves 5.0 -> 6.0 and reported EV >= 12% is flagged "verify"
    # (still alerted, same as mainline verify_ev_pct semantics) rather than
    # treated as extra edge; Over-side props underperformed Under by ~8pp
    # ROI, so they carry a +1pp floor premium:
    # Weights only shape the fair-price consensus; alert targets are limited
    # to prop_alert_bookmakers below. Caesars/Bet365/Circa are paid-tier only
    # and are intentionally absent. The additional prop-only feeds (Stoiximan,
    # Elabet, Sportzino, Superbet RO, Hard Rock Bet, Tonybet, ReBet,
    # Polymarket US) price consensus only and are never alert targets.
    prop_book_weights: tuple[tuple[str, float], ...] = (
        ("polymarket_us", 1.50),
        ("kalshi", 1.50),
        ("novig", 1.25),
        ("hardrock", 1.25),
        ("pinnacle", 1.25),
        ("elabet", 1.25),
        ("thescorebet", 1.25),
        ("draftkings", 1.00),
        ("betmgm", 1.00),
        ("fanatics", 1.00),
        ("sportzino", 1.00),
        ("superbet_ro", 1.00),
        ("betrivers", 1.00),
        ("prophetx", 1.00),
        ("unibet", 1.00),
        ("tonybet", 1.00),
        ("rebet", 1.00),
        ("bovada", 0.75),
        ("underdog", 1.00),
        ("fanduel", 0.75),
        ("stoiximan", 0.75),
    )
    prop_excluded_bookmakers: tuple[str, ...] = (
        "prizepicks",
        "caesars",
        "bet365",
        "circa",
    )
    # Books we may actually alert on and stake at: the NC-legal approved set.
    # Prop-only feeds (Kalshi, Bovada, BetRivers, Unibet, Underdog) still price
    # the consensus and de-vig, but they are never an alert target or an
    # arbitrage leg. Keep this in sync with ``propline_api.APPROVED_BOOKMAKERS``
    # (a test enforces the match). Pinnacle is the sharp anchor only.
    prop_alert_bookmakers: tuple[str, ...] = (
        "draftkings",
        "fanduel",
        "betmgm",
        "fanatics",
        "thescorebet",
        "novig",
        "prophetx",
    )

    # --- Player props (arbitrage markets) -----------------------------------
    # Keyed by PropLine's exact sport key. Only these markets are appended to
    # the bulk odds request and offered to the prop +EV/arbitrage engines.
    player_prop_markets_by_sport: tuple[
        tuple[str, tuple[str, ...]], ...
    ] = (
        (
            "basketball_nba",
            (
                "player_points",
                "player_rebounds",
                "player_assists",
                "player_threes",
                "player_points_rebounds_assists",
                "player_points_assists",
                "player_points_rebounds",
                "player_rebounds_assists",
                "player_steals",
                "player_blocks",
                "player_blocks_steals",
            ),
        ),
        (
            "basketball_wnba",
            ("player_points", "player_rebounds", "player_assists"),
        ),
        (
            "basketball_ncaab",
            (
                "player_points",
                "player_rebounds",
                "player_assists",
                "player_threes",
                "player_points_rebounds_assists",
                "player_points_assists",
                "player_points_rebounds",
                "player_steals",
            ),
        ),
        (
            "football_nfl",
            (
                "player_pass_yds",
                "player_rush_yds",
                "player_reception_yds",
                "player_pass_tds",
                "player_receptions",
                "player_pass_completions",
                "player_pass_attempts",
                "player_pass_interceptions",
                "player_rush_attempts",
                "player_rush_reception_yds",
                "player_reception_longest",
                "player_field_goals_made",
                "player_kicking_points",
                "player_longest_completion",
                "player_rush_longest",
                "player_tackles_assists",
                "player_solo_tackles",
                "player_sacks",
                "player_pass_rush_yds",
                "player_extra_points_made",
            ),
        ),
        (
            "football_ncaaf",
            (
                "player_pass_yds",
                "player_rush_yds",
                "player_reception_yds",
                "player_pass_tds",
                "player_longest_completion",
                "player_rush_longest",
                "player_receptions",
            ),
        ),
        (
            "hockey_nhl",
            (
                "player_shots_on_goal",
                "player_assists",
                "player_points",
                "player_blocked_shots",
                "player_power_play_points",
                "goalie_saves",
                "player_goals",
            ),
        ),
    )

    @property
    def effective_line_adjusted_kelly_fraction(self) -> float:
        if self.line_adjusted_kelly_fraction is not None:
            return self.line_adjusted_kelly_fraction
        return self.kelly_fraction / 2

    def player_prop_markets_for_sport(self, sport_key: str) -> tuple[str, ...]:
        """Return the configured player prop market keys for a PropLine sport key."""
        for configured_sport, markets in self.player_prop_markets_by_sport:
            if configured_sport.casefold() == str(sport_key).casefold():
                return markets
        return ()


CONFIG = ScannerConfig()
DEVIG_METHODS = frozenset({"power", "shin", "multiplicative"})
