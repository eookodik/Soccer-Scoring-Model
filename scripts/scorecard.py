"""Archive pre-kickoff recommendations and grade them against ESPN final scores."""

import csv
import json
import re
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

ET = ZoneInfo("America/New_York")
ESPN_LEAGUES = {
    "soccer_uefa_champs_league": "uefa.champions",
    "soccer_epl": "eng.1",
    "soccer_efl_champ": "eng.2",
    "soccer_spain_la_liga": "esp.1",
    "soccer_germany_bundesliga": "ger.1",
    "soccer_italy_serie_a": "ita.1",
    "soccer_france_ligue_one": "fra.1",
    "soccer_portugal_primeira_liga": "por.1",
}


def timestamp(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError(f"Timestamp lacks timezone: {value}")
    return result


def name_key(value):
    value = unicodedata.normalize("NFKD", value.casefold())
    return re.sub(r"[^a-z0-9]", "", "".join(c for c in value if not unicodedata.combining(c)))


def team_key(value):
    value = unicodedata.normalize("NFKD", value.casefold())
    value = "".join(c for c in value if not unicodedata.combining(c))
    for token in ("fc", "cf", "afc", "sc", "ac", "as", "ssc", "vfl", "vfb", "rb", "1.", "de", "real", "club"):
        value = re.sub(rf"\b{re.escape(token)}\b", "", value)
    key = name_key(value)
    return {
        "intermilan": "internazionale", "parissaintgermain": "psg",
        "wolverhamptonwanderers": "wolves", "manchesterunited": "manunited",
        "manchestercity": "mancity", "bayernmunich": "bayernmunchen",
        "manutd": "manunited", "manchesterutd": "manunited",
        "ipswich": "ipswichtown", "hull": "hullcity", "coventry": "coventrycity",
        "brighton": "brightonhovealbion", "brightonandhovealbion": "brightonhovealbion",
        "tottenham": "tottenhamhotspur", "newcastle": "newcastleunited",
        "leeds": "leedsunited", "nottmforest": "nottinghamforest",
        "borussiamgladbach": "borussiamonchengladbach", "rasenballsportleipzig": "leipzig",
    }.get(key, key)


def scoreboard(sport, kickoff):
    league = ESPN_LEAGUES[sport]
    day = timestamp(kickoff).astimezone(ET).date()
    events = {}
    for offset in (-1, 0, 1):
        response = requests.get(
            f"https://site.api.espn.com/apis/site/v2/sports/soccer/{league}/scoreboard",
            params={"dates": f"{day + timedelta(days=offset):%Y%m%d}", "limit": 200}, timeout=20,
        )
        response.raise_for_status()
        for event in response.json()["events"]:
            events[event["id"]] = event
    return list(events.values())


def match_event(events, event):
    expected = {"home": team_key(event["home_team"]), "away": team_key(event["away_team"])}
    matches = []
    for candidate in events:
        if abs((timestamp(candidate["date"]) - timestamp(event["commence_time"])).total_seconds()) > 12 * 3600:
            continue
        competition = candidate["competitions"][0]
        teams = {c["homeAway"]: c for c in competition["competitors"]}
        if all(expected[side] in {
            team_key(teams[side]["team"].get(field, ""))
            for field in ("displayName", "shortDisplayName", "name")
        } for side in ("home", "away")):
            matches.append(candidate)
    return matches[0] if len(matches) == 1 else None


def goals(value):
    if isinstance(value, dict):
        value = value.get("value", value.get("displayValue"))
    number = float(value)
    if not number.is_integer() or number < 0:
        raise ValueError("Invalid ESPN score")
    return int(number)


def final_score(event):
    competition = event["competitions"][0]
    status = competition["status"]
    if not status["type"].get("completed"):
        return None
    # Do not mistake extra time or abandoned fixtures for a regulation result.
    detail = status["type"].get("description", "").lower() + " " + status["type"].get("detail", "").lower()
    if (status.get("period", 0) > 2
            or any(term in detail for term in ("extra", "penalt", "shootout", "abandon", "cancel", "postpon", "forfeit", "awarded"))
            or re.search(r"\b(aet|pens)\b", detail)):
        return None
    competitors = competition["competitors"]
    if len(competitors) != 2:
        raise ValueError("Invalid ESPN competitors")
    scores = [goals(c["score"]) for c in competitors]
    return sum(scores)


def archive(path, issued, events, picks, parlays):
    issued_dt = timestamp(issued)
    future = {e["event_id"]: e for e in events if timestamp(e["commence_time"]) > issued_dt}
    snapshot = {
        "issued": issued,
        "events": list(future.values()),
        "picks": [p for p in picks if p["event_id"] in future],
        "parlays": [p for p in parlays if all(leg["event_id"] in future for leg in p["legs"])],
    }
    if future:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")) + "\n")


def load_history(path):
    if not path.exists():
        return {}, {}, []
    latest, events, tickets = {}, {}, {}
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            snapshot = json.loads(line)
            issued = timestamp(snapshot["issued"])
            picks = defaultdict(list)
            for pick in snapshot["picks"]:
                picks[pick["event_id"]].append(pick)
            for event in snapshot["events"]:
                eid = event["event_id"]
                if issued >= timestamp(event["commence_time"]):
                    continue
                if eid not in latest or issued > latest[eid][0]:
                    latest[eid] = (issued, picks[eid])
                    events[eid] = event
            for ticket in snapshot["parlays"]:
                legs = ticket["legs"]
                if not legs or any(leg["event_id"] not in events or issued >= timestamp(events[leg["event_id"]]["commence_time"]) for leg in legs):
                    continue
                key = (issued.astimezone(ET).date(), tuple(sorted((leg["event_id"], leg["target_line"]) for leg in legs)))
                if key not in tickets or issued < tickets[key][0]:
                    tickets[key] = (issued, ticket)
    return events, latest, list(tickets.values())


def grade(pick, scores):
    total = scores.get(pick["event_id"])
    if total is None:
        return "pending"
    line = float(pick["target_line"].split()[-1])
    if total == line:
        return "push"
    wins = total < line if pick["target_line"].startswith("Under") else total > line
    return "win" if wins else "loss"


def profit(price):
    price = int(price)
    if -100 < price < 100:
        raise ValueError(f"Invalid American odds: {price}")
    return price / 100 if price > 0 else 100 / -price


def stats(items):
    counts = defaultdict(int)
    net = 0.0
    for result, payout in items:
        counts[result] += 1
        net += payout
    decided = counts["win"] + counts["loss"]
    settled = decided + counts["push"]
    return (
        f'{counts["win"]}-{counts["loss"]}-{counts["push"]}',
        f'{100 * counts["win"] / decided:.1f}%' if decided else "N/A",
        str(counts["pending"]),
        f'{net:+.2f}',
        f'{100 * net / settled:+.1f}%' if settled else "N/A",
    )


def update(results_dir, now):
    events, latest, tickets = load_history(results_dir / "soccer_history.jsonl")
    cache_path = results_dir / "soccer_scores.json"
    scores = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    lookups = {}
    for eid, event in events.items():
        if eid in scores or timestamp(event["commence_time"]) > now:
            continue
        key = (event["sport"], timestamp(event["commence_time"]).astimezone(ET).date())
        try:
            if key not in lookups:
                lookups[key] = scoreboard(event["sport"], event["commence_time"])
            match = match_event(lookups[key], event)
            total = final_score(match) if match else None
            if total is not None:
                scores[eid] = total
            elif not match:
                print(f"[WARN] No unique ESPN match for {event['matchup']}")
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            print(f"[WARN] ESPN score {event['matchup']}: {exc}")
    cache_path.write_text(json.dumps(scores, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    daily = defaultdict(lambda: {"Straight picks": [], "Published parlays": []})
    for eid, (_, picks) in latest.items():
        day = timestamp(events[eid]["commence_time"]).astimezone(ET).date().isoformat()
        for pick in picks:
            if pick["decision"] not in ("TOP PRIORITY", "STRONG LEAN", "LEAN") or pick.get("selected_odds") is None:
                continue
            result = grade(pick, scores)
            net = profit(pick["selected_odds"]) if result == "win" else -1.0 if result == "loss" else 0.0
            daily[day]["Straight picks"].append((result, net))
    for issued, ticket in tickets:
        day = issued.astimezone(ET).date().isoformat()
        outcomes = [grade(leg, scores) for leg in ticket["legs"]]
        if "loss" in outcomes:
            result, net = "loss", -1.0
        elif "pending" in outcomes:
            result, net = "pending", 0.0
        elif all(outcome == "push" for outcome in outcomes):
            result, net = "push", 0.0
        else:
            decimal = 1.0
            for leg, outcome in zip(ticket["legs"], outcomes):
                if outcome == "win":
                    decimal *= 1 + profit(leg["selected_odds"])
            result, net = "win", decimal - 1
        daily[day]["Published parlays"].append((result, net))

    all_items = {category: [item for day in daily.values() for item in day[category]]
                 for category in ("Straight picks", "Published parlays")}
    lines = ["# Soccer Performance", "", f"As of {now.astimezone(ET):%Y-%m-%d %H:%M ET}. Score source: ESPN.",
             "", "### Cumulative", "", "| Selection | W-L-P | Win / hit rate | Pending | Units | ROI |",
             "|---|---:|---:|---:|---:|---:|"]
    for category, items in all_items.items():
        lines.append(f"| {category} | {' | '.join(stats(items))} |")
    lines += ["", "### Daily", "", "| Date (ET) | Selection | W-L-P | Win / hit rate | Pending | Units | ROI |",
              "|---|---|---:|---:|---:|---:|---:|"]
    for day in sorted(daily, reverse=True):
        for category, items in daily[day].items():
            lines.append(f"| {day} | {category} | {' | '.join(stats(items))} |")
    lines += ["", "[Grading methodology](../docs/RULES.md#performance)", ""]
    (results_dir / "SOCCER_PERFORMANCE.md").write_text("\n".join(lines), encoding="utf-8")


HISTORY_FIELDS = [
    "issued", "data_source", "event_id", "sport", "commence_time", "home_team", "away_team", "league", "matchup",
    "target_line", "selected_odds", "retail_book", "model_prob", "edge_pct", "tier", "decision",
    "blocked", "proj_xg", "lambda_home", "lambda_away", "reason",
]


def supported_market(row):
    line = row.get("target_line")
    if line in ("Over 2.5", "Over 3.5"):
        return True
    price = row.get("selected_odds")
    return line == "Over 2.0" and price not in (None, "") and int(price) >= -200


def seed_history(results_dir):
    """Migrate supported timestamped pre-match evaluations without regrading tiers."""
    events, latest, _ = load_history(results_dir / "soccer_history.jsonl")
    rows = []
    for eid, (issued, picks) in latest.items():
        event = events[eid]
        candidates = [p for p in picks if supported_market(p)]
        if not any(p["target_line"] == "Over 2.5" for p in candidates):
            price = re.search(r"([+-]\d+)\s*$", event.get("fd_o25", ""))
            candidates.append({"target_line": "Over 2.5", "selected_odds": int(price[1]) if price else None,
                               "decision": "PASS", "model_prob": (event["p25_pct"] / 100)
                               if event.get("p25_pct") is not None else None,
                               "edge_pct": event.get("edge_25_pct")})
        for pick in candidates:
            tier = pick["decision"]
            rows.append({**event, **pick, "issued": issued.isoformat(), "data_source": "historical_snapshot", "tier": tier,
                         "decision": "PLAY" if tier in ("TOP PRIORITY", "STRONG LEAN", "LEAN", "PARLAY LEG") else "PASS",
                         "blocked": False, "reason": "Historical pre-kickoff snapshot"})
    return rows


def append_history(results_dir, rows):
    path = results_dir / "history_log.csv"
    if not path.exists():
        rows = seed_history(results_dir) + rows
        existing = set()
    else:
        with path.open(newline="", encoding="utf-8") as handle:
            existing = {(r["issued"], r["event_id"], r["target_line"]) for r in csv.DictReader(handle)}
    needs_header = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=HISTORY_FIELDS, extrasaction="ignore")
        if needs_header:
            writer.writeheader()
        for row in rows:
            if not supported_market(row):
                continue
            key = (row["issued"], row["event_id"], row["target_line"])
            if key not in existing:
                writer.writerow(row)
                existing.add(key)


def performance(results_dir):
    """Latest pre-kickoff evaluation per event/side, using regulation score cache."""
    path = results_dir / "history_log.csv"
    latest = {}
    if path.exists():
        with path.open(newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                if not supported_market(row):
                    continue
                issued = timestamp(row["issued"])
                if issued >= timestamp(row["commence_time"]):
                    continue
                key = (row["event_id"], row["target_line"])
                if key not in latest or timestamp(latest[key]["issued"]) < issued:
                    latest[key] = row
    scores_path = results_dir / "soccer_scores.json"
    scores = json.loads(scores_path.read_text(encoding="utf-8")) if scores_path.exists() else {}
    groups = {"PLAY": [], "PASS": []}
    unpriced = {"PLAY": 0, "PASS": 0}
    for row in latest.values():
        if row.get("blocked") in ("True", "true", "1"):
            continue
        decision = row["decision"]
        if not row.get("selected_odds"):
            unpriced[decision] += 1
            continue
        result = grade(row, scores)
        net = profit(row["selected_odds"]) if result == "win" else -1.0 if result == "loss" else 0.0
        groups[decision].append((result, net))
    lines = ["## PLAY vs. PASS Performance Scorecard", "",
             "| Decision | W-L-P | Win % | Pending | Units | ROI | Unpriced |",
             "|---|---:|---:|---:|---:|---:|---:|"]
    for decision, items in groups.items():
        lines.append(f"| {decision} | {' | '.join(stats(items))} | {unpriced[decision]} |")
    return lines
