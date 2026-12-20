# Soccer-Scoring-Model

The 96-hour slate prefers FanDuel totals, falling back per line to DraftKings,
BetMGM, then Pinnacle. Displayed prices identify their bookmaker; a missing
Over 2.5 or Over 3.5 price is marked `PASS — Odds Unavailable`, rather than
evaluated against an invented line. Alternate totals are fetched per event.

Over 2.5 requires projected xG of at least 3.10 and probability of at least
61%. At -240 or better it is a straight (top priority at 3.35 xG); prices
from -241 to -360 are parlay-only; steeper prices are passed. Over 3.5 is a
straight at -185 or better, 3.65 xG and 55% probability, with top priority at
3.90 xG. Stalemate and sharp-under signals remain visible as risk flags, not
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

The original xG/Poisson and market blend remain in place. After the existing
projection, an optional adjustment of at most ±0.25 total xG is split between
teams in their existing ratio, before calculating the Poisson probabilities.
For each team, the last five completed Understat league matches supply three
shot-derived proxies: shots with xG ≥ 0.35 per match (not an official big
chance), shots inside the penalty box per match (normalized X ≥ 0.843 and
0.211 ≤ Y ≤ 0.789), and the fraction of matches with a team goal from a shot
in minutes 0–45 (excluding later stoppage-time entries and own goals). The
signals compare the two-team sums to 3, 16, and 1 respectively; each normalized
deviation is clamped to ±1 and contributes at most one third of the bound.
These heuristic baselines are not calibrated betting edges. Missing data for
either team produces no adjustment and a `TACTICAL_DATA_UNAVAILABLE` flag.

Within two hours of kickoff, ESPN's match summary is checked for 11 starters
per team. The top two Understat league goal scorers with at least three goals
are compared with those lineups; an unmatched name is flagged as a *possible*
absence, not proof of injury or exclusion. Name differences between providers
can cause false flags. Missing matchups, lineups, or scorer data are flagged;
lineup flags never change xG or automatically exclude a pick. The scheduled
workflow runs three times daily and does not guarantee a final XI check for
every kickoff.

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