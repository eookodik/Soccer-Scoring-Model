import csv
import json
import os
import re
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import numpy as np
import pytz
import requests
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
    ("soccer_uefa_champs_league", "UCL", None),
    ("soccer_epl", "EPL", "EPL"),
    ("soccer_spain_la_liga", "La Liga", "La_liga"),
    ("soccer_germany_bundesliga", "Bundesliga", "Bundesliga"),
    ("soccer_italy_serie_a", "Serie A", "Serie_A"),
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
    s = name.lower().strip()
    for t in ["fc", "cf", "afc", "sc", "ac", "as", "ssc", "vfl", "vfb", "rb", "1.", "de", "real", "club"]:
        s = re.sub(rf"\b{re.escape(t)}\b", "", s)
    return re.sub(r"[^a-z0-9]", "", s)

def fetch_sharp_metrics(slug):
    if not slug:
        return {}
    now = datetime.now(timezone.utc)
    yr = now.year if now.month >= 8 else now.year - 1
    base = "https://" + "understat" + ".com"
    url = f"{base}/league/{slug}/{yr}"
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=25)
        r.raise_for_status()
        m = re.search(r"teamsData\s*=\s*JSON\.parse\('([^']+)'\)", r.text)
        if not m:
            return {}
        raw = json.loads(m.group(1).encode("utf-8").decode("unicode_escape"))
    except Exception as exc:
        print(f"[WARN] Understat {slug}: {exc}")
        return {}

    try:
        players = tactical.embedded_json(r.text, "playersData")
    except (ValueError, KeyError, TypeError) as exc:
        print(f"[WARN] Understat {slug} player data: {exc}")
        players = []

    out = {}
    for team_id, info in raw.items():
        title, hist = info.get("title", ""), info.get("history", [])
        if not title or not hist:
            continue
        hm = [x for x in hist if x.get("h_a") == "h"]
        am = [x for x in hist if x.get("h_a") == "a"]

        def blend(rows, key, alt_key, default=1.25):
            if not rows:
                return default
            vals = [float(x.get(key, x.get(alt_key, default))) for x in rows]
            rec = vals[-6:]
            w = np.exp(np.linspace(-1.0, 0.0, len(rec)))
            w /= w.sum()
            return 0.60 * float(np.mean(vals)) + 0.40 * float(np.dot(rec, w))

        def ppda_val(row):
            p = row.get("ppda", {})
            if isinstance(p, dict) and float(p.get("def", 0)) > 0:
                return float(p.get("att", 10.0)) / float(p.get("def", 1.0))
            return 11.0

        all_npxg = [float(x.get("npxG", x.get("xG", 1.25))) for x in hist]
        all_deep = [float(x.get("deep", 6.0)) for x in hist]
        all_ppda = [ppda_val(x) for x in hist]

        rest_days = 7.0
        last_dt_str = hist[-1].get("date", "")
        if last_dt_str:
            try:
                last_dt = datetime.strptime(last_dt_str[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                rest_days = max(2.0, (now - last_dt).total_seconds() / 86400.0)
            except Exception:
                pass

        try:
            matches = tactical.recent_matches(r.text, team_id, now)
        except (ValueError, KeyError, TypeError) as exc:
            print(f"[WARN] Understat {slug} match data: {exc}")
            matches = []
        stars = sorted(
            (player for player in players
             if clean_name(player.get("team_title", "")) == clean_name(title)
             and int(player.get("goals", 0)) >= 3),
            key=lambda player: (-int(player["goals"]), player["player_name"]),
        )[:2]
        out[clean_name(title)] = {
            "h_npxg": blend(hm, "npxG", "xG", 1.35),
            "h_npxga": blend(hm, "npxGA", "xGA", 1.15),
            "a_npxg": blend(am, "npxG", "xG", 1.10),
            "a_npxga": blend(am, "npxGA", "xGA", 1.35),
            "avg_npxg": float(np.mean(all_npxg)) if all_npxg else 1.25,
            "avg_deep": float(np.mean(all_deep[-8:])) if all_deep else 6.0,
            "avg_ppda": float(np.mean(all_ppda[-8:])) if all_ppda else 11.0,
            "rest_days": rest_days,
            "recent_matches": matches,
            "key_attackers": [player["player_name"] for player in stars],
        }
    return out

def find_team(name, pool):
    n = clean_name(name)
    if n in pool:
        return pool[n]
    for k, v in pool.items():
        if n and (n in k or k in n):
            return v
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


def total_xg_from_over25(probability):
    probability = max(0.001, min(0.999, probability))
    low, high = 0.1, 8.0
    for _ in range(60):
        middle = (low + high) / 2.0
        if 1.0 - poisson.cdf(2, middle) < probability:
            low = middle
        else:
            high = middle
    return (low + high) / 2.0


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
    if edge is None or odds is None:
        return "PASS — Odds Unavailable", "PASS"
    if line == 2.5 and proj_xg >= 3.10 and probability >= 0.61:
        if -360 <= odds < -240:
            return "PARLAY LEG (Over 2.5) — Parlay-Only", "PARLAY LEG"
        if odds >= -240:
            decision = "TOP PRIORITY" if proj_xg >= 3.35 else "STRONG LEAN"
            return f"CLEARS 2.5 ({decision})", decision
    if line == 3.5 and proj_xg >= 3.65 and probability >= 0.55 and odds >= -185:
        decision = "TOP PRIORITY" if proj_xg >= 3.90 else "STRONG LEAN"
        return f"CLEARS 3.5 ({decision})", decision
    return f"PASS ({edge:+.1f}%)", "PASS"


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

    pools, ucl_pool = {}, {}
    for _, lbl, slug in LEAGUES:
        if slug:
            p = fetch_sharp_metrics(slug)
            pools[lbl] = p
            ucl_pool.update(p)

    qualifying, full_board, kickoffs = [], [], {}
    understat = tactical.Understat()
    now_et = datetime.now(ET)

    for sport, lbl, _ in LEAGUES:
        for ev in get_events(api_key, sport):
            eid = ev["id"]
            ht, at = ev["home_team"], ev["away_team"]
            c_utc = datetime.fromisoformat(ev["commence_time"].replace("Z", "+00:00"))
            kickoffs[eid] = c_utc.astimezone(timezone.utc)
            c_et = c_utc.astimezone(ET)
            books = ev.get("bookmakers", [])

            retail_bk = find_book(books, RETAIL_BOOKS)
            event_books = get_alternates(api_key, sport, eid)
            main_point, main_over_price, main_book = select_main_total(books, event_books)

            h_ml = a_ml = None
            for m in (retail_bk or {}).get("markets", []):
                if m.get("key") == "h2h":
                    for o in m.get("outcomes", []):
                        if o.get("name") == ht:
                            h_ml = int(o["price"])
                        elif o.get("name") == at:
                            a_ml = int(o["price"])

            o25, u25, book25 = select_total(books, event_books, 2.5)
            o35, u35, book35 = select_total(books, event_books, 3.5)
            sh_o25, sh_u25, _ = select_total(books, event_books, 2.5, SHARP_BOOKS)
            sh_o35, sh_u35, _ = select_total(books, event_books, 3.5, SHARP_BOOKS)

            sharp_p25 = no_vig_over(sh_o25, sh_u25)
            sharp_p35 = no_vig_over(sh_o35, sh_u35)
            ref_p25 = sharp_p25 if sharp_p25 is not None else no_vig_over(o25, u25)
            mkt_total_est = total_xg_from_over25(ref_p25) if ref_p25 is not None else None
            pool = ucl_pool if lbl == "UCL" else pools.get(lbl, {})
            hs, as_ = find_team(ht, pool), find_team(at, pool)

            flags = []
            event_info = {
                "event_id": eid, "sport": sport, "home_team": ht, "away_team": at,
                "matchup": f"{at} @ {ht}", "commence_time": ev["commence_time"],
            }
            flags.extend(tactical.lineup_flags(sport, event_info, (hs or {}).get("key_attackers", []),
                                               (as_ or {}).get("key_attackers", []), now_et))

            if hs and as_:
                if hs["avg_npxg"] < 1.05 and as_["avg_npxg"] < 1.05:
                    flags.append("ANTI_STALEMATE")

                rl_h = 0.5 * (hs["h_npxg"] + as_["a_npxga"]) + 0.11
                rl_a = 0.5 * (as_["a_npxg"] + hs["h_npxga"]) + 0.11
                tactical_xg = rl_h + rl_a

                if hs["avg_ppda"] < 10.5 and as_["avg_ppda"] < 10.5 and (hs["avg_deep"] + as_["avg_deep"]) >= 14.5:
                    tactical_xg += 0.22
                    flags.append("HIGH_PRESS_SHOOTOUT")

                if hs["rest_days"] <= 3.5 or as_["rest_days"] <= 3.5:
                    tactical_xg -= 0.15
                    flags.append("CONGESTION_FATIGUE")

                if ((h_ml is not None and h_ml <= -260 and as_["avg_ppda"] > 13.0) or
                        (a_ml is not None and a_ml <= -260 and hs["avg_ppda"] > 13.0)):
                    tactical_xg -= 0.22
                    flags.append("BUS_PARKING_RISK")

                proj_xg = tactical_xg
                sr = rl_h / max(0.25, (rl_h + rl_a))
                lh, la = proj_xg * sr, proj_xg * (1.0 - sr)
            else:
                proj_xg = 0.75 * mkt_total_est + 0.25 * 2.75 if mkt_total_est is not None else 2.75
                if mkt_total_est is None:
                    flags.append("NO_MARKET_BASELINE")
                lh, la = proj_xg * 0.54, proj_xg * 0.46

            if lbl == "UCL" and is_ucl_knockout_first_leg(ev, c_et):
                proj_xg = max(1.50, proj_xg - 0.25)
                lh, la = max(0.75, lh - 0.125), max(0.75, la - 0.125)
                flags.append("UCL_KNOCKOUT_FIRST_LEG")

            home_tactics = understat.team(hs) if hs else None
            away_tactics = understat.team(as_) if as_ else None
            tactical_delta = tactical.adjustment(home_tactics, away_tactics)
            if home_tactics is None or away_tactics is None:
                flags.append("TACTICAL_DATA_UNAVAILABLE")
            else:
                scale = (lh + la + tactical_delta) / (lh + la)
                lh, la = lh * scale, la * scale
                proj_xg += tactical_delta

            dc_p25, dc_p35 = dixon_coles_half_goals(lh, la)
            sharp_weight = 0.65 if lbl == "UCL" else 0.55
            model_weight = 1.0 - sharp_weight
            true_p25 = (sharp_weight * sharp_p25 + model_weight * dc_p25) if sharp_p25 is not None else dc_p25
            true_p35 = (sharp_weight * sharp_p35 + model_weight * dc_p35) if sharp_p35 is not None else dc_p35

            retail_p25 = no_vig_over(o25, u25)
            retail_p35 = no_vig_over(o35, u35)

            edge25 = (true_p25 - retail_p25) * 100.0 if retail_p25 is not None else None
            edge35 = (true_p35 - retail_p35) * 100.0 if retail_p35 is not None else None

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
                "proj_xg": round(proj_xg, 2),
                "tactical_xg_delta": round(tactical_delta, 3),
                "home_tactical_proxies": home_tactics,
                "away_tactical_proxies": away_tactics,
                "p25_pct": round(true_p25 * 100.0, 1),
                "p35_pct": round(true_p35 * 100.0, 1),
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
    full_board.sort(key=lambda x: -x["proj_xg"])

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
            md.append(
                f"| {match['time_et']} | {match['league']} | {match['matchup']} | "
                f"{match['proj_xg']:.2f} | {match['p25_pct']:.1f}% | {match['p35_pct']:.1f}% | "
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

