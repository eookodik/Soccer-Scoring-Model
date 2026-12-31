# Model rules and data contracts

## Structured feeds only

No HTML scraping or anti-bot token forging. The historical scraper entry point
delegates to the same production pipeline.

**Understat** (`/getLeagueData/{league}/{season}` JSON; EPL, La Liga, Serie A,
Bundesliga, Ligue 1) supplies per-match xG, xGA, PPDA, OPPDA (`ppda_allowed`) and
deep completions for/allowed. PPDA is summed passes divided by summed defensive
actions. Data is cached in `results/understat_cache.json`, reused for 6 hours and
as a flagged outage fallback for up to 7 days.

**ESPN** completed-match statistics supply shots on target for/against and goals.
EFL Championship, Primeira Liga, Champions League and Understat outages use these
plus the market-implied total where rates are missing. Each match logs and exports
`tactical_source` and `tactical_signals`.

**Not available:** progressive passes (PrgP), passes into the penalty area (PPA)
and shot-creating actions (SCA). FBref lost its Opta data in January 2026,
FotMob's match endpoints require signed requests, and ESPN does not publish them.
They are listed in `unavailable_metrics`, never estimated or substituted.
Box entries are represented only by Understat deep completions.

The Odds API supplies the next 96 hours of fixtures and totals. Both bulk and
per-event alternate queries specify **`bookmakers=fanduel,draftkings`**. The best
available quoted price per side and line is selected, with FanDuel breaking ties.
No synthetic prices or sharp-book inputs are used. A two-sided same-book market
can supply a de-vigged implied total only when team rates are insufficient.

FPL `https://fantasy.premierleague.com/api/bootstrap-static/` supplies every EPL
squad player's status, next-round chance, minutes, starts, xG/90, xA/90, xGI/90,
xGA/90, saves and actual goals conceded. Save fraction is saves divided by saves
plus actual goals conceded when both exist and the denominator is nonzero.
Next-round chance is retained for audit; the explicit status weights below
govern the adjustment, not an invented injury probability.

ESPN public JSON standings, teams, schedules, scoreboards, rosters, athlete
statistics and match summaries cover EPL, EFL Championship, La Liga, Bundesliga, Serie A, Ligue 1,
Primeira Liga and Champions League. Athlete statistics references are followed
only on ESPN API hosts; otherwise the public athlete stats endpoint is queried.
All roster players, including unavailable players, are retained. Goalkeeper
save percentage is taken from the feed or calculated from saves/goals conceded.
Per-90 rates are read directly or calculated from explicit totals and minutes.
Missing fields are `null`, **never zero-filled or relabeled goals/assists as xG/xA**.

**Coverage limitation:** these public ESPN feeds do not guarantee injuries,
player xG/xGA, expected goals for every historic match, or pressing/low-block
statistics for every league. An adapter cannot manufacture that coverage.
Unavailable squad/player/style data is flagged in JSON; its adjustment is
neutral where the necessary comparison cannot be made. A roster's omission
of an injury is not evidence that the squad is fully fit.

ESPN match summaries supply expected goals where published; completed-match
team statistics are cached in `results/match_metrics.json` to avoid repeatedly
fetching an entire season. Standings and completed schedules supply an
explicitly flagged `GOALS_BASED_ESTIMATE` when complete shot-derived xG history
is unavailable. Future, non-final and extra-time games are excluded from form.
If schedule history is incomplete, season standings remain usable and
`HORIZON_DATA_INCOMPLETE` is flagged. If a venue has no matches, the season's
overall rate is used.
If either team's season rates are unavailable, a same-book Over/Under 2.5 quote
is normalized to remove vig and inverted through the model to estimate the
match total. The split uses the known team's venue attack/concession ratio,
or an even split if neither team is known. Squad and style adjustments are not
applied to this market-derived total. `MARKET_IMPLIED_ESTIMATE` identifies this
less independent estimate; it is not evidence of an independently calibrated
edge. If neither sufficient team rates nor a two-sided quote exist, probabilities
remain unavailable. Data-source and missing-style notices are logged.

Successful team rates are cached by league/season for at most 30 days.
Season-only refreshes do not renew the timestamp of cached rolling rates.
Old scraped xG caches are not accepted. Squad data is fetched fresh each run;
the previous snapshot is used only to detect returns, not to claim current
availability. Transient 429/5xx errors receive bounded retries respecting
Retry-After; failures warn without bypassing restrictions. Bulk odds failures
abort publication rather than publishing an apparently successful empty slate.

## Continuous goal expectations

For each team and each direction (creation/concession), the base rate is:

`0.55 * last-5 overall rate + 0.45 * season home/away rate`,

using xG where published (Understat or complete ESPN history) and goals otherwise.
If one term is missing, the other is used; a missing venue split uses the season rate.
Home base lambda averages home creation with away concession; away base lambda
averages away creation with home concession.

Regular starters are inferred by starts then minutes in a 1/4/4/2 positional
allocation unless explicitly identified as regular starters. ESPN's structured
XI, when available within two hours of kickoff, identifies incoming players.
Replacements are matched one-to-one within position, preferring explicit
replacement IDs, confirmed incoming starters, specific role, then starts/minutes.
Another regular starter is not also counted as a replacement. Without a
confirmed XI the replacement is a **projection**, not an asserted team-sheet fact.
An unlogged or zero-minute incoming youth player's rates use the squad's
minutes-weighted position baseline. The baseline and missing comparisons are
flagged and exported.

For forwards/creators, the adjustment is the sum of
`weight * (replacement xGI/90 - starter xGI/90)`, bounded per team to
**[-0.45, +0.10] goals**. Injured/out and suspended players weigh 1.0; doubtful
players weigh 0.5. Explicitly unavailable players also weigh 1.0. Unknown status
does not imply an absence.

For defenders, the opponent's adjustment is
`weight * 0.25 * (replacement xGA/90 - starter xGA/90)`.
The 0.25 share prevents treating a defender's team-level concession rate as an
entire independent team defense. Goalkeepers combine this component and
`4 * (starter save fraction - replacement save fraction)` with equal weight
when both exist (use the available component otherwise). Four is the reference
shots-on-target exposure, not a measured match-specific shot count.
The aggregate defensive adjustment is bounded to **[-0.25, +0.35] goals**.
Returning starters reverse the comparison, improving or worsening the
opposition's expectation according to their relative ability. Returns require
a previous unavailable status observed within seven days and remain marked
for seven days; historical rates are not claimed to be causal injury effects.

The tactical multiplier is `exp(interaction)`, with:

- creation `c = tanh((attack rate - 1.4) / 1.4)` and opposing vulnerability
  `v = tanh((opponent concession rate - 1.4) / 1.4)`;
- open-play signal `o = tanh((open-play chances/90 - 8) / 8)`;
- each pressing signal `p = tanh(published pressing intensity)`;
- opposing low-block signal `b` constrained to [0, 1];
- `interaction = 0.06*c*v + 0.04*o*v + 0.04*p*opposing_p
  - 0.08*b*(1 + max(0, -attacking replacement delta))`.

Missing published style signals contribute zero, with a coverage flag.
Thus high creation against vulnerability and mutual pressing can boost rates,
while a low block suppresses a depleted attack. These are transparent heuristic
coefficients, not claimed fitted/calibrated effects.

Final lambda is base lambda times the tactical multiplier, plus own attacking
and opposing defensive replacement deltas, with a numerical floor of 0.01.
**Only postponed/cancelled fixtures are hard-blocked.** Missing XIs, weak attacks,
competition stage, style and injuries are never binary kill switches.
An event without sufficient team rates stays exported with null probabilities
and its composite score treats probability and edge as neutral, rather than inventing a model. Match status is flagged unverified
when a unique ESPN fixture cannot be matched.

## Dixon-Coles probabilities and decisions

The joint score distribution is the product of the two Poisson probabilities
with the standard Dixon-Coles corrections at 0-0, 0-1, 1-0 and 1-1, using rho
-0.11 constrained to its nonnegative-probability range for the current lambdas.
Under 2.5 is the exact sum of the six scores with total at most two;
Over 2.5 is its complement. There is no truncated grid or lost-tail
renormalization. Standard Dixon-Coles corrections cancel for 2.5 totals
(all four corrected cells are below the line). This is a Dixon-Coles
low-score dependence model, not an additional shared-goal bivariate parameter.

`edge_pct = 100 * (model probability - raw American-odds implied probability)`.
Only Over 2.5 and Over 3.5 are evaluated, independently, at their quoted prices.
Every market gets a 0-100 composite score; there are no price, probability,
edge or missing-feed gates.

| Component | Weight | 0-100 mapping |
|---|---:|---|
| Win probability | 30% | 30% -> 0, 80% -> 100, linear |
| Edge | 25% | `50 + 5 * edge_pct`, clipped |
| Tactical | 30% | mean of both attack-vs-defense matchups |
| Price | 15% | 100 at even money or better, 40 at -200, 0 from about -350 |

The tactical score averages whichever signals exist on both sides of a matchup:
box entries (deep completions for/allowed), xG/xGA, PPDA/opposing OPPDA, shots on
target for/against, and goals (only without xG). An unavailable component scores
a neutral 50. These are heuristic, uncalibrated mappings.

| Composite | Decision |
|---|---|
| >= 75 | PLAY (TOP PRIORITY) |
| 65 to < 75 | PLAY (STRONG LEAN) |
| 58 to < 65 | PLAY (LEAN) |
| < 58 | PASS |

Because nothing is vetoed, a heavily juiced, slightly negative-edge or unpriced
market can still reach a PLAY tier. Check the Odds and Edge columns.
Only postponed/cancelled markets are forced to PASS and excluded from ROI.
No new parlay tickets are published. Previously published tickets remain in the
legacy report.

## Performance

`results/history_log.csv` is append-only, with every supported evaluated market,
including PASS, missing prices, missing team data and blocked events.
The first run seeds it from the latest reliably timestamped pre-kickoff
`soccer_history.jsonl` snapshots. Historical 2.5 recommendations keep their
original classification (including published parlay legs as PLAY); events
without a 2.5 recommendation become historical Over 2.5 PASS observations.
Excluded historical markets remain in existing archives but are not newly logged
or included in the PLAY/PASS scorecard. No old recommendation is reclassified
using today's thresholds, and records without reliable publication times from
`daily_market_log.csv` are not fabricated into graded history.

Scorecards select the latest pre-kickoff evaluation per event/line. Historical
and new models are combined, so historical performance is **not** a backtest
of the upgraded model. Scores come from ESPN regulation results cached in
`soccer_scores.json`. Missing/ambiguous results, extra time and abandoned games
remain pending. PLAY and PASS use one-unit hypothetical stakes per priced
evaluation; PASS units/ROI are counterfactual, not placed bets. Unpriced entries
are counted separately and excluded from win rate and ROI. Win rate excludes
pending/pushes; ROI divides net units by settled stakes. A cancelled/postponed
evaluation is excluded from settlement. Refreshes cannot double-count a market.

The existing `soccer_history.jsonl`, score cache and legacy
`SOCCER_PERFORMANCE.md` remain available; the latter also retains prior
Over 3.5 picks and published parlays. The legacy report treats TOP PRIORITY,
STRONG LEAN and priced LEAN selections as straights, grouped by kickoff ET date, with
parlay-only legs excluded from its straight bucket. Published tickets are
deduplicated at first publication by ET publication date and event/line legs.
A loss settles a ticket; pushes remove legs; unresolved tickets stay pending.
Listed mixed-book ticket prices are indicative products, not verified wagers.

## Output

`results/README.md` contains the performance scorecard followed by tables grouped
by kickoff ET date and league, ordered by kickoff time within each table.
Competition labels follow the fixture's Odds API sport, not team names; clubs
can change divisions between seasons. Championship fixtures are fetched and
graded separately from EPL fixtures.
Each reason is a compact
single line and does not repeat displayed projection, probability or edge values.

`results/daily_slate.json` schema version 2 contains:

- `generated_at` (UTC), `generated_at_et`, `slate_count` and `pick_count`;
- `matches`: all evaluated matches, with lambdas, status, flags, squads, raw
  team metrics, replacement audit details, tactical multipliers and supported markets;
- `evaluations`: Over 2.5 and Over 3.5, with `target_line`, `composite_score`, `score_components`,
  `tactical_source`,
  `selected_odds`, `model_prob` (fraction), `win_pct`, `edge_pct` (percentage
  points), `push_prob`, `tier`, `decision` (`PLAY` or `PASS`), `blocked` and `reason`;
- `picks`: PLAY markets, with legacy `decision` tier labels for existing consumers;
- `full_board`: compatibility alias of `matches`; `parlays`: empty for new runs.

The same payload is written atomically to the legacy `soccer_slate.json` path.
JSON retains unrounded numbers and uses `null`, never NaN.
Each evaluation and history row records its `data_source` (`live_run`,
`historical_snapshot` or `saved_snapshot_reevaluation`).
The checked-in export is a re-evaluation of a saved snapshot, **not a live
refresh**: prices may have changed and alternates not saved in that snapshot
cannot be reconstructed. Its provenance and coverage flags identify those gaps.
A production run with `ODDS_API_KEY` and network access replaces it with fresh
structured feeds.
