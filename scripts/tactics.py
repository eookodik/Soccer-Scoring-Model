"""Understat team metrics and tactical mismatch scoring. Missing metrics stay missing."""

import json
from datetime import timedelta

import requests

try:
    from . import feeds, model, scorecard
except ImportError:
    import feeds
    import model
    import scorecard

UNDERSTAT = "https://understat.com"
UNDERSTAT_LEAGUES = {"eng.1": "EPL", "esp.1": "La_liga", "ita.1": "Serie_A",
                     "ger.1": "Bundesliga", "fra.1": "Ligue_1"}
# No verified free feed publishes these (FBref lost its Opta data in January 2026).
UNAVAILABLE_METRICS = ("progressive_passes_per90", "passes_into_penalty_area", "shot_creating_actions")

# (label, attacking metric, range, opposing defensive metric, range); ranges map to 0-100.
SIGNALS = (
    ("box-entry", "deep_for", (3, 11), "deep_against", (3, 11)),
    ("xG", "xg_for", (.8, 2.2), "xg_against", (.8, 2.2)),
    # Low PPDA means intense pressing: attacker presses, defender is pressed (OPPDA).
    ("pressing", "ppda", (18, 7), "oppda", (18, 7)),
    ("shots-on-target", "sot_for", (2.5, 6.5), "sot_against", (2.5, 6.5)),
    ("scoring", "goals_for", (.7, 2.3), "goals_against", (.7, 2.3)),
)


def _team_metrics(history):
    rows = []
    for match in history:
        row = {"date": str(match["date"]), "venue": {"h": "home", "a": "away"}[match["h_a"]]}
        for name, key in (("xg_for", "xG"), ("xg_against", "xGA"), ("deep_for", "deep"),
                          ("deep_against", "deep_allowed"), ("goals_for", "scored"), ("goals_against", "missed")):
            row[name] = feeds.number(match.get(key))
        for name, key in (("ppda", "ppda"), ("oppda", "ppda_allowed")):
            parts = match.get(key) or {}
            row[name] = (feeds.number(parts.get("att")), feeds.number(parts.get("def")))
        rows.append(row)
    rows.sort(key=lambda row: row["date"], reverse=True)

    def aggregate(subset, name):
        if name in ("ppda", "oppda"):
            if not subset or any(None in row[name] for row in subset):
                return None
            actions = sum(row[name][1] for row in subset)
            return sum(row[name][0] for row in subset) / actions if actions else None
        values = [row[name] for row in subset]
        return sum(values) / len(values) if values and None not in values else None

    result = {}
    for period, subset in (("season", rows), ("recent", rows[:5]),
                           ("home", [r for r in rows if r["venue"] == "home"]),
                           ("away", [r for r in rows if r["venue"] == "away"])):
        for _, attack, _, defense, _ in SIGNALS:
            for name in (attack, defense):
                # ESPN remains the source for goals and shots on target.
                if name.startswith(("goals", "sot")):
                    continue
                value = aggregate(subset, name)
                if value is not None:
                    result[f"{period}_{name}"] = value
    return result


def understat_teams(get, slug, season, now, path):
    """Live Big-5 team metrics, reused for 6 hours and as an outage fallback for 7 days."""
    league = UNDERSTAT_LEAGUES.get(slug)
    if not league:
        return {}
    cache = {}
    if path.exists():
        try:
            cache = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(cache, dict):
                raise ValueError("cache must be an object")
        except (OSError, ValueError) as exc:
            print(f"[WARN] Understat cache unreadable: {exc}")
            cache = {}
    stored = cache.get(slug, {})
    age = None
    try:
        if stored.get("season") == season:
            age = now - scorecard.timestamp(stored["observed_at"])
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        print(f"[WARN] Invalid Understat cache for {slug}: {exc}")
    if age is not None and timedelta(0) <= age <= timedelta(hours=6):
        return stored["teams"]
    try:
        headers = {"X-Requested-With": "XMLHttpRequest", "Referer": f"{UNDERSTAT}/league/{league}"}
        home = get(f"{UNDERSTAT}/league/{league}", timeout=20)
        data = feeds.fetch_json(get, f"{UNDERSTAT}/getLeagueData/{league}/{season}",
                                headers=headers, cookies=home.cookies)
        teams = {scorecard.team_key(team["title"]): _team_metrics(team["history"])
                 for team in data["teams"].values() if team["history"]}
        if not teams:
            raise ValueError("no team history")
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"[WARN] Understat {league} unavailable: {exc}")
        if age is not None and timedelta(0) <= age <= timedelta(days=7):
            return {name: {**stats, "understat_cache_fallback": True} for name, stats in stored["teams"].items()}
        return {}
    cache[slug] = {"season": season, "observed_at": now.isoformat(), "teams": teams}
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(cache, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)
    return teams


def _scale(value, low, high):
    return 100 * model.bound((value - low) / (high - low), 0, 1)


def assess(home, away):
    """Score both attack-vs-defense matchups, using only signals present on the needed side."""
    signals = []
    sides = (("home", home or {}, "away", away or {}), ("away", away or {}, "home", home or {}))
    for venue, attack, other, defense in sides:
        found = {}
        for label, own, own_range, against, against_range in SIGNALS:
            if label == "scoring" and "xG" in found:
                continue
            pair = (model.blended(attack, own, venue), model.blended(defense, against, other))
            values = [_scale(v, *r) for v, r in zip(pair, (own_range, against_range)) if v is not None]
            if len(values) == 2:
                found[label] = sum(values) / 2
        signals.append(found)
    side_scores = [sum(found.values()) / len(found) for found in signals if found]
    ranked = [(value, venue, label) for venue, found in zip(("home", "away"), signals)
              for label, value in found.items()]
    mismatch = "Tactical data unavailable"
    if ranked:
        value, venue, label = max(ranked)
        mismatch = (f"{venue.title()} {label} mismatch vs {'away' if venue == 'home' else 'home'} side"
                    if value >= 58 else "No clear attacking mismatch")
    totals = [stats["recent_goals_for"] + stats["recent_goals_against"] for stats in (home, away)
              if stats and str(stats.get("source", "")) != "ESPN_SEASON_GOALS"
              and stats.get("recent_goals_for") is not None and stats.get("recent_goals_against") is not None]
    if len(totals) == 2:
        average = sum(totals) / 2
        form = "L5 games open" if average >= 3 else "L5 games tight" if average <= 2.2 else "L5 games mixed"
    else:
        form = "L5 unavailable"
    labels = set().union(*signals)
    sources = []
    if labels & {"box-entry", "pressing"}:
        sources.append("Understat")
    if labels & {"shots-on-target", "scoring"} or (not sources and labels):
        sources.append("ESPN")
    return {"score": sum(side_scores) / len(side_scores) if side_scores else None,
            "mismatch": mismatch, "form": form, "signals": sorted(labels),
            "source": "+".join(sources) or "none"}
