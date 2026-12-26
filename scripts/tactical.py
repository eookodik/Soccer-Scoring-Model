"""Optional Understat shot proxies and ESPN pre-kickoff lineup checks."""

import json
import math
import re
from datetime import datetime, timezone

import requests

try:
    from . import scorecard
except ImportError:
    import scorecard


def embedded_json(html, name):
    match = re.search(rf"\b{re.escape(name)}\s*=\s*JSON\.parse\(\s*(['\"])((?:\\.|(?!\1).)*)\1\s*\)",
                      html, re.DOTALL)
    if not match:
        raise ValueError(f"Understat {name} missing")
    return json.loads(match.group(2).encode("utf-8").decode("unicode_escape"))


def league_xg(slug, season, now, get):
    """Understat season and last-five shot-derived xG; optional for projections."""
    league = {"eng.1": "EPL", "esp.1": "La_liga", "ger.1": "Bundesliga",
              "ita.1": "Serie_A"}.get(slug)
    if not league:
        return {}
    try:
        response = get(f"https://understat.com/league/{league}/{season}", timeout=25)
        response.raise_for_status()
        teams = embedded_json(response.text, "teamsData")
        if not isinstance(teams, dict):
            raise ValueError("Understat teamsData must be an object")
    except (requests.RequestException, ValueError, TypeError) as exc:
        print(f"[WARN] Understat {league} xG: {exc}; using ESPN goals or cached metrics")
        return {}
    result = {}
    for team in teams.values():
        try:
            rows = [row for row in team["history"]
                    if datetime.fromisoformat(row["date"]).replace(tzinfo=timezone.utc) < now]
            rows.sort(key=lambda row: row["date"], reverse=True)
            if not rows:
                continue
            for row in rows:
                for field in ("xG", "xGA", "scored", "missed"):
                    if not math.isfinite(float(row[field])) or float(row[field]) < 0:
                        raise ValueError(f"Invalid {field}")
                if row["h_a"] not in ("h", "a"):
                    raise ValueError("Invalid venue")

            def average(field, subset):
                return sum(float(row[field]) for row in subset) / len(subset)

            data = {"source": "UNDERSTAT_XG", "observed_at": now.isoformat()}
            for label, field in (("goals_for", "scored"), ("goals_against", "missed"),
                                 ("xg_for", "xG"), ("xg_against", "xGA")):
                data[f"season_{label}"] = average(field, rows)
                data[f"recent_{label}"] = average(field, rows[:5])
                for venue, side in (("home", "h"), ("away", "a")):
                    subset = [row for row in rows if row["h_a"] == side] or rows
                    data[f"{venue}_{label}"] = average(field, subset)
            result[team["title"]] = data
        except (KeyError, ValueError, TypeError, ZeroDivisionError) as exc:
            print(f"[WARN] Understat invalid team metrics: {exc}")
    return result


def recent_matches(html, team, now):
    matches = embedded_json(html, "datesData")
    found = []
    for match in matches:
        if not match.get("isResult"):
            continue
        when = datetime.strptime(match["datetime"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        if when >= now:
            continue
        for side in ("h", "a"):
            if str(match[side]["id"]) == str(team):
                found.append((when, str(match["id"]), side))
    return [(match_id, side) for _, match_id, side in sorted(found, reverse=True)[:5]]


def shot_proxies(matches):
    """Return per-match big-chance proxy, box shots and first-half scoring rate."""
    if not matches:
        return None
    big, box, first_half = 0, 0, 0
    for shots in matches:
        scored = False
        for shot in shots:
            xg = float(shot["xG"])
            x, y = float(shot["X"]), float(shot["Y"])
            minute = int(shot["minute"])
            if not (0 <= xg <= 1 and 0 <= x <= 1 and 0 <= y <= 1 and minute >= 0):
                raise ValueError("Invalid Understat shot")
            big += xg >= 0.35
            box += x >= 0.843 and 0.211 <= y <= 0.789
            scored |= shot["result"] == "Goal" and minute <= 45
        first_half += scored
    n = len(matches)
    return {"big_chances": big / n, "box_shots": box / n, "first_half_rate": first_half / n, "matches": n}


def adjustment(home, away):
    if not home or not away:
        return 0.0
    # Each signal contributes at most one third of the 0.25 xG bound.
    combined = (
        ((home["big_chances"] + away["big_chances"]) - 3.0) / 3.0,
        ((home["box_shots"] + away["box_shots"]) - 16.0) / 16.0,
        ((home["first_half_rate"] + away["first_half_rate"]) - 1.0),
    )
    return sum(max(-1.0, min(1.0, value)) for value in combined) * (0.25 / 3)


class Understat:
    def __init__(self):
        self.shots = {}

    def team(self, stats):
        matches = stats.get("recent_matches", [])
        if not matches:
            return None
        rows = []
        try:
            for match_id, side in matches:
                if match_id not in self.shots:
                    response = requests.get(f"https://understat.com/match/{match_id}",
                                            headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
                    response.raise_for_status()
                    self.shots[match_id] = embedded_json(response.text, "shotsData")
                rows.append(self.shots[match_id][side])
            return shot_proxies(rows)
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            print(f"[WARN] Understat shots: {exc}")
            return None


def lineup_flags(sport, event, home_stars, away_stars, now):
    kickoff = scorecard.timestamp(event["commence_time"])
    if not 0 < (kickoff - now).total_seconds() <= 2 * 3600:
        return ["STARTING_XI_UNAVAILABLE"]
    try:
        match = scorecard.match_event(scorecard.scoreboard(sport, event["commence_time"]), event)
        if not match:
            return ["STARTING_XI_UNAVAILABLE"]
        league = scorecard.ESPN_LEAGUES[sport]
        response = requests.get(f"https://site.api.espn.com/apis/site/v2/sports/soccer/{league}/summary",
                                params={"event": match["id"]}, timeout=15)
        response.raise_for_status()
        groups = response.json()["boxscore"]["players"]
        competitors = {c["homeAway"]: c["team"] for c in match["competitions"][0]["competitors"]}
        starters = {}
        for group in groups:
            team = str(group["team"].get("id", "")) or scorecard.name_key(group["team"]["displayName"])
            players = [player for stat in group["statistics"] for player in stat["athletes"]
                       if player.get("starter") is True]
            starters[team] = {scorecard.name_key(player["athlete"]["displayName"]) for player in players}
        flags = []
        for side, stars in (("home", home_stars), ("away", away_stars)):
            team = str(competitors[side].get("id", "")) or scorecard.name_key(competitors[side]["displayName"])
            if team not in starters or len(starters[team]) != 11:
                return ["STARTING_XI_UNAVAILABLE"]
            if not stars:
                flags.append(f"{side.upper()}_KEY_ATTACKERS_UNAVAILABLE")
            else:
                for star in stars:
                    if scorecard.name_key(star) not in starters[team]:
                        flags.append(f"{side.upper()}_POSSIBLE_KEY_ATTACKER_NOT_IN_XI: {star}")
        return flags
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        print(f"[WARN] ESPN lineup {event['matchup']}: {exc}")
        return ["STARTING_XI_UNAVAILABLE"]
