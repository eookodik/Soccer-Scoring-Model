"""Evaluate every market, persist snapshots, and render compact chronological tables."""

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
    signals = []
    if projection:
        for side in ("home", "away"):
            delta = projection[f"{side}_delta"]
            for detail in delta["details"]:
                action = {"returning": "back", "i": "OUT", "s": "SUSP", "d": "DOUBT", "u": "OUT"}[detail["status"]]
                signals.append(f'{detail["player"][:28]} {action}')
        if signals:
            signals = [", ".join(signals[:2]),
                       f'net atk {projection["home_delta"]["attack"]:+.2f}/{projection["away_delta"]["attack"]:+.2f}'
                       f', def {projection["home_delta"]["defense"]:+.2f}/{projection["away_delta"]["defense"]:+.2f}']
        elif any("SQUAD_UNAVAILABLE" in flag or "AVAILABILITY_INCOMPLETE" in flag for flag in flags):
            signals.append("Squad data incomplete")
        else:
            signals.append("No reported starter absences")
        if "STYLE_DATA_UNAVAILABLE" in flags:
            signals.append("style unavailable")
        else:
            signals.append(f'matchup {projection["home_multiplier"]:.2f}/{projection["away_multiplier"]:.2f}x')
        if "GOALS_BASED_ESTIMATE" in flags:
            signals.append("goals-based estimate")
        if any("PLAYER_METRICS_UNAVAILABLE" in flag for flag in flags):
            signals.append("player rates incomplete")
        summary = f'{row["proj_xg"]:.2f} proj xG ({row["lambda_away"]:.2f}-{row["lambda_home"]:.2f})'
    else:
        summary = "Team metrics unavailable"
    if row["blocked"]:
        conclusion = "Passed: postponed/cancelled"
    elif row["selected_odds"] is None:
        conclusion = f"Passed: odds unavailable; {summary}"
    else:
        edge = f'{row["edge_pct"]:+.1f}% edge' if row["edge_pct"] is not None else "edge unavailable"
        conclusion = f'{"Play" if row["decision"] == "PLAY" else "Passed"}: {summary}, {edge}'
    signal = "; ".join(signals)
    if len(signal) > 120:
        signal = signal[:117] + "..."
    return cell("; ".join([signal, conclusion]) if signal else conclusion)


def render(results_dir, evaluations):
    lines = scorecard.performance(results_dir)
    for side, number in (("Over", 1), ("Under", 2)):
        lines += ["", f"## Table {number}: {side} 2.5 Totals", "",
                  "| Start ET | League | Matchup | Proj (A-H) | Pick / Odds | Edge | Win % | Tier | Decision | Reason |",
                  "|---|---|---|---:|---|---:|---:|---|---|---|"]
        rows = [row for row in evaluations if row["target_line"] == f"{side} 2.5"]
        rows.sort(key=lambda row: scorecard.timestamp(row["commence_time"]))
        for row in rows:
            projection = f'{row["lambda_away"]:.2f}-{row["lambda_home"]:.2f}' if row["lambda_home"] is not None else "Unavailable"
            price = f'{row["retail_book"]} {row["selected_odds"]:+d}' if row["selected_odds"] is not None else "Odds unavailable"
            edge = f'{row["edge_pct"]:+.1f}%' if row["edge_pct"] is not None else "N/A"
            probability = f'{row["model_prob"] * 100:.1f}%' if row["model_prob"] is not None else "N/A"
            values = [row["time_et"], row["league"], row["matchup"], projection,
                      f'{side} 2.5 / {price}', edge, probability, row["tier"], row["decision"], row["reason"]]
            lines.append("| " + " | ".join(cell(value) for value in values) + " |")
        if not rows:
            lines.append("| - | - | No matches in the next 96 hours | - | - | - | - | - | - | - |")
    (results_dir / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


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
            if not all(stats and stats.get("source") == "ESPN_XG" for stats in (hs, aws)):
                flags.append("GOALS_BASED_ESTIMATE")
            if not all(stats and all(stats.get(field) is not None for field in
                                    ("open_play_chances", "pressing_intensity", "low_block")) for stats in (hs, aws)):
                flags.append("STYLE_DATA_UNAVAILABLE")
            projection = model.project(hs, aws, hsq, asq) if hs and aws else None
            lh, la = (projection["lambda_home"], projection["lambda_away"]) if projection else (None, None)
            if projection:
                for side in ("home", "away"):
                    flags.extend(f"{side.upper()}_{flag}" for flag in projection[f"{side}_delta"]["flags"])
                p_over, _ = p.dixon_coles_half_goals(lh, la)
            else:
                p_over = None
                flags.append("TACTICAL_DATA_UNAVAILABLE")
            books = event.get("bookmakers", [])
            alternates = p.get_alternates(api_key, sport, event["id"])
            info = {"issued": issued, "data_source": "live_run", "event_id": event["id"], "sport": sport, "league": league,
                    "home_team": home, "away_team": away, "matchup": f"{away} @ {home}",
                    "commence_time": event["commence_time"],
                    "time_et": scorecard.timestamp(event["commence_time"]).astimezone(p.ET).strftime("%Y-%m-%d %I:%M %p"),
                    "lambda_home": lh, "lambda_away": la, "proj_xg": lh + la if projection else None,
                    "blocked": blocked, "match_status": event_status, "flags": sorted(set(flags))}
            markets = []
            for side in ("Over", "Under"):
                over, under, book = p.select_total(books, alternates, 2.5, side=side)
                odds = over if side == "Over" else under
                probability = p_over if side == "Over" or p_over is None else 1 - p_over
                edge = 100 * (probability - p.implied_prob(odds)) if probability is not None and odds is not None else None
                tier = model.tier(probability, edge) if not blocked else "PASS"
                row = {**info, "target_line": f"{side} 2.5", "selected_odds": odds,
                       "retail_book": p.BOOK_NAMES.get(book), "model_prob": probability,
                       "win_pct": probability * 100 if probability is not None else None,
                       "edge_pct": edge, "tier": tier, "decision": "PASS" if tier == "PASS" else "PLAY"}
                row["reason"] = reason(row, projection, flags)
                markets.append(row)
                evaluations.append(row)
            best = max(markets, key=lambda row: row["edge_pct"] if row["edge_pct"] is not None else -float("inf"))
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
