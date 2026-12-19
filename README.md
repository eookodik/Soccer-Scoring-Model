# Soccer-Scoring-Model

The 96-hour slate prefers FanDuel totals, falling back per line to DraftKings,
BetMGM, then Pinnacle. Displayed prices identify their bookmaker; a missing
Over 2.5 or Over 3.5 price is marked `PASS — Odds Unavailable`, rather than
evaluated against an invented line. Alternate totals are fetched per event.

Over 2.5 lines from -200 through -350 with projected xG of at least 3.25 and
win probability of at least 65% are parlay-only, not straight picks. Core
two- and three-leg parlays and the full qualifying slate rank unique matches
by model probability. Each ticket's combined odds multiply the listed prices;
mixed-book prices are indicative and may not be available on a single ticket.
The same match may appear in multiple tickets, but not twice in one ticket.
Over 3.5 at -150 or better, projected xG of at least 3.65, and probability
of at least 55% is a strong lean, or top priority at an edge of at least 4%.