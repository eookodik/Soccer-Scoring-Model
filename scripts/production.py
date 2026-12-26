import csv
import json
import math
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytz
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from scipy.stats import poisson

try:
    from . import scorecard, tactical
except ImportError:
    import scorecard
    import tactical

ET = pytz.timezone("America/New_York")
RESULTS_DIR = Path("results")
RESULTS_DIR.mkdir(parents=True, exist_ok=True)

LEAGUES = [
    ("soccer_uefa_champs_league", "UCL", "uefa.champions"),
    ("soccer_epl", "EPL", "eng.1"),
    ("soccer_spain_la_liga", "La Liga", "esp.1"),
    ("soccer_germany_bundesliga", "Bundesliga", "ger.1"),
    ("soccer_italy_serie_a", "Serie A", "ita.1"),
]

RETAIL_BOOKS = ["fanduel", "draftkings", "betmgm", "pinnacle"]
SHARP_BOOKS = ["pinnacle"]
BOOK_NAMES = {
    "fanduel": "FanDuel",
    "draftkings": "DraftKings",
    "betmgm": "BetMGM",
    "pinnacle": "Pinnacle",
}
MARKET_LOG_FIELDS = [
    "date_et",
    "event_id",
    "time_et",
    "league",
    "matchup",
    "target_line",
    "retail_book",
    "odds",
    "proj_xg",
    "p25_pct",
    "p35_pct",
    "edge_pct",
    "decision",
    "verdict",
]

def implied_prob(odds):
    if odds is None:
        return 0.0
    return abs(odds) / (abs(odds) + 100.0) if odds < 0 else 100.0 / (odds + 100.0)

def no_vig_over(over_odds, under_odds):
    if over_odds is None:
        return None
    po = implied_prob(over_odds)
    if under_odds is None:
        return max(0.0, min(1.0, po - 0.023))
    pu = implied_prob(under_odds)
    tot = po + pu
    return (po / tot) if tot > 0 else po

def american_odds(prob):
    if prob <= 0.001:
        return "+9999"
    if prob >= 0.999:
        return "-9999"
    if prob >= 0.5:
        return f"{-round((prob / (1.0 - prob)) * 100)}"
    return f"+{round(((1.0 - prob) / prob) * 100)}"

def clean_name(name):
    return scorecard.team_key(name)

def stats_get(url, **kwargs):
    """Retry transient provider failures, respecting Retry-After."""
    with requests.Session() as session:
        session.headers.update({"User-Agent": "Soccer-Scoring-Model/1.0",
                                "Accept": "application/json,text/html"})
        session.mount("https://", HTTPAdapter(max_retries=Retry(
            total=2, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=("GET",), respect_retry_after_header=True)))
        return session.get(url, **kwargs)


def fetch_sharp_metrics(slug):
    """Keep season standings usable even when individual schedules fail."""
    now = datetime.now(timezone.utc)
    season = now.year if now.month >= 8 else now.year - 1
    base = "https://site.api.espn.com/apis"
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
                    matches.append((when, own["homeAway"], scorecard.goals(own["score"]),
                                    scorecard.goals(other["score"])))
            except (requests.RequestException, ValueError, KeyError, TypeError, IndexError, StopIteration) as exc:
                print(f"[WARN] ESPN {slug} schedule {team.get('displayName')}: {exc}; using season averages")
            matches.sort(reverse=True)
            complete = len(matches) >= played
            if not complete:
                print(f"[WARN] ESPN {slug} incomplete schedule for {team.get('displayName')}; using season averages")
            recent = matches[:5] if complete else []

            def venue_rate(venue, index, overall):
                rows = [match[index] for match in matches if complete and match[1] == venue]
                return sum(rows) / len(rows) if rows else overall

            recent_for = sum(m[2] for m in recent) / len(recent) if recent else season_for
            recent_against = sum(m[3] for m in recent) / len(recent) if recent else season_against
            data = {
                "season_goals_for": season_for, "season_goals_against": season_against,
                "recent_goals_for": recent_for, "recent_goals_against": recent_against,
                "home_goals_for": venue_rate("home", 2, season_for),
                "home_goals_against": venue_rate("home", 3, season_against),
                "away_goals_for": venue_rate("away", 2, season_for),
                "away_goals_against": venue_rate("away", 3, season_against),
                "source": "ESPN_GOALS" if complete else "ESPN_SEASON_GOALS",
                "observed_at": now.isoformat(),
            }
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


def team_metrics(slug):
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
    live = dict(fetch_sharp_metrics(slug))
    xg = tactical.league_xg(slug, season, now, stats_get)
    for name, data in xg.items():
        key = clean_name(name)
        goals = find_team(name, live) or find_team(name, cached)
        live[key] = {**(goals or {}), **data}
    result = {name: {**data, "cache_fallback": True} for name, data in cached.items()}
    snapshot = dict(cached)
    for name, data in live.items():
        if not valid_metrics(data):
            print(f"[WARN] Invalid live tactical metrics for {name}; retaining cache")
            continue
        key = clean_name(name)
        old = find_team(name, cached)
        if old and (data.get("source") == "ESPN_SEASON_GOALS"
                    or (old.get("source") == "UNDERSTAT_XG" and data.get("source") != "UNDERSTAT_XG")):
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
    fields = ["season_goals_for", "season_goals_against",
              "home_goals_for", "home_goals_against", "away_goals_for", "away_goals_against",
              "recent_goals_for", "recent_goals_against"]
    if isinstance(data, dict) and data.get("source") == "UNDERSTAT_XG":
        fields += [f"{period}_xg_{side}" for period in ("season", "recent", "home", "away")
                   for side in ("for", "against")]
    return isinstance(data, dict) and all(
        isinstance(data.get(field), (int, float)) and not isinstance(data[field], bool)
        and math.isfinite(data[field]) and data[field] >= 0
        for field in fields)

def find_team(name, pool):
    n = clean_name(name)
    if n in pool:
        return pool[n]
    matches = {id(v): v for k, v in pool.items() if n and k and (n in k or k in n)}
    if len(matches) == 1:
        return next(iter(matches.values()))
    return None

def dixon_coles_half_goals(lh, la, rho=-0.11):
    mat = np.zeros((12, 12))
    for i in range(12):
        for j in range(12):
            p = poisson.pmf(i, lh) * poisson.pmf(j, la)
            if i == 0 and j == 0:
                p *= 1.0 - lh * la * rho
            elif i == 0 and j == 1:
                p *= 1.0 + lh * rho
            elif i == 1 and j == 0:
                p *= 1.0 + la * rho
            elif i == 1 and j == 1:
                p *= 1.0 - rho
            mat[i, j] = max(0.0, p)
    mat /= max(1e-9, mat.sum())
    p0 = mat[0, 0]
    p1 = mat[1, 0] + mat[0, 1]
    p2 = mat[2, 0] + mat[1, 1] + mat[0, 2]
    p3 = mat[3, 0] + mat[2, 1] + mat[1, 2] + mat[0, 3]
    return float(1.0 - (p0 + p1 + p2)), float(1.0 - (p0 + p1 + p2 + p3))


def is_ucl_knockout_first_leg(event, commence_et):
    stage = " ".join(
        str(event.get(key, "")) for key in ("stage", "round", "name", "matchday")
    ).strip().lower()
    leg = str(event.get("leg", "")).lower()
    first_leg = leg in ("1", "first", "first leg") or any(
        marker in stage for marker in ("first leg", "1st leg", "leg 1")
    )
    if first_leg:
        knockout_terms = (
            "knockout",
            "round of 16",
            "last 16",
            "quarter",
            "semi",
            "play-off",
            "playoff",
        )
        return any(term in stage for term in knockout_terms)

    if stage or leg in ("2", "second", "second leg"):
        return False

    first_leg_windows = {
        2: ((15, 19),),
        3: ((8, 12),),
        4: ((5, 9), (26, 30)),
    }
    return (
        commence_et.month in first_leg_windows
        and commence_et.weekday() in (1, 2)
        and any(
            start <= commence_et.day <= end
            for start, end in first_leg_windows[commence_et.month]
        )
    )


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
    except Exception as exc:
        print(f"[WARN] {sport}: {exc}")
        return []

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
        print(f"[WARN] {sport} {eid} alternate totals: {exc}")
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


def select_total(books, event_books, target, priority=RETAIL_BOOKS):
    for key in priority:
        for market_key in ("totals", "alternate_totals"):
            for source in (books, event_books):
                over, under = extract_totals(find_book(source, [key]), target, market_key)
                if over is not None:
                    return over, under, key
    return None, None, None


def select_main_total(books, event_books):
    for key in RETAIL_BOOKS:
        for source in (books, event_books):
            point, price = extract_main_total(find_book(source, [key]))
            if price is not None:
                return point, price, key
        for line in (2.5, 3.5):
            price, _, _ = select_total(books, event_books, line, [key])
            if price is not None:
                return line, price, key
    return None, None, None


def extract_main_total(book):
    for market in (book or {}).get("markets", []):
        if market.get("key") == "totals":
            for outcome in market.get("outcomes", []):
                if outcome.get("name") == "Over" and outcome.get("point") is not None:
                    return float(outcome["point"]), int(outcome["price"])
    return None, None


def evaluate_verdict(line, proj_xg, probability, edge, odds):
    if proj_xg is None or probability is None:
        return "PASS — Tactical Data Unavailable", "PASS"
    clears = ((line == 2.5 and proj_xg >= 2.95 and probability >= 0.60)
              or (line == 3.5 and proj_xg >= 3.40 and probability >= 0.50))
    if not clears:
        return (f"PASS ({edge:+.1f}%)" if edge is not None else "PASS — Odds Unavailable"), "PASS"
    if edge is None or odds is None:
        return f"CLEARS {line:.1f} — Odds Unavailable", "PASS"
    if line == 2.5:
        if -360 <= odds < -240:
            return "CLEARS 2.5 (PARLAY LEG — Parlay-Only)", "PARLAY LEG"
        if odds >= -240:
            decision = "TOP PRIORITY" if proj_xg >= 3.35 else "STRONG LEAN"
            return f"CLEARS 2.5 ({decision})", decision
    if line == 3.5 and odds >= -185:
        decision = "TOP PRIORITY" if proj_xg >= 3.90 else "STRONG LEAN"
        return f"CLEARS 3.5 ({decision})", decision
    return f"CLEARS {line:.1f} — PASS (Price)", "PASS"


def build_parlays(picks):
    def rank(pick):
        return (-pick["proj_xg"], -pick["model_prob"], -pick["edge_pct"], pick["event_id"])

    candidates = sorted(
        (pick for pick in picks
         if pick["decision"] in ("TOP PRIORITY", "STRONG LEAN", "PARLAY LEG")
         and -360 <= pick["selected_odds"] <= -185),
        key=rank,
    )
    pure = []
    mixed_25 = []
    mixed_35 = []
    for pick in candidates:
        if pick["target_line"] == "Over 2.5":
            pure.append(pick)
            if pick["mixed_parlay_eligible"]:
                mixed_25.append(pick)
        elif pick["target_line"] == "Over 3.5" and pick["mixed_parlay_eligible"]:
            mixed_35.append(pick)

    def unique_matches(legs):
        seen = set()
        unique = []
        for leg in legs:
            if leg["event_id"] not in seen:
                unique.append(leg)
                seen.add(leg["event_id"])
        return unique

    pure = unique_matches(pure)[:8]
    mixed = sorted(unique_matches(mixed_35 + mixed_25), key=rank)[:8]

    tickets = []
    for label, legs, minimum in (
        ("Pure Over 2.5 Slate Parlay", pure, 3),
        ("Mixed Over 2.5 + Over 3.5 Best-Value Parlay", mixed, 3),
    ):
        if len(legs) < minimum:
            continue
        combined_prob = float(np.prod([leg["model_prob"] for leg in legs]))
        decimal_odds = Decimal(1)
        for leg in legs:
            price = leg["selected_odds"]
            decimal_odds *= (Decimal(1) + Decimal(price) / 100 if price > 0
                             else Decimal(1) + Decimal(100) / abs(price))
        combined_odds = (
            f"+{round((decimal_odds - 1) * 100)}" if decimal_odds >= 2
            else f"{-round(100 / (decimal_odds - 1))}"
        )
        tickets.append({
            "ticket": label,
            "legs": legs,
            "combined_prob": round(combined_prob * 100, 1),
            "fair_odds": american_odds(combined_prob),
            "combined_odds": combined_odds,
        })
    return tickets


def append_market_log(picks, now_et):
    path = RESULTS_DIR / "daily_market_log.csv"
    if path.exists():
        with path.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            existing_rows = list(reader)
            existing_fields = reader.fieldnames or []
    else:
        existing_rows, existing_fields = [], []

    if existing_fields != MARKET_LOG_FIELDS:
        migrated_rows = []
        for row in existing_rows:
            migrated_rows.append({
                field: row.get(field, "") for field in MARKET_LOG_FIELDS
            })
        with path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=MARKET_LOG_FIELDS)
            writer.writeheader()
            writer.writerows(migrated_rows)
        existing_rows = migrated_rows

    today = now_et.strftime("%Y-%m-%d")
    seen = {
        (row.get("date_et"), row.get("event_id"), row.get("target_line"))
        for row in existing_rows
        if row.get("event_id")
    }
    new_rows = []
    for pick in picks:
        key = (today, pick["event_id"], pick["target_line"])
        if key in seen:
            continue
        seen.add(key)
        new_rows.append({
            "date_et": today,
            "event_id": pick["event_id"],
            "time_et": pick["time_et"],
            "league": pick["league"],
            "matchup": pick["matchup"],
            "target_line": pick["target_line"],
            "retail_book": pick["retail_book"],
            "odds": pick["selected_odds"],
            "proj_xg": pick["proj_xg"],
            "p25_pct": pick["p25_pct"],
            "p35_pct": pick["p35_pct"],
            "edge_pct": pick["edge_pct"],
            "decision": pick["decision"],
            "verdict": pick["verdict"],
        })
    if new_rows:
        with path.open("a", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=MARKET_LOG_FIELDS)
            writer.writerows(new_rows)


def main():
    api_key = os.environ.get("ODDS_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Missing ODDS_API_KEY secret")

    pools = {}
    for _, lbl, slug in LEAGUES:
        if slug:
            pools[lbl] = team_metrics(slug)

    qualifying, full_board, kickoffs = [], [], {}
    now_et = datetime.now(ET)

    for sport, lbl, _ in LEAGUES:
        for ev in get_events(api_key, sport):
            eid = ev["id"]
            ht, at = ev["home_team"], ev["away_team"]
            c_utc = datetime.fromisoformat(ev["commence_time"].replace("Z", "+00:00"))
            kickoffs[eid] = c_utc.astimezone(timezone.utc)
            c_et = c_utc.astimezone(ET)
            books = ev.get("bookmakers", [])

            event_books = get_alternates(api_key, sport, eid)
            main_point, main_over_price, main_book = select_main_total(books, event_books)

            o25, u25, book25 = select_total(books, event_books, 2.5)
            o35, u35, book35 = select_total(books, event_books, 3.5)
            sh_o25, sh_u25, _ = select_total(books, event_books, 2.5, SHARP_BOOKS)
            sharp_p25 = no_vig_over(sh_o25, sh_u25)
            pool = pools.get(lbl, {})
            hs, as_ = find_team(ht, pool), find_team(at, pool)

            flags = []
            event_info = {
                "event_id": eid, "sport": sport, "home_team": ht, "away_team": at,
                "matchup": f"{at} @ {ht}", "commence_time": ev["commence_time"],
            }
            flags.extend(tactical.lineup_flags(sport, event_info, (hs or {}).get("key_attackers", []),
                                               (as_ or {}).get("key_attackers", []), now_et))

            if hs and as_:
                for side, stats in (("HOME", hs), ("AWAY", as_)):
                    if stats.get("cache_fallback"):
                        flags.append(f"{side}_TACTICAL_CACHE_FALLBACK")
                    if stats.get("source") != "UNDERSTAT_XG":
                        flags.append(f"{side}_GOALS_BASED_ESTIMATE")
                    if stats.get("source") == "ESPN_SEASON_GOALS":
                        flags.append(f"{side}_SEASON_AVERAGES_FALLBACK")
                if hs["season_goals_for"] < 1.05 and as_["season_goals_for"] < 1.05:
                    flags.append("ANTI_STALEMATE")
                home_rate = "xg" if hs.get("source") == "UNDERSTAT_XG" else "goals"
                away_rate = "xg" if as_.get("source") == "UNDERSTAT_XG" else "goals"
                home_attack = 0.6 * hs[f"home_{home_rate}_for"] + 0.4 * hs[f"recent_{home_rate}_for"]
                home_defense = 0.6 * hs[f"home_{home_rate}_against"] + 0.4 * hs[f"recent_{home_rate}_against"]
                away_attack = 0.6 * as_[f"away_{away_rate}_for"] + 0.4 * as_[f"recent_{away_rate}_for"]
                away_defense = 0.6 * as_[f"away_{away_rate}_against"] + 0.4 * as_[f"recent_{away_rate}_against"]
                lh = (home_attack + away_defense) / 2
                la = (away_attack + home_defense) / 2
                proj_xg = lh + la
                true_p25, true_p35 = dixon_coles_half_goals(lh, la)
            else:
                proj_xg = true_p25 = true_p35 = None
                flags.append("TACTICAL_DATA_UNAVAILABLE")

            if lbl == "UCL" and is_ucl_knockout_first_leg(ev, c_et):
                flags.append("UCL_KNOCKOUT_FIRST_LEG")

            retail_p25 = no_vig_over(o25, u25)
            retail_p35 = no_vig_over(o35, u35)

            edge25 = (true_p25 - retail_p25) * 100.0 if true_p25 is not None and retail_p25 is not None else None
            edge35 = (true_p35 - retail_p35) * 100.0 if true_p35 is not None and retail_p35 is not None else None

            if sharp_p25 is not None and retail_p25 is not None:
                if (sharp_p25 - retail_p25) >= 0.025:
                    flags.append("SHARP_STEAM_OVER")
                if ((1.0 - sharp_p25) - (1.0 - retail_p25)) >= 0.045:
                    flags.append("SHARP_UNDER_STEAM")

            verdict25, decision25 = evaluate_verdict(2.5, proj_xg, true_p25, edge25, o25)
            verdict35, decision35 = evaluate_verdict(3.5, proj_xg, true_p35, edge35, o35)

            o25_str = f"{BOOK_NAMES[book25]} {o25:+d}" if o25 is not None else "Odds Unavailable"
            o35_str = f"{BOOK_NAMES[book35]} {o35:+d}" if o35 is not None else "Odds Unavailable"
            fd_line = f"{BOOK_NAMES[main_book]} Over {main_point} ({main_over_price:+d})" if main_point is not None else "Odds Unavailable"

            row = {
                **event_info,
                "time_et": c_et.strftime("%a %I:%M %p ET"),
                "league": lbl,
                "matchup": f"{at} @ {ht}",
                "retail_book": BOOK_NAMES[main_book] if main_book else "Odds Unavailable",
                "book_25": BOOK_NAMES[book25] if book25 else None,
                "book_35": BOOK_NAMES[book35] if book35 else None,
                "fd_o25": o25_str,
                "fd_o35": o35_str,
                "main_point": main_point,
                "main_over_price": main_over_price,
                "fd_line": fd_line,
                "proj_xg": round(proj_xg, 2) if proj_xg is not None else None,
                "home_tactical_proxies": hs,
                "away_tactical_proxies": as_,
                "p25_pct": round(true_p25 * 100.0, 1) if true_p25 is not None else None,
                "p35_pct": round(true_p35 * 100.0, 1) if true_p35 is not None else None,
                "verdict_25": verdict25,
                "verdict_35": verdict35,
                "edge_25_pct": round(edge25, 1) if edge25 is not None else None,
                "edge_35_pct": round(edge35, 1) if edge35 is not None else None,
                "flags": flags,
            }
            full_board.append(row)
            for line, verdict, decision, edge, probability, odds, book in (
                (2.5, verdict25, decision25, edge25, true_p25, o25, book25),
                (3.5, verdict35, decision35, edge35, true_p35, o35, book35),
            ):
                if decision != "PASS":
                    qualifying.append({
                        **row,
                        "retail_book": BOOK_NAMES[book],
                        "target_line": f"Over {line:.1f}",
                        "verdict": verdict,
                        "model_prob": round(probability, 4),
                        "mixed_parlay_eligible": probability >= 0.68 if line == 2.5 else proj_xg >= 3.75,
                        "edge_pct": round(edge, 1),
                        "selected_odds": odds,
                        "decision": decision,
                    })

    rank_map = {"TOP PRIORITY": 0, "STRONG LEAN": 1, "PARLAY LEG": 2}
    qualifying.sort(key=lambda x: (rank_map.get(x["decision"], 9), -x["edge_pct"]))
    full_board.sort(key=lambda x: (x["proj_xg"] is None, -(x["proj_xg"] or 0)))

    parlays = build_parlays(qualifying)

    (RESULTS_DIR / "soccer_slate.json").write_text(
        json.dumps(
            {
                "generated_at_et": now_et.strftime("%Y-%m-%d %I:%M %p ET"),
                "pick_count": len(qualifying),
                "slate_count": len(full_board),
                "picks": qualifying,
                "full_board": full_board,
                "parlays": parlays,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    md = [
        f"# Soccer Sharp Overs Slate (2.5 / 3.5) — {now_et.strftime('%Y-%m-%d %I:%M %p ET')}",
        "",
        "## Qualifying Half-Goal Plays (Including Parlay-Only Legs)",
        "",
    ]
    if qualifying:
        md.extend([
            "| Rank | Time (ET) | League | Matchup | Market O2.5 | Market O3.5 | Proj xG | Clearance Call | Edge | Decision |",
            "|---:|---|---|---|---|---|---:|---|---:|---|",
        ])
        for i, p in enumerate(sorted(qualifying, key=lambda pick: kickoffs[pick["event_id"]]), 1):
            md.append(
                f"| {i} | {p['time_et']} | {p['league']} | {p['matchup']} | "
                f"{p['fd_o25']} | {p['fd_o35']} | {p['proj_xg']:.2f} | "
                f"**{p['verdict']}** | {p['edge_pct']:+.1f}% | **{p['decision']}** |"
            )
    else:
        md.append("*No matches met the qualifying thresholds on this slate.*")

    md.extend([
        "", "## Parlays (No Duplicate Matches Per Ticket)", "",
        "Parlays require 3–8 qualifying legs priced from -360 to -185. "
        "Combined odds are indicative products of listed individual prices; "
        "mixed-book prices may not be available on a single ticket.", "",
    ])
    if parlays:
        for par in parlays:
            md.append(
                f"### {par['ticket']} — Total Legs: **{len(par['legs'])}** | "
                f"Combined Odds: **{par['combined_odds']}** | "
                f"Est. Hit Prob: **{par['combined_prob']}%** (fair {par['fair_odds']})"
            )
            md.extend([
                "",
                "| Leg # | Time (ET) | League | Matchup | Pick | Market Price | Proj xG |",
                "|---:|---|---|---|---|---|---:|",
            ])
            for i, lg in enumerate(sorted(par["legs"], key=lambda leg: kickoffs[leg["event_id"]]), 1):
                md.append(
                    f"| {i} | {lg['time_et']} | {lg['league']} | {lg['matchup']} | "
                    f"{lg['target_line']} | {lg['retail_book']} {lg['selected_odds']:+d} | "
                    f"{lg['proj_xg']:.2f} |"
                )
            md.append("")
    else:
        md.append("*Not enough qualifying selections for a parlay.*")

    md.extend([
        "",
        "## Full 96-Hour Match Board",
        "",
        "| Time (ET) | League | Matchup | Proj xG | P(O2.5) | P(O3.5) | FD Line / Fallback | Verdict 2.5 | Verdict 3.5 | Flags |",
        "|---|---|---|---:|---:|---:|---|---|---|---|",
    ])
    if full_board:
        for match in full_board:
            xg = f"{match['proj_xg']:.2f}" if match["proj_xg"] is not None else "Unavailable"
            p25 = f"{match['p25_pct']:.1f}%" if match["p25_pct"] is not None else "Unavailable"
            p35 = f"{match['p35_pct']:.1f}%" if match["p35_pct"] is not None else "Unavailable"
            md.append(
                f"| {match['time_et']} | {match['league']} | {match['matchup']} | "
                f"{xg} | {p25} | {p35} | "
                f"{match['fd_line']} | {match['verdict_25']} | {match['verdict_35']} | {', '.join(match['flags']) or '—'} |"
            )
    else:
        md.append("| — | — | No matches scheduled in the next 96 hours | — | — | — | — | — | — | — |")

    (RESULTS_DIR / "README.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    append_market_log(qualifying, now_et)
    scorecard.archive(RESULTS_DIR / "soccer_history.jsonl", datetime.now(timezone.utc).isoformat(),
                      full_board, qualifying, parlays)
    scorecard.update(RESULTS_DIR, datetime.now(timezone.utc))


if __name__ == "__main__":
    main()

