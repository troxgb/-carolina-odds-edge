# NC Odds Edge

A local dashboard for comparing betting-venue prices, estimating positive
expected value, finding cross-venue arbitrage, and tracking placed bets. Its
compact dark board takes general UI inspiration from odds-screen
products; it does not use OddsJam branding or assets and is not affiliated
with OddsJam.

## Live odds source

The app uses PropLine's API (`https://api.prop-line.com`) for real-time game
lines. Each selected sport is fetched with one bulk request for `h2h`, `spreads`,
and `totals`; the app does not poll automatically or make one request per event.
PropLine's free tier ignores the requested market list closely enough to return
every **alternate and milestone line** as well — 94% of each payload. Only main
lines (`line_type` of `main`, or rows with no line type) are kept by default via
`ScannerConfig.main_lines_only`, because alternate points are rarely comparable
across books and one NCAAF response alone was 41 MB / 83k quotes. Turning the
flag off restores alternate lines but needs far more than the 1 GB VPS this runs
on. Player-prop rows are additionally limited to the markets configured in
`player_prop_markets_by_sport`.
For NBA/NCAAB the same request also asks for `player_points`, `player_rebounds`,
and `player_assists` (plus `player_threes`, the
`player_points_rebounds_assists` / `points+assists` / `points+rebounds` /
`rebounds+assists` combos, plus `player_steals` and `player_blocks` — and for
NBA `player_blocks_steals`); for NFL/NCAAF it asks for `player_pass_yds`,
`player_rush_yds`, and `player_reception_yds` (plus passing
attempts/completions/interceptions/touchdowns, rushing attempts, and
rushing+receiving yards for NFL, plus longest reception/completion/rush, field
goals made, kicking points, tackles+assists, solo tackles, and sacks for NFL,
pass+rush yards and extra points made for NFL, and receptions for NCAAF);
for NHL it asks for `player_shots_on_goal`, `player_assists`, `player_points`,
`player_blocked_shots`, `player_power_play_points`, `goalie_saves`, and
`player_goals`.
YES-only and milestone markets (anytime TD, first TD, 2+/3+ TD, double-double,
triple-double, first basket, etc.) are deliberately excluded because the engine
only prices true two-sided Over/Under markets.
Two-sided main-line props are de-vigged into a sharp-weighted consensus and
evaluated by the prop +EV engine, and they also feed the prop arbitrage check.
The prop +EV floor is 6.0% (the mainline +EV floor stays at 4.0%), with a +1.0pp
premium on Over-side props and a `verify` flag at reported EV ≥ 12% (large
reported edges proved to be stale-line artifacts in settled-data analysis:
the 5-6% bucket lost money while 6-12% ran +13-16%). Alerts (props and
mainlines) carry a 0-100 `Grade` calibrated from settled history: an
inverted-U in reported EV peaking at 8-12%, minus prop adjustments for
Over sides and Novig/ProphetX targets, plus shrunk sport×market empirical
adjustments (only cells with ≥15 settled bets) fitted per class by
`refit_grades.py` every 500 newly settled bets
(`CONFIG.grading_refit_every_settled`). Prop-only
feeds (Kalshi, BetRivers, Bovada, Unibet, Underdog, plus Stoiximan, Elabet,
Sportzino, Superbet RO, Hard Rock Bet, Tonybet, ReBet, and Polymarket US) were
added after verifying they carry clean two-sided main-line quotes for the
configured prop markets; they improve the de-vigging consensus but are never
alert targets. Props never receive a Pinnacle mainline +EV evaluation and are
never written to the Pinnacle +EV/CLV snapshot tables.
upcoming scans show events whose kickoff is still in the future in US Eastern
time, while live scans show events marked live and not completed by the API.
Event times are displayed in US Eastern time (`America/New_York`). Requests
include the configured North Carolina venues (DraftKings, FanDuel, BetMGM,
Fanatics, theScore Bet, Novig, and ProphetX) and Pinnacle. Pinnacle
is collected only as a sharp reference and never shown as a bettable venue.
No automatic retry is
made when a rate or daily quota limit is reached.
Each sport is fetched in its own HTTPS session, one sport at a time
(`api_max_workers=1`) so a single large payload never overlaps another in
memory. Direct PropLine connections use the host's IPv4 address because
the local IPv6 route was observed to fail TLS intermittently; hostname and
certificate validation remain enabled. Transient TLS handshake failures are
retried up to four times with exponential backoff. Read timeouts are **not**
retried by default: a full NBA/NFL bulk response is 30-60 MB and can take 20s+
to assemble server-side, so the client waits 45s once instead of killing the
response at 10s and re-downloading it. A failed sport does not prevent the
remaining sports from being attempted.

### Scan timing

A sport is fetched only when it has a live event or a kickoff inside its scan
lead (`SPORT_SCAN_LEAD_HOURS` in `worker.py`, following the per-sport alert
lead: NFL 72h, NCAAF 48h, others 24h; `MAX_SCAN_LEAD_HOURS` is the floor).
Alerts are gated per sport to `CONFIG.sport_alert_lead_hours` (NFL 72h,
NCAAF 48h, others 3h) before kickoff, so polling a sport whose next game is
outside its lead spends `/odds` credits on lines that cannot produce an
alert. This is a quota optimization: a sport with no game inside its lead is
logged and skipped. When no sport qualifies, the previous cached scan is
used as a fallback rather than fetching an empty slate.

### Sport alert windows

Prop edges cluster around the first soft-book opener and the moment lineups or
injury reports land: sharp books reprice in seconds while retail books lag
30-120s. `SPORT_PRIME_WINDOWS_ET` in `worker.py` encodes the high-value ET
windows per sport (NBA 10:00-22:00 split into opener/lineup blocks, NHL
11:00-13:00 and 16:00-22:00, NFL Thursday/Friday/Saturday/Monday pre-kickoff
plus the Sunday 10:00-19:45 inactive-list through Sunday-night block, and
college mid-morning through evening). `SPORT_PRIME_WINDOWS_ET_BY_DOW` handles
the day-specific NFL cases.

The static blocks are the opener/lineup heuristic and the fallback. When the
slate is known, `sport_alert_lead_window` adds the exact span that covers every
per-bet alert window for that sport: first kickoff minus `EV_ALERT_LEAD_HOURS`
through last kickoff minus `prestart_guard_minutes`. The effective window is
the union of the static block and that precise lead, so the scan window and the
alert window cannot disagree: a late West Coast tip or a Sunday-night kickoff
is still "in window" instead of falling past a static end time. This aligns
alert timing with scanning without dropping any edge. Because every eligible
alert sits inside its own 3 h lead, every alert is inside the effective window
by construction and gets the `🕒 Window:` tag.

The windows do two things:

- **Scan priority.** When the quota planner can only afford some of the active
  sports, it sorts by `sport_scan_priority` (in a window, or a game inside the
  3h alert lead) so the credits go to the sport that is moving.
- **Activity-weighted pacing.** `QUOTA_ACTIVITY_WEIGHT_BY_ET_HOUR` gives the
  lineup/injury hours a larger share of the daily credit budget and trims the
  overnight hours. The weights are normalised by the cycles left, so the day
  still sums to the same 1,900 usable credits. The old 14:00-16:00 "lull" was
  removed after the +EV log showed NBA/NCAAF edges stay dense there.

Windows never suppress an alert: a qualifying +EV edge still sends whenever it
is inside its own 30 min-3 h pre-kickoff window. Alerts carry a
`🕒 Window: opener` or `🕒 Window: lineup/news` line whenever they are inside
the sport's window, so the bettor knows to execute immediately.

**Polling reality.** The account ceiling is 2,000 credits/day and a
props+fees `/odds` call costs ~1.5, so the hard ceiling is ~1,330 sport-calls
per day. With 3-4 active sports that is a ~3-5 minute average cadence, not the
10-15 second polling suggested for news windows: 10-second polling for 2.5
hours alone would be 900 cycles, or ~5,400 sport-calls at 6 sports. The cron
therefore runs every 15 minutes through the 09:00-11:59 ET college-morning
block (the +EV log shows NCAAB/NCAAF edges are dense there and it used to be
the least-polled part of the day), every 6 minutes through the afternoon,
every 3 minutes during the 17:00-22:00 ET peak, and adds `*/5 11-12` on
Sundays for the NFL inactive-list window.

#### Dynamic polling tiers (cooldown gates)

The cron cadence is still the ticker, but each scan now derives a per-sport
**poll tier** from the live slate countdown and enforces a **cooldown** before
spending `/odds` credits again. State lives in `poll_state.json`
(`last_scanned_at` + per-sport `surge_until`).

- **Crunch** (`0-90 min` before kickoff): cooldown `0s` — scan on every cron tick.
- **Pre-Game** (`90-240 min` before kickoff): cooldown `360s` (6 min).
- **Standard** (`4h-24h` before kickoff, incl. the NFL opener lead): cooldown
  `900s` (15 min).
- **Surge**: when >= 3 distinct player props genuinely move between consecutive
  scans, the sport's cooldown drops to `0s` and its `sport_scan_priority` is
  boosted to the top of the quota plan for a 10-minute surge window. A move must
  be confirmed by at least 2 books on the same side, line and period (a >= 10¢
  like-for-like price shift, or a line-ladder change), so Over/Under, different
  lines and different books are never diffed against each other. Ladder /
  continuous-repricing venues (Kalshi, Novig, ProphetX) are ignored for surge so
  their constant restating does not pin every cycle at the `0s` cooldown; they
  still price the EV consensus.

Sports with no event inside the 24h scan window stay skipped entirely (no Idle
poll added). Surge is strictly quota-gated: it never bypasses
`plan_cycle_budget` or the 600-credit prime reserve; the boost only re-ranks
within the sports the planner already deemed affordable.

### Liquidity and executable odds

`liquidity` is the size available at the quoted price. Only exchange-style
books report it (Novig, ProphetX, Pinnacle); the five sportsbooks do not, so
the `$25` / `$100` NCAAB minimum-liquidity floor cannot gate them. PropLine's
`depth` levels sit *beyond* the quoted price and are returned only for
exchange books. `include_depth` is **off by default in the worker**: requesting
depth makes PropLine assemble order-book ladders on every call, which measured
~1.5s -> ~10s on a small game-line request and ~4s -> 20-32s on a full NBA
request (with gateway 504s), while adding only a few percent to the payload.
The worker's alerts never need those extra levels: top-level `liquidity`
still drives stake caps and exchange capacity, and prop arbitrage uses only the
top level.

For every row the scanner therefore reports two prices: the quoted price used
for the headline EV and eligibility, and the average price fillable for a
`$100` probe stake (`odds_decimal_executable` / `executable_ev_pct`). The top
`liquidity` fills first, then any published depth level; size beyond the last
level is valued at the worst published level and flagged as unmodelled. Alert
selection and ranking use executable EV, so a thin book cannot outrank a deeper
one on a price that cannot be filled. Nothing is newly dropped on liquidity
grounds — eligible alerts are still decided by the quoted EV and the 4.0% floor.

`liquidity_updated_at` is often older than the quote (Novig median ~21 minutes,
ProphetX ~8 minutes), so treat displayed liquidity as indicative rather than
a live order book.

#### Exchange fill checks

Before any +EV or arbitrage alert is sent, exchange legs (ProphetX and Novig)
must prove they can absorb the bet:

- **+EV:** the required stake is full Kelly on bankroll and net odds (bounded
  only by the $300 single-bet limit, not the 1% display cap). It is shown on the
  alert as **Min Bet**.
- **Arbitrage:** the required stake is the exact hedge stake already computed
  for that leg after the $300 total/per-leg caps.

An exchange with no reported `liquidity`, or with required stake above
`liquidity * 0.85` (`liquidity_buffer_multiplier`, headroom for race conditions),
is excluded from alerts and from the cache. Sportsbooks are unaffected because
their fills are not size-limited in the feed.

Fees are applied to the odds before any EV or arbitrage math. ProphetX charges
2% of net winnings on pre-game straight contracts (`net_decimal_odds` subtracts
it from profit); Novig charges nothing on pre-game straights, so its fee entry
is 0. Its 0.06 × P × (1−P) taker fee applies only to live/futures markets, which
this scanner never requests. Arbitrage cards show the net odds and label the
leg "net of exchange fee" when a commission was applied.

## Run on Windows

From this directory:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
streamlit run app.py
```

The app opens at `http://localhost:8501`. Add your API key in the sidebar's
masked **PropLine API key** field, or configure one or two keys in the server
environment before starting the app. The cron worker uses the dual-key
variables `PROPLINE_API_KEY_1` and `PROPLINE_API_KEY_2` and falls back to the
legacy `PROPLINE_API_KEY` when the numbered keys are absent. A server-configured
key is never put in a browser-side widget. Get a free key at
https://prop-line.com. Select sports and schedule, choose betting venues, then
click **Scan odds**. The app displays remaining daily quota when PropLine
includes it in the response headers.

The app is locked unless `APP_ACCESS_PASSWORD` is configured with at least 16
characters. Set a long, random shared passphrase and give it only to people
you intend to invite. In PowerShell, set both values before running Streamlit:

```powershell
$env:APP_ACCESS_PASSWORD = "your-long-random-shared-passphrase"
$env:PROPLINE_API_KEY = "your-key"
```

For Streamlit Community Cloud, add these values to the app's **Settings >
Secrets** instead of committing them:

```toml
APP_ACCESS_PASSWORD = "your-long-random-shared-passphrase"
PROPLINE_API_KEY = "your-key"
```

The passphrase grants access to the shared app and shared bet database; it does
not create separate private accounts for each friend. Rotate the passphrase if
you need to revoke access.

The free tier allows 1,000 requests per day per key, so the two-key account
caps at 2,000/day. A `/odds` scan costs more than one credit once player props
and `includeFees=true` are requested (production headers show ~1.5 credits per
sport call), and `quota_credits_per_odds_call` budgets for that. Re-scan only
when you want a refreshed snapshot; responses are not polled in the background.

The worker rotates the two keys by UTC half-day: `PROPLINE_API_KEY_1` is primary
from 00:00-11:59 UTC and `PROPLINE_API_KEY_2` from 12:00-23:59 UTC. It records
`X-Daily-Remaining`, `X-Daily-Used`, and `X-Daily-Reset` per key (only a
non-reversible key fingerprint is stored) in `quota_state.json`. Before any
request it plans the cycle in *credits*: the remaining count is capped at the
2,000/day account budget, `quota_prime_reserve_requests` (600) is held back
during the 12:00-17:00 ET ramp, and what is left is spread over the cron cycles
until the 00:00 UTC reset. The planner then trims the sport list so the two
keys last the whole day instead of being exhausted by ~20:00 UTC. A key is only
skipped once it reports zero; a 429 whose `Retry-After` runs to the reset is
persisted as zero. Off-season sports with no game in the next 24 hours are
skipped so they do not consume a credit.

## Cron worker

`worker.py` is a standalone one-shot pipeline for a local machine or VPS. It
reads credentials from the environment or a local `.env` file, makes one bulk
request per active sport, writes `cached_odds.json` and `alert_history.json`
atomically (`.tmp` plus `os.replace`), and stores scans/bets in `data/bets.db`
using SQLite transactions. It does not commit or push to Git, so it can run
outside version control on a schedule:

```cron
# Times are America/New_York. Keep in sync with QUOTA_CRON_CYCLES_PER_ET_HOUR
# and EXTRA_CRON_CYCLES_PER_ET_HOUR_BY_DOW in worker.py, which use this
# cadence to pace daily quota spend.
#
# IMPORTANT: Debian/Ubuntu cron schedules entries against the *system* time
# zone. A `TZ=` line only sets the job's environment, it does not change when
# the job fires. Set the host to ET once, otherwise the whole table runs on
# UTC (five hours early in winter):
#   sudo timedatectl set-timezone America/New_York
TZ=America/New_York
*/30 1-8  * * *  cd /opt/carolina-odds-edge && /usr/bin/flock -n /tmp/odds_worker.lock timeout 300 /opt/carolina-odds-edge/.venv/bin/python -u worker.py >> worker.log 2>&1
*/15 9-11 * * *  cd /opt/carolina-odds-edge && /usr/bin/flock -n /tmp/odds_worker.lock timeout 300 /opt/carolina-odds-edge/.venv/bin/python -u worker.py >> worker.log 2>&1
*/5  11-12 * * 0 cd /opt/carolina-odds-edge && /usr/bin/flock -n /tmp/odds_worker.lock timeout 300 /opt/carolina-odds-edge/.venv/bin/python -u worker.py >> worker.log 2>&1
*/6  12-16 * * * cd /opt/carolina-odds-edge && /usr/bin/flock -n /tmp/odds_worker.lock timeout 300 /opt/carolina-odds-edge/.venv/bin/python -u worker.py >> worker.log 2>&1
*/3  17-21 * * * cd /opt/carolina-odds-edge && /usr/bin/flock -n /tmp/odds_worker.lock timeout 300 /opt/carolina-odds-edge/.venv/bin/python -u worker.py >> worker.log 2>&1
*/5  22,23,0 * * * cd /opt/carolina-odds-edge && /usr/bin/flock -n /tmp/odds_worker.lock timeout 300 /opt/carolina-odds-edge/.venv/bin/python -u worker.py >> worker.log 2>&1
```

Use `flock` and `python -u` together: `flock` keeps two scans from running at
once, and `-u` keeps the log readable if a run is ever killed. A manual
`--dry-run` should take the same lock, otherwise it competes with a cron scan
for memory on a small VPS:

```bash
cd /opt/carolina-odds-edge && flock -w 300 /tmp/odds_worker.lock \
  .venv/bin/python -u worker.py --dry-run
```

Required environment variables:

```dotenv
PROPLINE_API_KEY_1=first-key
PROPLINE_API_KEY_2=second-key
TELEGRAM_BOT_TOKEN=123456:bot-token
TELEGRAM_CHAT_ID=-1001234567890
```

Optional variables include `WORKER_MIN_EV_PCT` (default `4.0`),
`WORKER_MAX_EV_PCT` (default uncapped; set to `none` or leave unset),
`WORKER_OFFSEASON_SPORTS` (comma-separated sport labels), `QUOTA_STATE_FILE`,
`CACHED_ODDS_FILE`, `ALERT_HISTORY_FILE`, `BETS_DB_PATH`, and
`DISCORD_WEBHOOK_URL` (optional fallback if Telegram is not configured). Run
`python worker.py --dry-run` to print alerts without sending them, or
`python worker.py --send-guide` to post the onboarding message.

If a Telegram group is upgraded to a supergroup, its numeric chat ID changes and
every send fails with HTTP 400 `group chat was upgraded to a supergroup chat`.
The error includes the new ID in `parameters.migrate_to_chat_id`; update
`TELEGRAM_CHAT_ID` to that value. `getChat` still answers for the old ID, so
confirm delivery with a real `sendMessage`, not `getChat`.

The +EV worker floor is 4.0% with no upper cap; large edges stay alertable and
still carry the existing high-EV "verify" flag. Kelly stakes are reported in
0.25u increments (1u = 1% of bankroll). Arbitrage alerts show both legs, venue,
odds, stake, locked payout, and player-prop details when applicable; an
opportunity is only alerted when its rounded stakes still guarantee at least
$10.00 in profit.

## Calculations and scan quality

- Free-tier PropLine enrichments (opt-in via `CONFIG.include_depth`,
  `include_book_ids`, `include_links`) can attach order-book depth, native book
  ids, and bet links without extra quota. Depth is off in the worker because
  assembling it server-side is the main cause of slow scans and timeouts; turn
  it on for a manual app scan when you want multi-level exchange depth.
- Totals are grouped by line, period, and team. A game total is never compared
  with either team's total; team-total rows show the team in the market label.
- Duplicate market generations use the newest `last_update`. Outcomes whose
  `last_seen_at` predates that market update are excluded as no longer offered.
- Pulled markets are excluded: PropLine marks a market `suspended_at` when that
  book removed it pregame (late scratch or dropped market type) and keeps
  returning the last quoted legs, which are not a live price. Bookmakers flagged
  `pregame_only` are excluded too, because on a live event their prices are the
  frozen last pregame quote.
- Player-prop quotes for players on the injury report (out/doubtful/
  questionable, cached 1h) or listed as bench/inactive in the free-tier
  lineups feed (NBA/NFL/NHL, cached 1h, fail-open) are dropped before
  scanning, so a prop on a player who will not play can never alert.
- Fair probability comes from an OddsJam custom-formula style sharp blend: each
  sharp book (Pinnacle, Kalshi, Polymarket US, Novig) is multiplicative-devigged
  at the exact same sport, event, market, period, line, team scope, and
  selection, and the fair probabilities are blended with
  `mainline_sharp_weights` renormalized over the books passing the freshness
  (300s) and vig gates (Pinnacle overround ≤ 1.06, exchanges ≤ 1.035). The
  blend is usable when Pinnacle is among the passing books or at least two
  sharp books pass without it; Kalshi/Polymarket US game lines are parsed as
  `reference_only` inputs to the blend and can never be alert or arbitrage
  targets. Spreads must have opposite matching signed points; totals must have
  matching points. Optional line-adjusted rows are disabled by default; when
  enabled, the scanner first interpolates between bracketing Pinnacle lines
  and otherwise uses a configured per-sport normal distribution model. It
  never extrapolates interpolation beyond Pinnacle's quoted range and always
  enforces the maximum line difference.
- Pinnacle snapshots (for CLV) still remove vig with the power method by
  default, and the shared `scanner_config.py` config supports `power`,
  `shin`, or `multiplicative` for them, alongside the interactive board
  minimum EV (2%), the split freshness windows
  (`api_max_age_seconds` 60s, `max_quote_age_seconds` 300s),
  maximum Pinnacle overround (1.06), bankroll/Kelly caps, and line-adjusted
  controls. The automated worker uses a separate 4.0% floor (`worker_min_ev_pct`)
  and no upper cap (`worker_max_ev_pct = None`). Line
  adjustments default off, with `max_line_diff` set to 1.5 points and their
  Kelly fraction defaulting to half the exact-match fraction. The configured
  football model adds 4- and 2.5-percentage-point adjustments when spreads
  cross 3 and 7, respectively. If the feed has no explicit mainline marker,
  the model infers the mainline from the Pinnacle line whose fair probability
  is closest to 50% (ties use lower overround). Per-sport standard deviations
  are starting assumptions in config; validate them against line-adjusted CLV
  before enabling the feature.
- Quotes older than the configured age, markets over the overround limit, and
  already-started events are excluded. The worker also treats an event as
  started `prestart_guard_minutes` (default 30) before its advertised kickoff,
  because provider clocks are sometimes late: Florida Atlantic vs South Florida
  was listed at 3:00 PM ET when the real kickoff was 2:30 PM, so an alert fired
  26 minutes into the game. Rows with EV above 15% remain visible
  with a `verify` flag. Each scan reports fetched/kept counts, drop reasons,
  and the minimum, median, and maximum EV. Reported venue liquidity below the
  configured `min_liquidity_dollars` threshold is excluded; the default is
  `$25` (`$100` for NCAAB), and quotes without a liquidity value are not
  filtered. The same floor gates player-prop alert targets (and arbitrage
  legs must fit inside their reported size; see below). PropLine only reports
  `liquidity` for its exchange books (Novig, ProphetX) and Pinnacle, so the
  floor cannot gate DraftKings, FanDuel, BetMGM, Fanatics, or theScore Bet —
  their only cap is the betting rules and the stake limits below.
- For non-push lines, EV is `(decimal odds * fair probability - 1) * 100`.
  For whole-number spread/total lines, the model estimates win, lose, and push
  probabilities and uses `win_p * (decimal odds - 1) - lose_p`; a push returns
  the stake. The table shows those probabilities for each opportunity.
- Alt-line ladders are reduced to the highest-EV rung for each event, market
  type, period, team scope, and selection.
- Arbitrage chooses the best compatible price pair among selected venues in the
  same event, market, and period. It requires exactly two outcomes, different
  venues for the two legs, and opposite signed points that sum to zero on the
  same absolute spread line (for example Home +4.5 against Away -4.5). Alternate
  lines that quote the same sign for both teams are separate wagers, not
  opposite sides, and are never paired. Three-way moneylines (including a draw)
  are ignored even when the draw quote is missing, and totals must be the same
  line's Over and Under. NCAAB additionally requires main lines only, a $100
  liquidity floor, and excludes player props from arbitrage. Pinnacle is a
  reference only and is excluded from every arbitrage leg, even if a feed
  payload or manual input includes it. Player props match on event, market,
  player (ID, or normalized name when the ID is missing), and identical line;
  props without any player identity are ignored, selections must be Over and
  Under, and one-way milestone outcomes such as `30+` are ignored. Started or
  completed events never arbitrage, and every leg must fit inside its
  reported liquidity at the quoted price (unreported size never blocks).
  Arbitrage is
  filtered by a $10.00 minimum guaranteed
  profit at the configured stake: after whole-dollar rounding, the opportunity
  is shown only when the minimum leg payout still clears the total stake by at
  least $10.00. The worker additionally keeps each leg at or below $300 and
  caps the total stake at $300.
  PropLine filters the API response with `api_max_age_seconds` (60s), while the
  scanner rejects locally stale quotes using `max_quote_age_seconds` (300s).
  The 300s gate applies uniformly to mainline +EV, the sharp blend, player-prop
  consensus/targets, and arbitrage; untimestamped quotes are kept (fail-open).
  The two are deliberately separate: PropLine's `last_update` values are
  typically 2-5 minutes old, so a 60s local window discarded ~97% of quotes
  and hid real opportunities, while raising the API-side window only increased
  payload size and memory. The UI snapshot does not auto-refresh; scan again
  before acting.
  Stake allocations use the selected whole-dollar rounding increment; the app
  recalculates and displays only opportunities whose rounded stakes still
  guarantee a positive return.
- Kelly uses `f = (fair probability * decimal odds - 1) / (decimal odds - 1)`,
  then applies the selected fractional-Kelly multiplier. Each suggestion is
  capped at 1% of bankroll per bet and 3% per event, and rounded down to cents.
  Kelly remains sensitive to probability errors and does not remove betting risk.
- Pinnacle-reference opportunities and eligible Pinnacle market snapshots are
  logged locally in `data/bets.db`. After an event starts, the app calculates
  CLV against the latest stored pre-kickoff Pinnacle fair probability for the
  same selection. Exact-match and line-adjusted rows are stored and displayed
  in separate CLV buckets; adjusted rows estimate the close at the venue's
  line from same-scan Pinnacle snapshots. This is an observed close estimate,
  not an official closing line; scan near kickoff for more useful CLV data.
- To track a wager you actually placed, use **Log** beside a +EV row or
  **Log placed arbitrage** on an arbitrage card, then confirm the actual odds
  and stake. Arbitrage legs are saved as separate tracker rows in one
  transaction; uncheck any leg you did not place. Grade each placed leg after
  the event to update net profit and ROI. These actions record bets only; they
  do not place wagers. Manual entry remains available for bets not shown by a
  scan.

The app cannot ensure a quote is still available or that every leg is accepted.
Arbitrage calculations exclude limits, rejected wagers, price movement, fees,
and settlement-rule differences. Exchange fees and bid/ask spreads are not
deducted from +EV calculations. Verify prices, fees, and market rules at each
venue before acting.

PropLine's odds feed supplies `price` as American odds. The app keeps that
source price and converts it once to decimal odds for EV and arbitrage math.
Where PropLine provides exchange liquidity and its update time, these are
retained with the quote. Liquidity does not cap the suggested arbitrage stake,
and exchange fees are not included. Underdog's source price is used as
provided; its payout multiplier is metadata and is not applied a second time.
