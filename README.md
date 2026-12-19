# Soccer-Scoring-Model

The 96-hour slate prefers FanDuel totals, falling back per line to DraftKings,
BetMGM, then Pinnacle. Displayed prices identify their bookmaker; a missing
Over 2.5 or Over 3.5 price is marked `PASS — Odds Unavailable`, rather than
evaluated against an invented line. Alternate totals are fetched per event.

Over 2.5 requires projected xG of at least 3.10 and probability of at least
61%. At -240 or better it is a straight (top priority at 3.35 xG); prices
from -241 to -750 are parlay-only. Over 3.5 is a straight at -185 or better,
3.65 xG and 55% probability, with top priority at 3.90 xG. Stalemate and
sharp-under signals remain visible as risk flags, not automatic exclusions.

The pure Over 2.5 slate includes every qualifying line when at least three
matches qualify. The mixed parlay uses qualifying Over 2.5 selections with at
least 68% probability and qualifying Over 3.5 selections with at least 3.75
xG, when at least two matches qualify. It uses Over 3.5 when both lines from
the same match qualify. Combined odds multiply listed prices; mixed-book prices
are indicative and may not be available on a single ticket.