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

BOOKS = ["fanduel", "draftkings", "betmgm", "caesars", "pointsbetus"]

def implied_prob(odds):
    if odds is None:
        return 0.0
    return abs(odds) / (abs(odds) + 100.0) if odds < 0 else 100.0 / (odds + 100.0)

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

def fetch_xg(slug):
    if not slug:
        return {}
    now = datetime.now(timezone.utc)
    yr = now.year if now.month >= 8 else now.year - 1
    url = f"https://understat.com{slug}/{yr}"

    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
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

        def blend(rows, key, default=1.35):
            if not rows:
                return default
            vals = [float(x.get(key, default)) for x in rows]
            rec = vals[-6:]
            w = np.exp(np.linspace(-1.0, 0.0, len(rec)))
            w /= w.sum()
            return 0.65 * float(np.mean(vals)) + 0.35 * float(np.dot(rec, w))

        all_xg = [float(x.get("xG", 1.35)) for x in hist]
        out[clean_name(title)] = {
            "h_xg": blend(hm, "xG", 1.45),
            "h_xga": blend(hm, "xGA", 1.25),
            "a_xg": blend(am, "xG", 1.20),
            "a_xga": blend(am, "xGA", 1.45),
            "avg_xg": float(np.mean(all_xg)) if all_xg else 1.35,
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

def over_probs(lh, la, rho=-0.10):
    mat = np.zeros((11, 11))
    for i in range(11):
        for j in range(11):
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
    o15 = float(1.0 - (p0 + p1))
    o25 = float(1.0 - (p0 + p1 + p2))
    o20 = float(o25 / max(1e-6, 1.0 - p2))
    return o15, o20, o25

def pick_book(books):
    if not books:
        return None
    by_k = {b.get("key", ""): b for b in books}
    for b in BOOKS:
        if b in by_k:
            return by_k[b]
    return books[0]

def get_events(key, sport):
    url = "https://api.the-odds-api" + f".com/v4/sports/{sport}/odds"
    try:
        r = requests.get(
            url,
            params={"apiKey": key, "regions": "us", "markets": "h2h,totals", "oddsFormat": "american"},
            timeout=20,
        )
        if r.status_code == 404:
            return []
        r.raise_for_status()
        now_u = datetime.now(timezone.utc)
        cut = now_u + timedelta(hours=48)
        evs = [e for e in r.json() if now_u <= datetime.fromisoformat(e["commence_time"].replace("Z", "+00:00")) <= cut]
        print(f"[INFO] {sport}: {len(evs)} matches")
        return evs
    except Exception as exc:
        print(f"[WARN] {sport}: {exc}")
        return []

def get_alt(key, sport, eid):
    url = "https://api.the-odds-api" + f".com/v4/sports/{sport}/events/{eid}/odds"
    alt = {}
    try:
        r = requests.get(
            url,
            params={"apiKey": key, "regions": "us", "markets": "alternate_totals", "oddsFormat": "american"},
            timeout=15,
        )
        if r.status_code != 200:
            return alt
        bk = pick_book(r.json().get("bookmakers", []))
        if not bk:
            return alt
        for m in bk.get("markets", []):
            if m.get("key") == "alternate_totals":
                for o in m.get("outcomes", []):
                    if o.get("name") == "Over" and o.get("point") is not None:
                        alt[float(o["point"])] = int(o["price"])
    except Exception:
        pass
    return alt

def tier_label(edge, xg):
    if edge >= 6.0 or (xg >= 3.15 and edge >= 2.5):
        return "TOP PRIORITY"
    if edge >= 4.0:
        return "STRONG LEAN"
    if edge >= 2.5:
        return "LEAN"
    return "PASS"

def main():
    api_key = os.environ.get("ODDS_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Missing ODDS_API_KEY secret")

    pools, ucl_pool = {}, {}
    for _, lbl, slug in LEAGUES:
        if slug:
            p = fetch_xg(slug)
            pools[lbl] = p
            ucl_pool.update(p)

    picks, blocked = [], []
    now_et = datetime.now(ET)

    for sport, lbl, _ in LEAGUES:
        for ev in get_events(api_key, sport):
            eid = ev["id"]
            ht, at = ev["home_team"], ev["away_team"]
            c_utc = datetime.fromisoformat(ev["commence_time"].replace("Z", "+00:00"))
            c_et = c_utc.astimezone(ET)
            bk = pick_book(ev.get("bookmakers", []))
            if not bk:
                continue

            h_ml = a_ml = o_price = None
            pt = 2.5
            for m in bk.get("markets", []):
                if m.get("key") == "h2h":
                    for o in m.get("outcomes", []):
                        if o.get("name") == ht:
                            h_ml = int(o["price"])
                        elif o.get("name") == at:
                            a_ml = int(o["price"])
                elif m.get("key") == "totals":
                    for o in m.get("outcomes", []):
                        if o.get("name") == "Over" and o.get("point") is not None:
                            pt = float(o["point"])
                            o_price = int(o["price"])
            if o_price is None:
                continue

            mkt_est = pt + (implied_prob(o_price) - 0.524) * 2.2
            pool = ucl_pool if lbl == "UCL" else pools.get(lbl, {})
            hs, as_ = find_team(ht, pool), find_team(at, pool)

            if hs and as_:
                if hs["avg_xg"] < 1.15 and as_["avg_xg"] < 1.15:
                    blocked.append(f"{lbl}: {at} @ {ht} (ANTI_STALEMATE)")
                    continue
                rl_h = 0.5 * (hs["h_xg"] + as_["a_xga"])
                rl_a = 0.5 * (as_["a_xg"] + hs["h_xga"])
                rt = rl_h + rl_a
                proj = (0.50 * rt + 0.50 * mkt_est) if lbl == "UCL" else (0.75 * rt + 0.25 * mkt_est)
                sr = rl_h / max(0.25, rt)
                lh, la = proj * sr, proj * (1.0 - sr)
            else:
                proj = 0.75 * mkt_est + 0.25 * 2.75
                lh, la = proj * 0.54, proj * 0.46

            if lbl == "UCL" and c_et.month in (2, 3, 4, 5):
                proj = max(1.50, proj - 0.25)
                lh, la = max(0.75, lh - 0.125), max(0.75, la - 0.125)

            p15, p20, p25 = over_probs(lh, la)
            alt = get_alt(api_key, sport, eid)
            o15 = alt.get(1.5)
            if o15 is not None:
                imp15 = implied_prob(o15)
                disp15 = f"Over 1.5 ({o15:+d})"
            else:
                imp15 = min(0.88, max(0.65, p15 - 0.035))
                disp15 = f"Over 1.5 (~{american_odds(imp15)} est)"

            edge = round((p15 - imp15) * 100.0, 2)
            dec = tier_label(edge, proj)
            if dec == "PASS":
                continue

            flags = ["BUS_PARKING_RISK"] if ((h_ml is not None and h_ml <= -250) or (a_ml is not None and a_ml <= -250)) else []
            picks.append({
                "event_id": eid,
                "time_et": c_et.strftime("%a %I:%M %p ET"),
                "league": lbl,
                "matchup": f"{at} @ {ht}",
                "main_total": f"O/U {pt} ({o_price:+d})",
                "buydown_15": disp15,
                "proj_xg": round(proj, 2),
                "model_prob": round(p15, 4),
                "edge_pct": edge,
                "decision": dec,
                "flags": flags,
            })

    rank_map = {"TOP PRIORITY": 0, "STRONG LEAN": 1, "LEAN": 2}
    picks.sort(key=lambda x: (rank_map.get(x["decision"], 9), -x["edge_pct"]))

    parlays, used = [], set()
    for idx, size in enumerate([2, 3], start=1):
        legs = []
        for p in picks:
            if p["event_id"] not in used and len(legs) < size:
                legs.append(p)
                used.add(p["event_id"])
                if len(legs) > 1:
                cp = float(np.prod([x["model_prob"] for x in legs]))
                lbl_p = "2-Leg Core" if idx == 1 else f"{len(legs)}-Leg Value"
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
                "pick_count": len(picks),
                "picks": picks,
                "parlays": parlays,
                "blocked": blocked,
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    md = [f"# Soccer Overs Slate — {now_et.strftime('%Y-%m-%d %I:%M %p ET')}", "", "## Ranked Straight Plays (Buy-Down Over 1.5)", ""]
    if picks:
        md.extend([
            "| Rank | Time (ET) | League | Matchup | Main Total | Buy-Down Over 1.5 | Proj xG | Edge | Decision |",
            "|---:|---|---|---|---|---|---:|---:|---|",
        ])
        for i, p in enumerate(picks, 1):
            fs = f" ({', '.join(p['flags'])})" if p["flags"] else ""
            md.append(
                f"| {i} | {p['time_et']} | {p['league']} | {p['matchup']}{fs} | "
                f"{p['main_total']} | {p['buydown_15']} | {p['proj_xg']:.2f} | "
                f"+{p['edge_pct']:.1f}% | **{p['decision']}** |"
            )
    else:
        md.append("_No qualifying Overs plays in the next 48 hours._")

    md.extend(["", "## Top Parlays (2–3 Legs, Zero Overlap)", ""])
    if parlays:
        for par in parlays:
            md.append(f"### {par['ticket']} — Est. Hit Prob: **{par['combined_prob']}%** ({par['fair_odds']})")
            for lg in par["legs"]:
                md.append(
                    f"- **[{lg['league']}]** {lg['matchup']} ({lg['time_et']}) — "
                    f"**{lg['buydown_15']}** | Proj xG: {lg['proj_xg']:.2f} | Edge: +{lg['edge_pct']:.1f}% (`{lg['decision']}`)"
                )
            md.append("")
    else:
        md.append("_Fewer than 2 qualifying plays available for parlay construction._")

    (RESULTS_DIR / "README.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    log_p = RESULTS_DIR / "daily_market_log.csv"
    seen = set()
    if log_p.exists():
        with log_p.open("r", newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                seen.add((r.get("date_et", ""), r.get("event_id", "")))
    today = now_et.strftime("%Y-%m-%d")
    new_file = not log_p.exists()
    with log_p.open("a", newline="", encoding="utf-8") as f:
        cols = ["date_et", "event_id", "time_et", "league", "matchup", "main_total", "buydown_15", "proj_xg", "edge_pct", "decision"]
        w = csv.DictWriter(f, fieldnames=cols)
        if new_file:
            w.writeheader()
        for p in picks:
            if (today, p["event_id"]) not in seen:
                w.writerow({k: p[k] if k != "date_et" else today for k in cols})

    print(f"[DONE] {len(picks)} picks, {len(parlays)} parlays")


if __name__ == "__main__":
    main()
