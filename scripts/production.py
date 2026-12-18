import csv
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytz
import requests
from scipy.stats import poisson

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

RETAIL_BOOKS = ["fanduel", "draftkings"]
SHARP_BOOKS = ["pinnacle"]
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
        return max(0.01, min(0.99, po - 0.022))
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

    out = {}
    for _, info in raw.items():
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

        out[clean_name(title)] = {
            "h_npxg": blend(hm, "npxG", "xG", 1.35),
            "h_npxga": blend(hm, "npxGA", "xGA", 1.15),
            "a_npxg": blend(am, "npxG", "xG", 1.10),
            "a_npxga": blend(am, "npxGA", "xGA", 1.35),
            "avg_npxg": float(np.mean(all_npxg)) if all_npxg else 1.25,
            "avg_deep": float(np.mean(all_deep[-8:])) if all_deep else 6.0,
            "avg_ppda": float(np.mean(all_ppda[-8:])) if all_ppda else 11.0,
            "rest_days": rest_days,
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
            params={"apiKey": api_key, "regions": "us,eu", "markets": "h2h,totals", "oddsFormat": "american"},
            timeout=20,
        )
        if r.status_code == 404:
            return []
        r.raise_for_status()
        now_u = datetime.now(timezone.utc)
        cut = now_u + timedelta(hours=48)
        evs = [e for e in r.json() if now_u <= datetime.fromisoformat(e["commence_time"].replace("Z", "+00:00")) <= cut]
        print(f"[INFO] {sport}: {len(evs)} matches in next 48h")
        return evs
    except Exception as exc:
        print(f"[WARN] {sport}: {exc}")
        return []

def get_alternates(api_key, sport, eid):
    base = "https://" + "api.the-odds-api" + ".com"
    url = f"{base}/v4/sports/{sport}/events/{eid}/odds"
    ret_alt, shp_alt = {}, {}
    try:
        r = requests.get(
            url,
            params={"apiKey": api_key, "regions": "us,eu", "markets": "alternate_totals", "oddsFormat": "american"},
            timeout=15,
        )
        if r.status_code != 200:
            return ret_alt, shp_alt
        books = r.json().get("bookmakers", [])
        rb = find_book(books, RETAIL_BOOKS)
        sb = find_book(books, SHARP_BOOKS)
        for bk, out in [(rb, ret_alt), (sb, shp_alt)]:
            if not bk:
                continue
            for m in bk.get("markets", []):
                if m.get("key") == "alternate_totals":
                    for o in m.get("outcomes", []):
                        pt = o.get("point")
                        if pt is not None:
                            out.setdefault(float(pt), {})[o.get("name")] = int(o["price"])
    except Exception:
        pass
    return ret_alt, shp_alt

def extract_totals(book, pt_target):
    if not book:
        return None, None
    ov = un = None
    for m in book.get("markets", []):
        if m.get("key") == "totals":
            for o in m.get("outcomes", []):
                if o.get("point") is not None and float(o["point"]) == pt_target:
                    if o.get("name") == "Over":
                        ov = int(o["price"])
                    elif o.get("name") == "Under":
                        un = int(o["price"])
    return ov, un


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
        (row.get("date_et"), row.get("event_id"))
        for row in existing_rows
        if row.get("event_id")
    }
    new_rows = []
    for pick in picks:
        key = (today, pick["event_id"])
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

    qualifying, full_board = [], []
    now_et = datetime.now(ET)

    for sport, lbl, _ in LEAGUES:
        for ev in get_events(api_key, sport):
            eid = ev["id"]
            ht, at = ev["home_team"], ev["away_team"]
            c_utc = datetime.fromisoformat(ev["commence_time"].replace("Z", "+00:00"))
            c_et = c_utc.astimezone(ET)
            books = ev.get("bookmakers", [])

            retail_bk = find_book(books, RETAIL_BOOKS)
            retail_source = {
                "fanduel": "FanDuel",
                "draftkings": "DraftKings",
            }.get(retail_bk.get("key")) if retail_bk else "N/A"
            sharp_bk = find_book(books, SHARP_BOOKS)

            h_ml = a_ml = None
            for m in (retail_bk or {}).get("markets", []):
                if m.get("key") == "h2h":
                    for o in m.get("outcomes", []):
                        if o.get("name") == ht:
                            h_ml = int(o["price"])
                        elif o.get("name") == at:
                            a_ml = int(o["price"])

            fd_o25, fd_u25 = extract_totals(retail_bk, 2.5)
            fd_o35, fd_u35 = extract_totals(retail_bk, 3.5)
            sh_o25, sh_u25 = extract_totals(sharp_bk, 2.5)
            sh_o35, sh_u35 = extract_totals(sharp_bk, 3.5)

            ret_alt, shp_alt = get_alternates(api_key, sport, eid)
            if fd_o25 is None and 2.5 in ret_alt:
                fd_o25, fd_u25 = ret_alt[2.5].get("Over"), ret_alt[2.5].get("Under")
            if fd_o35 is None and 3.5 in ret_alt:
                fd_o35, fd_u35 = ret_alt[3.5].get("Over"), ret_alt[3.5].get("Under")
            if sh_o25 is None and 2.5 in shp_alt:
                sh_o25, sh_u25 = shp_alt[2.5].get("Over"), shp_alt[2.5].get("Under")
            if sh_o35 is None and 3.5 in shp_alt:
                sh_o35, sh_u35 = shp_alt[3.5].get("Over"), shp_alt[3.5].get("Under")

            display_o25 = fd_o25 if retail_source == "FanDuel" else None
            display_o35 = fd_o35 if retail_source == "FanDuel" else None
            sharp_p25 = no_vig_over(sh_o25, sh_u25)
            sharp_p35 = no_vig_over(sh_o35, sh_u35)
            ref_p25 = sharp_p25 if sharp_p25 is not None else no_vig_over(fd_o25, fd_u25)
            if ref_p25 is None:
                ref_p25 = 0.50

            mkt_total_est = total_xg_from_over25(ref_p25)
            pool = ucl_pool if lbl == "UCL" else pools.get(lbl, {})
            hs, as_ = find_team(ht, pool), find_team(at, pool)

            flags = []
            blocked = ""

            if hs and as_:
                if hs["avg_npxg"] < 1.05 and as_["avg_npxg"] < 1.05:
                    blocked = "ANTI_STALEMATE"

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
                proj_xg = 0.75 * mkt_total_est + 0.25 * 2.75
                lh, la = proj_xg * 0.54, proj_xg * 0.46

            if lbl == "UCL" and is_ucl_knockout_first_leg(ev, c_et):
                proj_xg = max(1.50, proj_xg - 0.25)
                lh, la = max(0.75, lh - 0.125), max(0.75, la - 0.125)
                flags.append("UCL_KNOCKOUT_FIRST_LEG")

            dc_p25, dc_p35 = dixon_coles_half_goals(lh, la)
            sharp_weight = 0.65 if lbl == "UCL" else 0.55
            model_weight = 1.0 - sharp_weight
            true_p25 = (sharp_weight * sharp_p25 + model_weight * dc_p25) if sharp_p25 is not None else dc_p25
            true_p35 = (sharp_weight * sharp_p35 + model_weight * dc_p35) if sharp_p35 is not None else dc_p35

            fd_imp25 = implied_prob(fd_o25) if fd_o25 is not None else 0.524
            fd_imp35 = implied_prob(fd_o35) if fd_o35 is not None else max(0.25, true_p35 - 0.02)
            retail_p25 = no_vig_over(fd_o25, fd_u25)

            edge25 = round((true_p25 - fd_imp25) * 100.0, 1)
            edge35 = round((true_p35 - fd_imp35) * 100.0, 1)

            if sharp_p25 is not None and retail_p25 is not None:
                if (sharp_p25 - retail_p25) >= 0.025:
                    flags.append("SHARP_STEAM_OVER")
                if ((1.0 - sharp_p25) - (1.0 - retail_p25)) >= 0.045:
                    blocked = "SHARP_UNDER_STEAM"

            dec = "PASS"
            verdict = f"PASS (2.5: {edge25:+.1f}% | 3.5: {edge35:+.1f}%)"
            best_edge = max(edge25, edge35)
            win_prob = true_p25
            target_line = "None"
            selected_odds = "N/A"

            if blocked:
                verdict = f"BLOCKED ({blocked})"
            elif (
                proj_xg >= 3.30
                and edge35 >= 3.5
                and fd_o35 is not None
                and retail_source == "FanDuel"
            ):
                dec = "TOP PRIORITY" if (edge35 >= 6.0 or (proj_xg >= 3.15 and edge35 > 0)) else "STRONG LEAN"
                if edge35 < 4.0 and dec != "TOP PRIORITY":
                    dec = "LEAN"
                verdict = f"CLEARS 3.5 (FD Over 3.5 {fd_o35:+d})"
                best_edge = edge35
                win_prob = true_p35
                target_line = "Over 3.5"
                selected_odds = fd_o35
            elif (
                proj_xg >= 2.75
                and edge25 >= 2.5
                and fd_o25 is not None
                and retail_source == "FanDuel"
            ):
                if edge25 >= 6.0 or (proj_xg >= 3.15 and edge25 > 0):
                    dec = "TOP PRIORITY"
                elif edge25 >= 4.0:
                    dec = "STRONG LEAN"
                else:
                    dec = "LEAN"
                verdict = f"CLEARS 2.5 (FD Over 2.5 {fd_o25:+d})"
                best_edge = edge25
                win_prob = true_p25
                target_line = "Over 2.5"
                selected_odds = fd_o25

            o25_str = f"{display_o25:+d}" if display_o25 is not None else "N/A"
            o35_str = f"{display_o35:+d}" if display_o35 is not None else "N/A"

            row = {
                "event_id": eid,
                "time_et": c_et.strftime("%a %I:%M %p ET"),
                "league": lbl,
                "matchup": f"{at} @ {ht}",
                "retail_book": retail_source,
                "fd_o25": o25_str,
                "fd_o35": o35_str,
                "proj_xg": round(proj_xg, 2),
                "p25_pct": round(true_p25 * 100.0, 1),
                "p35_pct": round(true_p35 * 100.0, 1),
                "target_line": target_line,
                "verdict": verdict,
                "model_prob": round(win_prob, 4),
                "edge_pct": best_edge,
                "selected_odds": selected_odds,
                "decision": dec,
                "flags": flags,
            }
            full_board.append(row)
            if dec != "PASS":
                qualifying.append(row)

    rank_map = {"TOP PRIORITY": 0, "STRONG LEAN": 1, "LEAN": 2}
    qualifying.sort(key=lambda x: (rank_map.get(x["decision"], 9), -x["edge_pct"]))
    full_board.sort(key=lambda x: (-x["proj_xg"], -x["edge_pct"]))

    parlays, used = [], set()
    for idx, size in enumerate([2, 3], start=1):
        legs = []
        for p in qualifying:
            if p["event_id"] not in used and len(legs) < size:
                legs.append(p)
                used.add(p["event_id"])
        if len(legs) == size:
            cp = float(np.prod([x["model_prob"] for x in legs]))
            lbl_p = "2-Leg Core" if idx == 1 else "3-Leg Value"
            parlays.append({
                "ticket": f"Parlay #{idx} ({lbl_p})",
                "legs": legs,
                "combined_prob": round(cp * 100, 1),
                "fair_odds": american_odds(cp),
            })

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
        f"# Soccer Sharp Overs Slate (FanDuel 2.5 / 3.5) — {now_et.strftime('%Y-%m-%d %I:%M %p ET')}",
        "",
        "## Qualifying Half-Goal Plays (Clears 2.5 or 3.5)",
        "",
    ]
    if qualifying:
        md.extend([
            "| Rank | Time (ET) | League | Matchup | FD O2.5 | FD O3.5 | Proj xG | Clearance Call | Edge | Decision |",
            "|---:|---|---|---|---|---|---:|---|---:|---|",
        ])
        for i, p in enumerate(qualifying, 1):
            fs = f" ({', '.join(p['flags'])})" if p["flags"] else ""
            md.append(
                f"| {i} | {p['time_et']} | {p['league']} | {p['matchup']}{fs} | "
                f"{p['fd_o25']} | {p['fd_o35']} | {p['proj_xg']:.2f} | "
                f"**{p['verdict']}** | +{p['edge_pct']:.1f}% | **{p['decision']}** |"
            )
    else:
        md.append("*No matches cleared the +2.5% Over 2.5 or +3.5% Over 3.5 sharp edge threshold on this slate.*")

    md.extend(["", "## Top Parlays (2–3 Legs, Zero Overlap)", ""])
    if parlays:
        for par in parlays:
            md.append(f"### {par['ticket']} — Est. Hit Prob: **{par['combined_prob']}%** ({par['fair_odds']})")
            for lg in par["legs"]:
                md.append(
                    f"- **[{lg['league']}]** {lg['matchup']} ({lg['time_et']}) — "
                    f"**{lg['verdict']}** | Proj xG: {lg['proj_xg']:.2f} | Edge: +{lg['edge_pct']:.1f}% (`{lg['decision']}`)"
                )
            md.append("")
    else:
        md.append("*Fewer than 2 qualifying plays available for parlay construction.*")

    md.extend([
        "",
        "## Full 48-Hour Match Board",
        "",
        "| Time (ET) | League | Matchup | Proj xG | P(O2.5) | P(O3.5) | FanDuel O2.5 | FanDuel O3.5 | Verdict |",
        "|---|---|---|---:|---:|---:|---:|---:|---|",
    ])
    if full_board:
        for match in full_board:
            md.append(
                f"| {match['time_et']} | {match['league']} | {match['matchup']} | "
                f"{match['proj_xg']:.2f} | {match['p25_pct']:.1f}% | {match['p35_pct']:.1f}% | "
                f"{match['fd_o25']} | {match['fd_o35']} | {match['verdict']} |"
            )
    else:
        md.append("| — | — | No matches scheduled in the next 48 hours | — | — | — | — | — | PASS |")

    (RESULTS_DIR / "README.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    append_market_log(qualifying, now_et)


if __name__ == "__main__":
    main()

