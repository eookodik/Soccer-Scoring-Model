import json
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytz
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

try:
    from . import feeds, model, scorecard
except ImportError:
    import scorecard
    import feeds
    import model

ET = pytz.timezone("America/New_York")
RESULTS_DIR = Path("results")
RESULTS_DIR.mkdir(parents=True, exist_ok=True)

LEAGUES = [
    ("soccer_uefa_champs_league", "UCL", "uefa.champions"),
    ("soccer_epl", "EPL", "eng.1"),
    ("soccer_efl_champ", "EFL Championship", "eng.2"),
    ("soccer_spain_la_liga", "La Liga", "esp.1"),
    ("soccer_germany_bundesliga", "Bundesliga", "ger.1"),
    ("soccer_italy_serie_a", "Serie A", "ita.1"),
    ("soccer_france_ligue_one", "Ligue 1", "fra.1"),
    ("soccer_portugal_primeira_liga", "Primeira Liga", "por.1"),
]

RETAIL_BOOKS = ["fanduel", "draftkings"]
BOOK_NAMES = {
    "fanduel": "FanDuel",
    "draftkings": "DraftKings",
}
def implied_prob(odds):
    if odds is None:
        return 0.0
    return abs(odds) / (abs(odds) + 100.0) if odds < 0 else 100.0 / (odds + 100.0)

def clean_name(name):
    return scorecard.team_key(name)

def stats_get(url, **kwargs):
    """Retry transient provider failures, respecting Retry-After."""
    with requests.Session() as session:
        session.headers.update({"User-Agent": "Soccer-Scoring-Model/1.0",
                                "Accept": "application/json"})
        session.mount("https://", HTTPAdapter(max_retries=Retry(
            total=2, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=("GET",), respect_retry_after_header=True)))
        return session.get(url, **kwargs)


def fetch_sharp_metrics(slug, provider=None):
    """Keep season standings usable even when individual schedules fail."""
    now = datetime.now(timezone.utc)
    season = now.year if now.month >= 8 else now.year - 1
    base = "https://site.api.espn.com/apis"
    provider = provider or feeds.ESPN(stats_get)
    try:
        response = stats_get(f"{base}/v2/sports/soccer/{slug}/standings",
                                params={"season": season}, timeout=25)
        response.raise_for_status()
        table = response.json()
        entries = []

        def collect(node):
            if not isinstance(node, dict):
                raise ValueError("Invalid ESPN standings object")
            standings = node.get("standings", {})
            if not isinstance(standings, dict) or not isinstance(standings.get("entries", []), list):
                raise ValueError("Invalid ESPN standings table")
            entries.extend(standings.get("entries", []))
            for child in node.get("children", []):
                collect(child)

        collect(table)
    except (requests.RequestException, ValueError, KeyError, TypeError, IndexError) as exc:
        print(f"[WARN] ESPN {slug} tactical data: {exc}")
        return {}

    out, ambiguous = {}, set()
    for entry in entries:
        try:
            if not isinstance(entry, dict):
                raise ValueError("Invalid ESPN standings entry")
            team = entry.get("team", {})
            if not isinstance(team, dict):
                raise ValueError("Invalid ESPN team")
            stats = {s["name"]: s.get("value", s.get("displayValue"))
                     for s in entry.get("stats", [])}
            played = int(stats["gamesPlayed"])
            gf, ga = float(stats["pointsFor"]), float(stats["pointsAgainst"])
            if played <= 0 or not all(math.isfinite(v) and v >= 0 for v in (gf, ga)):
                print(f"[WARN] ESPN {slug} no valid season totals for {team.get('displayName')}")
                continue
            season_for, season_against = gf / played, ga / played
            matches = []
            try:
                response = stats_get(
                    f"{base}/site/v2/sports/soccer/{slug}/teams/{team['id']}/schedule",
                    params={"season": season}, timeout=25)
                response.raise_for_status()
                seen = set()
                for event in response.json()["events"]:
                    when = scorecard.timestamp(event["date"])
                    if event["id"] in seen or when >= now or scorecard.final_score(event) is None:
                        continue
                    seen.add(event["id"])
                    sides = event["competitions"][0]["competitors"]
                    own = next(c for c in sides if str(c["team"]["id"]) == str(team["id"]))
                    other = next(c for c in sides if str(c["team"]["id"]) != str(team["id"]))
                    own_stats = feeds.statistics(own.get("statistics", []))
                    other_stats = feeds.statistics(other.get("statistics", []))
                    if "expectedGoals" not in own_stats or "expectedGoals" not in other_stats:
                        try:
                            by_id = provider.match_stats(slug, event["id"])
                            own_stats.update(by_id.get(str(team["id"]), {}))
                            other_stats.update(by_id.get(str(other["team"]["id"]), {}))
                        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                            print(f"[WARN] ESPN match xG {event['id']}: {exc}")
                    matches.append((when, own["homeAway"], scorecard.goals(own["score"]),
                                    scorecard.goals(other["score"]),
                                    feeds.metric(own_stats, "expectedGoals", "xG"),
                                    feeds.metric(other_stats, "expectedGoals", "xG"),
                                    feeds.metric(own_stats, "shotsOnTarget"),
                                    feeds.metric(other_stats, "shotsOnTarget")))
            except (requests.RequestException, ValueError, KeyError, TypeError, IndexError, StopIteration) as exc:
                print(f"[WARN] ESPN {slug} schedule {team.get('displayName')}: {exc}; using season averages")
            matches.sort(reverse=True)
            complete = len(matches) == played
            if not complete:
                print(f"[WARN] ESPN {slug} incomplete schedule for {team.get('displayName')}; using season averages")
            recent = matches[:5] if complete else []
            last10 = matches[:10] if complete else []

            def venue_rate(venue, index, overall):
                rows = [match[index] for match in matches if complete and match[1] == venue]
                return sum(rows) / len(rows) if rows else overall

            recent_for = sum(m[2] for m in recent) / len(recent) if recent else season_for
            recent_against = sum(m[3] for m in recent) / len(recent) if recent else season_against
            data = {
                "season_goals_for": season_for, "season_goals_against": season_against,
                "recent_goals_for": recent_for, "recent_goals_against": recent_against,
                "last10_goals_for": sum(m[2] for m in last10) / len(last10) if last10 else season_for,
                "last10_goals_against": sum(m[3] for m in last10) / len(last10) if last10 else season_against,
                "home_goals_for": venue_rate("home", 2, season_for),
                "home_goals_against": venue_rate("home", 3, season_against),
                "away_goals_for": venue_rate("away", 2, season_for),
                "away_goals_against": venue_rate("away", 3, season_against),
                "source": "ESPN_GOALS" if complete else "ESPN_SEASON_GOALS",
                "observed_at": now.isoformat(),
            }
            if complete:
                for direction, index in (("for", 6), ("against", 7)):
                    for period, rows in (("season", matches), ("recent", recent),
                                         ("home", [m for m in matches if m[1] == "home"]),
                                         ("away", [m for m in matches if m[1] == "away"])):
                        if rows and all(m[index] is not None for m in rows):
                            data[f"{period}_sot_{direction}"] = sum(m[index] for m in rows) / len(rows)
            if complete and matches and all(m[4] is not None and m[5] is not None for m in matches):
                for direction, index in (("for", 4), ("against", 5)):
                    data[f"season_xg_{direction}"] = sum(m[index] for m in matches) / len(matches)
                    data[f"last10_xg_{direction}"] = sum(m[index] for m in last10) / len(last10)
                    data[f"recent_xg_{direction}"] = sum(m[index] for m in recent) / len(recent)
                    for venue in ("home", "away"):
                        rows = [m for m in matches if m[1] == venue] or matches
                        data[f"{venue}_xg_{direction}"] = sum(m[index] for m in rows) / len(rows)
                data["source"] = "ESPN_XG"
            try:
                stats_response = stats_get(f"{feeds.ESPN_BASE}/{slug}/teams/{team['id']}/statistics",
                                          params={"season": season}, timeout=20)
                stats_response.raise_for_status()
                stats = feeds.statistics(stats_response.json())
                for field, names in (
                    ("open_play_chances", ("openPlayChancesPerGame", "openPlayChancesPer90")),
                    ("pressing_intensity", ("pressingIntensity",)),
                    ("low_block", ("lowBlock",)),
                ):
                    value = feeds.metric(stats, *names)
                    if value is not None:
                        if field == "low_block" and value > 1:
                            value /= 100
                        data[field] = value
            except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                print(f"[WARN] ESPN team style {team['id']}: {exc}")
            for field in ("displayName", "shortDisplayName", "name"):
                if team.get(field):
                    key = clean_name(team[field])
                    if key in ambiguous:
                        continue
                    if key in out and out[key] is not data:
                        del out[key]
                        ambiguous.add(key)
                    elif key:
                        out[key] = data
        except (KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
            print(f"[WARN] ESPN {slug} invalid standings entry: {exc}")
    return out


def team_metrics(slug, provider=None):
    """Merge live teams with last-known-good data, never invent missing teams."""
    now = datetime.now(timezone.utc)
    season = now.year if now.month >= 8 else now.year - 1
    path = RESULTS_DIR / "soccer_tactical_cache.json"
    cache = {}
    if path.exists():
        try:
            cache = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(cache, dict):
                raise ValueError("cache must be an object")
        except (OSError, ValueError) as exc:
            print(f"[WARN] Tactical cache unreadable: {exc}")
            cache = {}
    stored = cache.get(slug, {})
    cached = {}
    if (isinstance(stored, dict) and stored.get("season") == season
            and isinstance(stored.get("teams"), dict)):
        for name, data in stored["teams"].items():
            try:
                if not isinstance(data, dict) or not isinstance(data.get("observed_at"), str):
                    raise ValueError("Invalid cached timestamp")
                age = now - scorecard.timestamp(data["observed_at"])
                if timedelta(0) <= age <= timedelta(days=30) and valid_metrics(data):
                    cached[clean_name(name)] = data
                else:
                    print(f"[WARN] Ignoring expired or invalid tactical cache team {name}")
            except (KeyError, TypeError, ValueError) as exc:
                print(f"[WARN] Invalid tactical cache team {name}: {exc}")
    live = dict(fetch_sharp_metrics(slug, provider))
    result = {name: {**data, "cache_fallback": True} for name, data in cached.items()}
    snapshot = dict(cached)
    for name, data in live.items():
        if not valid_metrics(data):
            print(f"[WARN] Invalid live tactical metrics for {name}; retaining cache")
            continue
        key = clean_name(name)
        old = find_team(name, cached)
        if old and (data.get("source") == "ESPN_SEASON_GOALS"
                    or (old.get("source") == "ESPN_XG" and data.get("source") != "ESPN_XG")):
            data = {**old, "season_goals_for": data["season_goals_for"],
                    "season_goals_against": data["season_goals_against"], "cache_fallback": True}
        else:
            data = {**data, "observed_at": data.get("observed_at", now.isoformat())}
        result[key] = data
        snapshot[key] = {k: v for k, v in data.items() if k != "cache_fallback"}
    if snapshot:
        cache[slug] = {"season": season, "teams": snapshot}
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(cache, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        temporary.replace(path)
    if any(data.get("cache_fallback") for data in result.values()):
        print(f"[WARN] {slug}: using last-known-good tactical metrics (maximum age 30 days)")
    return result


def valid_metrics(data):
    if not isinstance(data, dict) or data.get("source") not in ("ESPN_GOALS", "ESPN_SEASON_GOALS", "ESPN_XG"):
        return False
    fields = [f"{period}_{kind}_{side}" for period in ("season", "last10", "recent", "home", "away")
              for kind in ("goals", "xg") for side in ("for", "against")]
    if any(data.get(f"season_goals_{side}") is None for side in ("for", "against")):
        return False
    return all(data.get(field) is None or (
        isinstance(data[field], (int, float)) and not isinstance(data[field], bool)
        and math.isfinite(data[field]) and data[field] >= 0) for field in fields)


def market_total(books, event_books):
    """Infer a total from a two-sided, same-book 2.5 market after removing vig."""
    for key in RETAIL_BOOKS:
        for market_key in ("totals", "alternate_totals"):
            for source in (books, event_books):
                over, under = extract_totals(find_book(source, [key]), 2.5, market_key)
                if over is None or under is None or abs(over) < 100 or abs(under) < 100:
                    continue
                over_prob, under_prob = implied_prob(over), implied_prob(under)
                target = over_prob / (over_prob + under_prob)
                low, high = 0.0, 30.0
                for _ in range(60):
                    mid = (low + high) / 2
                    if 1 - model.under_probability(mid / 2, mid / 2) < target:
                        low = mid
                    else:
                        high = mid
                return (low + high) / 2
    return None

def find_team(name, pool):
    n = clean_name(name)
    if n in pool:
        return pool[n]
    matches = {id(v): v for k, v in pool.items() if n and k and (n in k or k in n)}
    if len(matches) == 1:
        return next(iter(matches.values()))
    return None

def dixon_coles_half_goals(lh, la, rho=-0.11):
    return 1 - model.under_probability(lh, la, 2.5, rho), 1 - model.under_probability(lh, la, 3.5, rho)


def find_book(books, priority):
    if not books:
        return None
    by_k = {b.get("key", ""): b for b in books}
    for k in priority:
        if k in by_k:
            return by_k[k]
    return None

def get_events(api_key, sport):
    base = "https://" + "api.the-odds-api" + ".com"
    url = f"{base}/v4/sports/{sport}/odds"
    try:
        r = requests.get(
            url,
            params={"apiKey": api_key, "regions": "us,eu", "bookmakers": ",".join(RETAIL_BOOKS), "markets": "h2h,totals", "oddsFormat": "american"},
            timeout=20,
        )
        if r.status_code == 404:
            return []
        r.raise_for_status()
        now_u = datetime.now(timezone.utc)
        cut = now_u + timedelta(hours=96)
        evs = [e for e in r.json() if now_u <= datetime.fromisoformat(e["commence_time"].replace("Z", "+00:00")) <= cut]
        print(f"[INFO] {sport}: {len(evs)} matches in next 96h")
        return evs
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f"{sport} odds unavailable ({type(exc).__name__})") from None

def get_alternates(api_key, sport, eid):
    base = "https://" + "api.the-odds-api" + ".com"
    url = f"{base}/v4/sports/{sport}/events/{eid}/odds"
    try:
        r = requests.get(
            url,
            params={"apiKey": api_key, "regions": "us,eu", "bookmakers": ",".join(RETAIL_BOOKS), "markets": "totals,alternate_totals", "oddsFormat": "american"},
            timeout=15,
        )
        if r.status_code != 200:
            print(f"[WARN] {sport} {eid} alternate totals: HTTP {r.status_code}")
            return []
        return r.json().get("bookmakers", [])
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        print(f"[WARN] {sport} {eid} alternate totals unavailable ({type(exc).__name__})")
        return []

def extract_totals(book, pt_target, market_key="totals"):
    if not book:
        return None, None
    ov = un = None
    for m in book.get("markets", []):
        if m.get("key") == market_key:
            for o in m.get("outcomes", []):
                if o.get("point") is not None and float(o["point"]) == pt_target:
                    if o.get("name") == "Over":
                        ov = int(o["price"])
                    elif o.get("name") == "Under":
                        un = int(o["price"])
    return ov, un


def select_total(books, event_books, target, priority=RETAIL_BOOKS, side="Over"):
    choices = []
    for key in priority:
        for market_key in ("totals", "alternate_totals"):
            for source in (books, event_books):
                over, under = extract_totals(find_book(source, [key]), target, market_key)
                price = over if side == "Over" else under
                if price is not None and abs(price) >= 100:
                    choices.append((price, over, under, key))
    if not choices:
        return None, None, None
    _, over, under, key = max(choices, key=lambda choice: choice[0])
    return over, under, key


def main():
    import sys
    try:
        from . import slate
    except ImportError:
        import slate
    slate.run(sys.modules[__name__])


if __name__ == "__main__":
    main()

