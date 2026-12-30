"""Evaluate supported markets, persist snapshots, and render chronological tables."""

import json
from copy import deepcopy
from datetime import datetime, timezone

try:
    from . import feeds, model, scorecard
except ImportError:
    import feeds
    import model
    import scorecard


def atomic_json(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def cell(value):
    return " ".join(str(value).replace("|", "/").replace("<", "&lt;").replace(">", "&gt;").split())


def reason(row, projection, flags):
    if row["blocked"]:
        conclusion = "Postponed/cancelled"
    elif projection is None:
        conclusion = "Team rates and two-sided market unavailable"
    elif row["selected_odds"] is None:
        conclusion = "Odds unavailable"
    elif row["selected_odds"] < -200:
        conclusion = "Price exceeds cap"
    elif row["model_prob"] < .60:
        conclusion = "Win probability below minimum"
    elif row["edge_pct"] is None:
        conclusion = "Edge unavailable"
    elif row["edge_pct"] <= 0:
        conclusion = "Non-positive edge"
    elif row["selected_odds"] < -165 and (row["model_prob"] < .68 or row["edge_pct"] < 5.0):
        conclusion = "Consensus override not met"
    elif row["decision"] == "PASS":
        conclusion = "Insufficient edge"
    elif row["selected_odds"] < -165:
        conclusion = "Consensus override"
    else:
        conclusion = "Qualifies"
    source = ("market-implied estimate" if "MARKET_IMPLIED_ESTIMATE" in flags else
              "goals-based estimate" if "GOALS_BASED_ESTIMATE" in flags else "xG-based estimate")
    return cell(f"{conclusion}; {source}" if projection else conclusion)


def render(results_dir, evaluations):
    lines = scorecard.performance(results_dir)
    if any(row.get("data_source") == "saved_snapshot_reevaluation" for row in evaluations):
        lines += ["", "Saved snapshot re-evaluated with current rules; prices and alternate availability are not live."]
    lines += ["", "## Match evaluations"]
    groups = {}
    for row in sorted(evaluations, key=lambda row: (scorecard.timestamp(row["commence_time"]),
                                                    row["event_id"], row["target_line"])):
        if not scorecard.supported_market(row):
            continue
        kickoff = scorecard.timestamp(row["commence_time"]).astimezone(scorecard.ET)
        groups.setdefault((kickoff.date(), row["league"]), []).append((kickoff, row))
    if not groups:
        lines += ["", "No matches in the next 96 hours."]
    for (day, league), rows in groups.items():
        lines += ["", f'### {day:%b} {day.day}, {day:%Y} — {cell(league)}', "",
                  "| Time (ET) | Match | Proj (A-H) | Market | Odds | Win % | Edge | Decision | Reason |",
                  "|---|---|---|---|---|---:|---:|---|---|"]
        for kickoff, row in rows:
            projection = (f'{row["lambda_away"]:.2f}-{row["lambda_home"]:.2f}'
                          if row["lambda_home"] is not None and row["lambda_away"] is not None else "Unavailable")
            price = f'{row["retail_book"]} {row["selected_odds"]:+d}' if row["selected_odds"] is not None else "Odds unavailable"
            edge = f'{row["edge_pct"]:+.1f}%' if row["edge_pct"] is not None else "N/A"
            probability = f'{row["model_prob"] * 100:.1f}%' if row["model_prob"] is not None else "N/A"
            decision = f'PLAY ({row["tier"]})' if row["decision"] == "PLAY" else "PASS"
            values = [kickoff.strftime("%I:%M %p"), row["matchup"], projection, row["target_line"],
                      price, probability, edge, decision, row["reason"]]
            lines.append("| " + " | ".join(cell(value) for value in values) + " |")
    (results_dir / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def evaluate(p, info, projection, line, odds, book):
    lh, la = info["lambda_home"], info["lambda_away"]
    push = 0.0
    if projection is None:
        probability = None
    else:
        over_25, over_35 = p.dixon_coles_half_goals(lh, la)
        probability = over_35 if line == 3.5 else over_25
        if line == 2.0:
            push = model.under_probability(lh, la, 2.5) - model.under_probability(lh, la, 2.0)
    conditional = probability / (1 - push) if probability is not None and push < 1 else None
    edge = 100 * (conditional - p.implied_prob(odds)) if conditional is not None and odds is not None else None
    tier = model.tier(probability, edge, odds) if not info["blocked"] else "PASS"
    row = {**info, "target_line": f"Over {line:.1f}", "selected_odds": odds,
           "retail_book": p.BOOK_NAMES.get(book), "model_prob": probability,
           "push_prob": push if probability is not None else None,
           "win_pct": probability * 100 if probability is not None else None,
           "edge_pct": edge, "tier": tier, "decision": "PASS" if tier == "PASS" else "PLAY"}
    row["reason"] = reason(row, projection, info["flags"])
    return row


def run(p):
    api_key = p.os.environ.get("ODDS_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Missing ODDS_API_KEY secret")
    now = datetime.now(timezone.utc)
    issued = now.isoformat()
    p.RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    provider = feeds.ESPN(p.stats_get, p.RESULTS_DIR / "match_metrics.json")
    previous_path = p.RESULTS_DIR / "squad_cache.json"
    previous = {}
    if previous_path.exists():
        try:
            previous = json.loads(previous_path.read_text(encoding="utf-8"))
            if not isinstance(previous, dict):
                raise ValueError("Expected squad cache object")
        except (OSError, ValueError) as exc:
            print(f"[WARN] Squad cache unreadable: {exc}")
            previous = {}
    squad_snapshot = dict(previous)
    fpl = None
    board, evaluations = [], []
    for sport, league, slug in p.LEAGUES:
        events = p.get_events(api_key, sport)
        if not events:
            continue
        pool = p.team_metrics(slug, provider)
        wanted = {p.clean_name(e[key]) for e in events for key in ("home_team", "away_team")}
        season = now.year if now.month >= 8 else now.year - 1
        if slug == "eng.1":
            if fpl is None:
                fpl = feeds.fpl_squads(p.stats_get)
            squads = provider.squads(slug, wanted - set(fpl), season) if wanted - set(fpl) else {}
            squads.update(fpl)
        else:
            squads = provider.squads(slug, wanted, season)
        feeds.mark_returns(squads, previous.get(slug, {}), now)
        live_fixtures = provider.fixtures(slug, now)
        for event in events:
            home, away = event["home_team"], event["away_team"]
            hs, aws = p.find_team(home, pool), p.find_team(away, pool)
            event_squads = deepcopy(squads)
            hsq, asq = p.find_team(home, event_squads), p.find_team(away, event_squads)
            matched = scorecard.match_event(live_fixtures, event)
            event_status = str(event.get("status", "scheduled")).lower()
            if matched:
                match_status = matched["competitions"][0].get("status", matched.get("status", {}))
                event_status = " ".join(str(match_status.get("type", {}).get(k, ""))
                                        for k in ("name", "description", "detail")).lower()
                if 0 < (scorecard.timestamp(event["commence_time"]) - now).total_seconds() <= 2 * 3600:
                    provider.lineup(slug, matched, event_squads)
            blocked = any(word in event_status for word in ("postpon", "cancel"))
            flags = []
            if not matched:
                flags.append("MATCH_STATUS_UNVERIFIED")
            for label, stats, squad in (("HOME", hs, hsq), ("AWAY", aws, asq)):
                if not squad:
                    flags.append(f"{label}_SQUAD_UNAVAILABLE")
                else:
                    flags.extend(f"{label}_{flag}" for flag in squad.get("flags", []))
                    if not squad.get("starter_ids"):
                        flags.append(f"{label}_PROJECTED_LINEUP")
                if stats and stats.get("cache_fallback"):
                    flags.append(f"{label}_TACTICAL_CACHE_FALLBACK")
                if stats and (stats.get("source") == "ESPN_SEASON_GOALS"
                              or not any(key.startswith("last10_") for key in stats)):
                    flags.append(f"{label}_HORIZON_DATA_INCOMPLETE")
            if not all(stats and all(stats.get(f"season_xg_{side}") is not None
                                     for side in ("for", "against")) for stats in (hs, aws)):
                flags.append("GOALS_BASED_ESTIMATE")
            if not all(stats and all(stats.get(field) is not None for field in
                                    ("open_play_chances", "pressing_intensity", "low_block")) for stats in (hs, aws)):
                flags.append("STYLE_DATA_UNAVAILABLE")
                print(f"[INFO] {away} @ {home}: missing style metrics use neutral adjustments")
            books = event.get("bookmakers", [])
            alternates = p.get_alternates(api_key, sport, event["id"])
            projection = model.project(hs, aws, hsq, asq) if hs and aws else None
            if projection and "GOALS_BASED_ESTIMATE" in flags:
                print(f"[INFO] {away} @ {home}: using goals-based rates where xG is unavailable")
            if not projection:
                total = p.market_total(books, alternates)
                if total is not None:
                    known, venue = (hs, "home") if hs else (aws, "away")
                    if known:
                        attack = model.rate(known, venue, "for")
                        defense = model.rate(known, venue, "against")
                        share = attack / (attack + defense) if attack + defense else .5
                        home_share = share if hs else 1 - share
                    else:
                        home_share = .5
                    projection = {"lambda_home": total * home_share, "lambda_away": total * (1 - home_share),
                                  "home_delta": model.squad_delta(hsq), "away_delta": model.squad_delta(asq),
                                  "home_multiplier": 1.0, "away_multiplier": 1.0}
                    flags.append("MARKET_IMPLIED_ESTIMATE")
                    print(f"[INFO] {away} @ {home}: using market-implied total; team rates incomplete")
            lh, la = (projection["lambda_home"], projection["lambda_away"]) if projection else (None, None)
            if projection:
                for side in ("home", "away"):
                    flags.extend(f"{side.upper()}_{flag}" for flag in projection[f"{side}_delta"]["flags"])
                p_over, _ = p.dixon_coles_half_goals(lh, la)
            else:
                p_over = None
                flags.append("TACTICAL_DATA_UNAVAILABLE")
                print(f"[WARN] {away} @ {home}: team rates and two-sided market unavailable")
            info = {"issued": issued, "data_source": "live_run", "event_id": event["id"], "sport": sport, "league": league,
                    "home_team": home, "away_team": away, "matchup": f"{away} @ {home}",
                    "commence_time": event["commence_time"],
                    "time_et": scorecard.timestamp(event["commence_time"]).astimezone(p.ET).strftime("%Y-%m-%d %I:%M %p"),
                    "lambda_home": lh, "lambda_away": la, "proj_xg": lh + la if projection else None,
                    "blocked": blocked, "match_status": event_status, "flags": sorted(set(flags))}
            markets = []
            for line in (2.5, 3.5, 2.0):
                odds, _, book = p.select_total(books, alternates, line)
                if line == 2.0 and (odds is None or odds < -200):
                    continue
                row = evaluate(p, info, projection, line, odds, book)
                markets.append(row)
                evaluations.append(row)
            best = max(markets, key=lambda row: (row["decision"] == "PLAY",
                       row["edge_pct"] if row["edge_pct"] is not None else -float("inf")))
            board.append({**info, "decision": best["decision"], "tier": best["tier"],
                          "markets": markets, "adjustments": projection,
                          "home_squad": hsq, "away_squad": asq,
                          "home_tactical_proxies": hs, "away_tactical_proxies": aws,
                          "p25_pct": p_over * 100 if p_over is not None else None,
                          "edge_25_pct": markets[0]["edge_pct"], "verdict_25": markets[0]["tier"]})
        squad_snapshot[slug] = {squad["team_id"]: squad for squad in squads.values()}
    board.sort(key=lambda row: scorecard.timestamp(row["commence_time"]))
    evaluations.sort(key=lambda row: (scorecard.timestamp(row["commence_time"]), row["target_line"]))
    picks = [{**row, "decision": row["tier"]} for row in evaluations if row["decision"] == "PLAY"]
    # Keep the existing consumer's full_board/picks contract, including all passes.
    output = {"schema_version": 2, "generated_at": issued, "generated_at_et": now.astimezone(p.ET).isoformat(),
              "slate_count": len(board), "pick_count": len(picks), "matches": board,
              "evaluations": evaluations, "picks": picks, "full_board": board, "parlays": []}
    scorecard.append_history(p.RESULTS_DIR, evaluations)
    scorecard.archive(p.RESULTS_DIR / "soccer_history.jsonl", issued, board,
                      [{**row, "decision": row["tier"]} for row in evaluations], [])
    scorecard.update(p.RESULTS_DIR, now)
    atomic_json(p.RESULTS_DIR / "daily_slate.json", output)
    atomic_json(p.RESULTS_DIR / "soccer_slate.json", output)
    atomic_json(previous_path, squad_snapshot)
    atomic_json(p.RESULTS_DIR / "match_metrics.json", provider.match_cache)
    render(p.RESULTS_DIR, evaluations)
