"""Structured FPL and ESPN adapters. Missing provider statistics stay missing."""

import json
import math
from datetime import timedelta
from urllib.parse import urlparse

import requests

try:
    from . import scorecard
except ImportError:
    import scorecard

ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports/soccer"
FPL = "https://fantasy.premierleague.com/api/bootstrap-static/"


def number(value):
    try:
        value = float(value)
        return value if math.isfinite(value) and value >= 0 else None
    except (ValueError, TypeError):
        return None


def statistics(node, columns=()):
    result = {}
    if isinstance(node, dict):
        key = node.get("name")
        value = number(node.get("value", node.get("displayValue")))
        if key and value is not None:
            result[key] = value
        # ESPN athlete splits can encode values parallel to named columns.
        names, values = node.get("names", columns), node.get("stats", [])
        if names and len(names) == len(values):
            for name, val in zip(names, values):
                if isinstance(name, str) and number(val) is not None:
                    result[name] = number(val)
        for value in node.values():
            if isinstance(value, (dict, list)):
                result.update(statistics(value, names))
    elif isinstance(node, list):
        seasonal = [item for item in node if isinstance(item, dict) and isinstance(item.get("season"), dict)
                    and number(item["season"].get("year")) is not None]
        if seasonal:
            node = [max(seasonal, key=lambda item: float(item["season"]["year"]))]
        for value in node:
            result.update(statistics(value, columns))
    return result


def metric(stats, *names):
    return next((stats[name] for name in names if stats.get(name) is not None), None)


def per90(stats, minutes, rate_names, total_names):
    value = metric(stats, *rate_names)
    if value is not None:
        return value
    total = metric(stats, *total_names)
    return total * 90 / minutes if total is not None and minutes else None


def status(value):
    if isinstance(value, dict):
        value = value.get("type", value.get("name", value.get("description", "")))
    key = str(value or "").lower().strip()
    return {"a": "a", "active": "a", "available": "a", "healthy": "a",
            "i": "i", "injured": "i", "injury": "i", "out": "i",
            "s": "s", "suspended": "s", "suspension": "s",
            "d": "d", "doubtful": "d", "questionable": "d", "day-to-day": "d",
            "u": "u", "unavailable": "u", "inactive": "u"}.get(key)


def player_rates(stats, minutes):
    xg = per90(stats, minutes, ("expectedGoalsPer90", "expected_goals_per_90"), ("expectedGoals",))
    xa = per90(stats, minutes, ("expectedAssistsPer90", "expected_assists_per_90"), ("expectedAssists",))
    xgi = per90(stats, minutes, ("expectedGoalInvolvementsPer90", "expected_goal_involvements_per_90"),
                ("expectedGoalInvolvements",))
    saves = metric(stats, "saves", "totalSaves")
    conceded = metric(stats, "goalsConceded", "goalsAgainst", "goals_conceded")
    save_pct = metric(stats, "savePct", "savePercentage")
    if save_pct is not None and save_pct > 1:
        save_pct /= 100
    if save_pct is None and saves is not None and conceded is not None and saves + conceded > 0:
        save_pct = saves / (saves + conceded)
    return {"xg90": xg, "xa90": xa, "xgi90": xgi if xgi is not None else xg + xa if xg is not None and xa is not None else None,
            "xga90": per90(stats, minutes, ("expectedGoalsConcededPer90", "expected_goals_conceded_per_90"),
                           ("expectedGoalsConceded", "expectedGoalsAgainst")),
            "saves": saves, "save_pct": save_pct if save_pct is None or 0 <= save_pct <= 1 else None}


def fetch_json(get, url, **kwargs):
    response = get(url, timeout=20, **kwargs)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, (dict, list)):
        raise ValueError("Expected structured JSON response")
    return data


def fpl_squads(get):
    try:
        data = fetch_json(get, FPL)
        teams = {team["id"]: scorecard.team_key(team["name"]) for team in data["teams"]}
        result = {name: {"players": [], "source": "FPL", "flags": [], "team_id": f"fpl:{tid}"}
                  for tid, name in teams.items()}
        for row in data["elements"]:
            stats = {key: number(value) for key, value in row.items()}
            player = {"id": str(row["id"]), "name": f'{row["first_name"]} {row["second_name"]}'.strip(),
                      "aliases": [row["web_name"]] if row.get("web_name") else [],
                      "position": {1: "GK", 2: "DEF", 3: "MID", 4: "FWD"}[row["element_type"]],
                      "status": status(row.get("status")),
                      "chance_of_playing_next_round": number(row.get("chance_of_playing_next_round")),
                      "minutes": number(row.get("minutes")) or 0, "starts": number(row.get("starts")) or 0}
            player.update(player_rates(stats, player["minutes"]))
            result[teams[row["team"]]]["players"].append(player)
        for squad in result.values():
            if any(p["status"] is None for p in squad["players"]):
                squad["flags"].append("AVAILABILITY_INCOMPLETE")
            if any(p["xgi90"] is None or p["xga90"] is None for p in squad["players"]):
                squad["flags"].append("PLAYER_METRICS_UNAVAILABLE")
        return result
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        print(f"[WARN] FPL squad feed unavailable: {exc}")
        return {}


def athletes(node):
    if isinstance(node, list):
        for item in node:
            yield from athletes(item)
    elif isinstance(node, dict):
        if node.get("id") and node.get("displayName") and "position" in node:
            yield node
        else:
            for key in ("athletes", "items"):
                yield from athletes(node.get(key, []))


def espn_position(row):
    pos = row.get("position", {})
    pos = pos.get("abbreviation", pos.get("name", "")) if isinstance(pos, dict) else pos
    return {"G": "GK", "Goalkeeper": "GK", "D": "DEF", "Defender": "DEF",
            "M": "MID", "Midfielder": "MID", "F": "FWD", "Forward": "FWD"}.get(pos, pos)


class ESPN:
    def __init__(self, get, cache_path=None):
        self.get = get
        self.summaries = {}
        self.match_cache = {}
        if cache_path and cache_path.exists():
            try:
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                if not isinstance(cached, dict):
                    raise ValueError("Expected match metrics object")
                self.match_cache = cached
            except (OSError, ValueError) as exc:
                print(f"[WARN] Match metrics cache unreadable: {exc}")

    def summary(self, slug, event_id):
        key = (slug, str(event_id))
        if key not in self.summaries:
            self.summaries[key] = fetch_json(self.get, f"{ESPN_BASE}/{slug}/summary", params={"event": event_id})
        return self.summaries[key]

    def match_stats(self, slug, event_id):
        key = f"{slug}/{event_id}"
        if key not in self.match_cache:
            data = self.summary(slug, event_id)
            self.summaries.pop((slug, str(event_id)), None)
            teams = data.get("boxscore", {}).get("teams", [])
            self.match_cache[key] = {str(t["team"]["id"]): statistics(t.get("statistics", [])) for t in teams}
        return self.match_cache[key]

    def squads(self, slug, wanted, season=None):
        if not wanted:
            return {}
        try:
            data = fetch_json(self.get, f"{ESPN_BASE}/{slug}/teams", params={"limit": 100})
            teams = data["sports"][0]["leagues"][0]["teams"]
        except (requests.RequestException, ValueError, KeyError, TypeError, IndexError) as exc:
            print(f"[WARN] ESPN {slug} teams unavailable: {exc}")
            return {}
        result = {}
        for entry in teams:
            team = entry["team"]
            names = {scorecard.team_key(team.get(key, "")) for key in ("displayName", "shortDisplayName", "name")}
            if not names.intersection(wanted):
                continue
            try:
                roster = fetch_json(self.get, f"{ESPN_BASE}/{slug}/teams/{team['id']}/roster")
                players = []
                for row in athletes(roster.get("athletes", [])):
                    stats = statistics(row.get("statistics", {}))
                    if not stats:
                        try:
                            ref = row.get("statistics", {}).get("$ref") if isinstance(row.get("statistics"), dict) else None
                            if ref and urlparse(ref).hostname in ("sports.core.api.espn.com", "site.api.espn.com"):
                                url = ref.replace("http://", "https://", 1)
                            else:
                                url = (f"https://site.web.api.espn.com/apis/common/v3/sports/soccer/"
                                       f"{slug}/athletes/{row['id']}/stats")
                            stats = statistics(fetch_json(self.get, url, params={"season": season} if season else {}))
                        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                            print(f"[WARN] ESPN player stats {row['id']}: {exc}")
                    minutes = metric(stats, "minutes", "minutesPlayed", "totalMinutes") or 0
                    availability = row.get("status")
                    injuries = row.get("injuries", [])
                    if isinstance(injuries, list) and injuries:
                        availability = injuries[0].get("status", availability)
                    players.append({"id": str(row["id"]), "name": row["displayName"],
                                    "position": espn_position(row), "status": status(availability),
                                    "chance_of_playing_next_round": None, "minutes": minutes,
                                    "starts": metric(stats, "starts", "gamesStarted", "totalStarts") or 0,
                                    **player_rates(stats, minutes)})
                flags = []
                if not players or any(p["status"] is None for p in players):
                    flags.append("AVAILABILITY_INCOMPLETE")
                if any(p["xgi90"] is None or p["xga90"] is None for p in players):
                    flags.append("PLAYER_METRICS_UNAVAILABLE")
                squad = {"players": players, "source": "ESPN", "flags": flags, "team_id": f"espn:{team['id']}"}
                for name in names - {""}:
                    result[name] = squad
            except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                print(f"[WARN] ESPN {slug} roster {team.get('displayName')}: {exc}")
        return result

    def fixtures(self, slug, now):
        try:
            data = fetch_json(self.get, f"{ESPN_BASE}/{slug}/scoreboard",
                              params={"dates": f"{now:%Y%m%d}-{now + timedelta(hours=96):%Y%m%d}", "limit": 200})
            return data["events"]
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            print(f"[WARN] ESPN {slug} scoreboard unavailable: {exc}")
            return []

    def lineup(self, slug, event, squads):
        try:
            summary = self.summary(slug, event["id"])
            for group in summary.get("rosters", []):
                squad = squads.get(scorecard.team_key(group["team"]["displayName"]))
                if squad is None:
                    continue
                starters = [item["athlete"] for item in group.get("roster", []) if item.get("starter")]
                if len(starters) != 11:
                    continue
                aliases = {}
                for player in squad["players"]:
                    for name in [player["name"]] + player.get("aliases", []):
                        aliases.setdefault(scorecard.name_key(name), set()).add(player["id"])
                by_name = {name: next(iter(ids)) for name, ids in aliases.items() if len(ids) == 1}
                squad["starter_ids"] = [by_name.get(scorecard.name_key(p["displayName"]), str(p["id"]))
                                        for p in starters]
                known = {p["id"] for p in squad["players"]}
                for player in starters:
                    if str(player["id"]) not in known and scorecard.name_key(player["displayName"]) not in by_name:
                        squad["players"].append({"id": str(player["id"]), "name": player["displayName"],
                                                "position": espn_position(player), "status": "a", "minutes": 0,
                                                **player_rates({}, 0)})
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            print(f"[WARN] ESPN {slug} lineup unavailable: {exc}")


def mark_returns(squads, previous, now):
    unique = {id(squad): squad for squad in squads.values()}
    for squad in unique.values():
        old_squad = previous.get(str(squad.get("team_id")), {})
        if (not old_squad.get("observed_at")
                or not timedelta(0) <= now - scorecard.timestamp(old_squad["observed_at"]) <= timedelta(days=7)):
            old_squad = {}
        old_players = {p["id"]: p for p in old_squad.get("players", [])}
        for player in squad.get("players", []):
            old = old_players.get(player["id"], {})
            returned_at = old.get("returned_at")
            if old.get("status") in ("i", "s", "d", "u") and player.get("status") == "a":
                returned_at = now.isoformat()
            if returned_at and now - scorecard.timestamp(returned_at) <= timedelta(days=7):
                player["returned_at"] = returned_at
                player["returning"] = True
        squad["observed_at"] = now.isoformat()
