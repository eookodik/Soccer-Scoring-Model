# Soccer-Scoring-Model

The 96-hour slate prefers FanDuel totals, falling back per line to DraftKings,
BetMGM, then Pinnacle. Displayed prices identify their bookmaker; a missing
Over 2.5 or Over 3.5 price is marked `PASS — Odds Unavailable`, rather than
evaluated against an invented line. Alternate totals are fetched per event.

Over 2.5 requires projected goals of at least 2.95 and probability of at least
60%. At -240 or better it is a straight (top priority at 3.35); prices
from -241 to -360 are parlay-only; steeper prices are passed. Over 3.5 is a
straight at -185 or better, 3.40 projected goals and 50% probability, with top priority at
3.90. A clearance with an unavailable or unsuitable price remains on the board
but is not a pick. Stalemate and sharp-under signals remain visible as risk flags, not
automatic exclusions.

The pure Over 2.5 parlay uses the top three to eight qualifying matches by
projected xG, without adding passes as fillers. The mixed parlay uses qualifying
Over 2.5 selections with at least 68% probability and qualifying Over 3.5
selections with at least 3.75 xG, when at least three matches qualify. Both
require leg prices from -360 through -185, inclusive, and cap tickets at eight
distinct matches. The mixed parlay uses Over 3.5 when both lines from the same
match qualify. Combined odds multiply listed prices; mixed-book prices are
indicative and may not be available on a single ticket.

## Tactical and lineup checks

ESPN standings provide season goals for and against; completed ESPN scoreboard
matches provide home/away rates and the most recent six matches (or all matches
when fewer than six have been played). Each venue-specific attacking and
defensive rate is blended 60% season venue rate and 40% recent overall rate.
If a team has not yet played at that venue, its overall season rate is used.
The home and away goal expectations are the averages of the corresponding
attack and opposing defense rates. Dixon-Coles probabilities use those rates
without bookmaker input. The displayed `Proj xG` is a goals-based expected
total, not shot-derived xG. Missing or incomplete team data yields unavailable
projections, a pass, and `TACTICAL_DATA_UNAVAILABLE`, not a market estimate.

Within two hours of kickoff, ESPN's match summary is checked for 11 starters
per team. ESPN standings do not provide individual top scorers, so key-attacker
checks are flagged unavailable even when lineups are present. Missing matchups,
lineups, or scorer data are flagged;
lineup flags never change xG or automatically exclude a pick. The scheduled
workflow runs three times daily and does not guarantee a final XI check for
every kickoff. Its 19:15 UTC run is 2:15 PM Eastern in standard time and
3:15 PM Eastern during daylight saving time.

After publishing, the workflow sends a `model-updated` repository dispatch to
Cross-Sport-Parlay-Builder. Configure the `GH_PAT` Actions secret with access to
that repository and its contents (write) permission. The default `GITHUB_TOKEN`
is normally limited to this repository; if it cannot dispatch and `GH_PAT` is
absent, the workflow warns. A failed dispatch with `GH_PAT` fails the workflow.

## Performance

Each successful run appends timestamped pre-kickoff snapshots to
`results/soccer_history.jsonl`, including passes and published tickets, and
updates `results/SOCCER_PERFORMANCE.md`. ESPN scoreboard results are matched
by league, team names and kickoff time and cached in `results/soccer_scores.json`.
Unmatched names, incomplete games, extra time and provider failures stay
pending; a warning is printed and the next run retries. The scorecard explains
its daily grouping, deduplication, one-unit ROI, and historical limitations.
Older market logs and the current pre-upgrade slate lack reliable publication
history and are not backfilled as graded results.