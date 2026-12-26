import csv
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import production


def team_stats(rate=1.8, season_for=None):
    return {
        "home_goals_for": rate, "home_goals_against": rate,
        "away_goals_for": rate, "away_goals_against": rate,
        "recent_goals_for": rate, "recent_goals_against": rate,
        "season_goals_for": rate if season_for is None else season_for,
        "season_goals_against": rate,
    }


class ProductionTests(unittest.TestCase):
    def setUp(self):
        network = patch.object(production.requests, "get", side_effect=AssertionError("Unexpected network access"))
        network.start()
        self.addCleanup(network.stop)
        stats = patch.object(production, "stats_get", side_effect=AssertionError("Unexpected stats network access"))
        stats.start()
        self.addCleanup(stats.stop)
        xg = patch.object(production.tactical, "league_xg", return_value={})
        xg.start()
        self.addCleanup(xg.stop)
        lineups = patch.object(production.tactical, "lineup_flags", return_value=["STARTING_XI_UNAVAILABLE"])
        lineups.start()
        self.addCleanup(lineups.stop)

    def test_espn_standings_and_completed_scoreboard_histories(self):
        now = datetime(2026, 8, 20, tzinfo=timezone.utc)

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now

        def entry(team_id, name, gf, ga):
            return {"team": {"id": team_id, "displayName": name}, "stats": [
                {"name": key, "value": value} for key, value in
                (("pointsFor", gf), ("gamesPlayed", 7), ("pointsAgainst", ga))
            ]}

        standings = {"children": [{"standings": {"entries": [
            entry("1", "Home FC", 21, 7), entry("2", "Away FC", 7, 21),
        ]}}]}
        games = []
        for i in range(1, 8):
            home_id, away_id = ("1", "2") if i % 2 else ("2", "1")
            home_goals, away_goals = (i, 1) if i % 2 else (1, i)
            games.append({"id": str(i), "date": f"2026-08-{i:02}T12:00:00Z",
                          "competitions": [{
                              "status": {"period": 2, "type": {"completed": True, "description": "Final"}},
                              "competitors": [
                                  {"homeAway": "home", "team": {"id": home_id},
                                   "score": {"value": home_goals, "displayValue": str(home_goals)}},
                                  {"homeAway": "away", "team": {"id": away_id}, "score": str(away_goals)},
                              ],
                          }]})
        incomplete = {**games[0], "id": "future", "date": "2026-08-19T12:00:00Z",
                      "competitions": [{**games[0]["competitions"][0],
                                        "status": {"type": {"completed": False}}}]}
        table_response, scores_response = Mock(), Mock()
        table_response.json.return_value = standings
        scores_response.json.return_value = {"events": games + [games[0], incomplete]}
        for slug in ("eng.1", "esp.1", "ger.1", "ita.1", "uefa.champions"):
            with self.subTest(slug=slug), patch.object(production, "datetime", FixedDatetime), \
                    patch.object(production, "stats_get", side_effect=[table_response, scores_response, scores_response]) as get:
                pool = production.fetch_sharp_metrics(slug)
            team = production.find_team("Home", pool)
            self.assertEqual(team["season_goals_for"], 3)
            self.assertEqual(team["season_goals_against"], 1)
            self.assertEqual(team["home_goals_for"], 4)
            self.assertEqual(team["away_goals_for"], 4)
            self.assertEqual(team["recent_goals_for"], 5)
            self.assertEqual(team["recent_goals_against"], 1)
            self.assertIn(f"/soccer/{slug}/standings", get.call_args_list[0].args[0])
            self.assertIn(f"/soccer/{slug}/teams/1/schedule", get.call_args_list[1].args[0])
            self.assertEqual(get.call_args_list[1].kwargs["params"]["season"], 2026)

        scores_response.json.return_value = {"events": games[:5]}
        with patch.object(production, "datetime", FixedDatetime), \
                patch.object(production, "stats_get", side_effect=[table_response, scores_response, scores_response]):
            pool = production.fetch_sharp_metrics("eng.1")
            self.assertEqual(pool["home"]["recent_goals_for"], 3)
            self.assertEqual(pool["home"]["source"], "ESPN_SEASON_GOALS")

    def test_missing_and_failed_espn_data_is_not_fabricated(self):
        with patch.object(production, "stats_get", side_effect=production.requests.Timeout("offline")):
            self.assertEqual(production.fetch_sharp_metrics("eng.1"), {})
        self.assertIsNone(production.find_team("United", {
            "manchesterunited": team_stats(), "newcastleunited": team_stats()
        }))

        fixture = {"id": "missing", "home_team": "Home", "away_team": "Away",
                   "commence_time": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                   "bookmakers": [{"key": "fanduel", "markets": [{"key": "totals", "outcomes": [
                       {"name": "Over", "point": 2.5, "price": -110},
                       {"name": "Under", "point": 2.5, "price": -110},
                   ]}]}]}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(production, "RESULTS_DIR", Path(directory)), \
                patch.object(production, "LEAGUES", [("sport", "League", "eng.1")]), \
                patch.dict(production.os.environ, {"ODDS_API_KEY": "test"}), \
                patch.object(production, "fetch_sharp_metrics", return_value={"home": team_stats()}), \
                patch.object(production, "get_events", return_value=[fixture]), \
                patch.object(production, "get_alternates", return_value=[]), \
                patch.object(production.scorecard, "update"):
            production.main()
            board = json.loads((Path(directory) / "soccer_slate.json").read_text())["full_board"][0]
            self.assertIsNone(board["proj_xg"])
            self.assertIsNone(board["p25_pct"])
            self.assertIsNone(board["edge_25_pct"])
            self.assertEqual(board["verdict_25"], "PASS — Tactical Data Unavailable")
            self.assertIn("TACTICAL_DATA_UNAVAILABLE", board["flags"])
            self.assertIn("Unavailable", (Path(directory) / "README.md").read_text())

    def test_cache_survives_outage_partial_data_and_does_not_refresh_age(self):
        now = datetime.now(timezone.utc)
        old = {**team_stats(), "source": "ESPN_GOALS",
               "observed_at": (now - timedelta(days=2)).isoformat()}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(production, "RESULTS_DIR", Path(directory)), \
                patch.object(production, "fetch_sharp_metrics", return_value={"manunited": old, "hullcity": old}) as live:
            first = production.team_metrics("eng.1")
            self.assertFalse(first["manunited"].get("cache_fallback", False))
            live.return_value = {}
            fallback = production.team_metrics("eng.1")
            self.assertEqual(fallback["manunited"]["observed_at"], old["observed_at"])
            self.assertTrue(fallback["hullcity"]["cache_fallback"])
            live.return_value = {"manunited": {**team_stats(1.2), "source": "ESPN_SEASON_GOALS"},
                                 "hullcity": {"season_goals_for": float("nan")}}
            partial = production.team_metrics("eng.1")
            self.assertEqual(partial["manunited"]["season_goals_for"], 1.2)
            self.assertEqual(partial["manunited"]["recent_goals_for"], 1.8)
            self.assertEqual(partial["manunited"]["observed_at"], old["observed_at"])
            self.assertTrue(partial["hullcity"]["cache_fallback"])
            path = Path(directory) / "soccer_tactical_cache.json"
            cache = json.loads(path.read_text())
            for data in cache["eng.1"]["teams"].values():
                data["observed_at"] = (now - timedelta(days=31)).isoformat()
            path.write_text(json.dumps(cache))
            live.return_value = {}
            self.assertEqual(production.team_metrics("eng.1"), {})
            path.write_text("{invalid")
            self.assertEqual(production.team_metrics("eng.1"), {})

    def test_team_aliases_match_provider_and_scorecard(self):
        for odds, provider in (("Man United", "Manchester United"), ("Man City", "Manchester City"),
                               ("Ipswich", "Ipswich Town"), ("Hull City", "Hull"),
                               ("Coventry", "Coventry City"), ("Sunderland", "Sunderland AFC")):
            with self.subTest(odds=odds):
                stats = team_stats()
                self.assertIs(production.find_team(odds, {production.clean_name(provider): stats}), stats)
                self.assertEqual(production.scorecard.team_key(odds), production.scorecard.team_key(provider))

    def test_http_failure_in_schedule_keeps_season_standings(self):
        standings = Mock()
        standings.json.return_value = {"standings": {"entries": [{
            "team": {"id": "1", "displayName": "Man United"},
            "stats": [{"name": key, "value": value} for key, value in
                      (("gamesPlayed", 10), ("pointsFor", 20), ("pointsAgainst", 12))]
                     + [{"name": "summary", "displayValue": "6-2-2"}]
        }]}}
        for code in (400, 403, 429):
            failure = Mock()
            failure.raise_for_status.side_effect = production.requests.HTTPError(str(code))
            with self.subTest(code=code), patch.object(production, "stats_get", side_effect=[standings, failure]):
                stats = production.fetch_sharp_metrics("eng.1")["manunited"]
                self.assertEqual(stats["home_goals_for"], 2)
                self.assertEqual(stats["recent_goals_against"], 1.2)
                self.assertEqual(stats["source"], "ESPN_SEASON_GOALS")

    def test_live_xg_then_cached_xg_publish_picks_without_confirmed_lineups(self):
        goals = {**team_stats(0.8), "source": "ESPN_GOALS"}
        xg = {**goals, "source": "UNDERSTAT_XG",
              **{f"{period}_xg_{side}": 2.0 for period in ("season", "recent", "home", "away")
                 for side in ("for", "against")}}
        fixtures = [{"id": str(i), "home_team": "Man United", "away_team": "Hull City",
                     "commence_time": (datetime.now(timezone.utc) + timedelta(days=1, hours=i)).isoformat(),
                     "bookmakers": [{"key": "fanduel", "markets": [{"key": "totals", "outcomes": [
                         {"name": "Over", "point": 2.5, "price": -200},
                         {"name": "Under", "point": 2.5, "price": 170},
                     ]}]}]} for i in range(3)]
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(production, "RESULTS_DIR", Path(directory)), \
                patch.object(production, "LEAGUES", [("soccer_epl", "EPL", "eng.1")]), \
                patch.dict(production.os.environ, {"ODDS_API_KEY": "test"}), \
                patch.object(production, "fetch_sharp_metrics", return_value={"manunited": goals, "hullcity": goals}), \
                patch.object(production.tactical, "league_xg", side_effect=[
                    {"Manchester United": xg, "Hull City": xg}, {}]), \
                patch.object(production, "get_events", return_value=fixtures), \
                patch.object(production, "get_alternates", return_value=[]), \
                patch.object(production.scorecard, "update"):
            for cached in (False, True):
                production.main()
                slate = json.loads((Path(directory) / "soccer_slate.json").read_text())
                self.assertEqual(slate["pick_count"], 3)
                self.assertEqual(len(slate["parlays"]), 2)
                for row in slate["full_board"]:
                    self.assertEqual(row["proj_xg"], 4.0)
                    self.assertGreater(row["p25_pct"], 60)
                    self.assertIn("STARTING_XI_UNAVAILABLE", row["flags"])
                    self.assertNotIn("TACTICAL_DATA_UNAVAILABLE", row["flags"])
                    self.assertEqual("HOME_TACTICAL_CACHE_FALLBACK" in row["flags"], cached)

    def test_rates_and_probabilities_ignore_retail_and_sharp_prices(self):
        fixture = {"id": "event", "home_team": "Home", "away_team": "Away",
                   "commence_time": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
                   "bookmakers": []}
        home, away = team_stats(), team_stats()
        home.update(home_goals_for=2, home_goals_against=1, recent_goals_for=3, recent_goals_against=2)
        away.update(away_goals_for=2, away_goals_against=3, recent_goals_for=1, recent_goals_against=1)

        def books(price):
            return [{"key": key, "markets": [{"key": "totals", "outcomes": [
                {"name": "Over", "point": 2.5, "price": price},
                {"name": "Under", "point": 2.5, "price": -price},
            ]}]} for key in ("fanduel", "pinnacle")]

        with tempfile.TemporaryDirectory() as directory, \
                patch.object(production, "RESULTS_DIR", Path(directory)), \
                patch.object(production, "LEAGUES", [("sport", "League", "eng.1")]), \
                patch.dict(production.os.environ, {"ODDS_API_KEY": "test"}), \
                patch.object(production, "fetch_sharp_metrics", return_value={"home": home, "away": away}), \
                patch.object(production, "get_events", return_value=[fixture]), \
                patch.object(production, "get_alternates", side_effect=[books(-110), books(-220)]), \
                patch.object(production.scorecard, "update"):
            production.main()
            first = json.loads((Path(directory) / "soccer_slate.json").read_text())["full_board"][0]
            production.main()
            second = json.loads((Path(directory) / "soccer_slate.json").read_text())["full_board"][0]
            self.assertEqual(first["proj_xg"], 3.8)
            self.assertEqual([first[key] for key in ("proj_xg", "p25_pct", "p35_pct")],
                             [second[key] for key in ("proj_xg", "p25_pct", "p35_pct")])
            self.assertNotEqual(first["edge_25_pct"], second["edge_25_pct"])
            self.assertIn("STARTING_XI_UNAVAILABLE", first["flags"])
            self.assertIn("CLEARS 2.5", first["verdict_25"])
            self.assertIn("CLEARS 3.5", first["verdict_35"])

    def test_verdict_thresholds_and_probability_gates(self):
        cases = [
            (2.5, 3.10, 0.61, -240, "STRONG LEAN"),
            (2.5, 3.35, 0.61, -240, "TOP PRIORITY"),
            (2.5, 3.10, 0.61, -241, "PARLAY LEG"),
            (2.5, 3.10, 0.61, -360, "PARLAY LEG"),
            (2.5, 3.10, 0.61, -361, "PASS"),
            (2.5, 2.949, 0.61, -110, "PASS"),
            (2.5, 2.95, 0.599, -110, "PASS"),
            (2.5, 2.95, 0.60, -110, "STRONG LEAN"),
            (3.5, 3.65, 0.55, -185, "STRONG LEAN"),
            (3.5, 3.90, 0.55, -185, "TOP PRIORITY"),
            (3.5, 3.90, 0.55, -186, "PASS"),
            (3.5, 3.399, 0.55, 100, "PASS"),
            (3.5, 3.40, 0.499, 100, "PASS"),
            (3.5, 3.40, 0.50, 100, "STRONG LEAN"),
        ]
        for line, xg, probability, odds, expected in cases:
            with self.subTest(line=line, xg=xg, probability=probability, odds=odds):
                verdict, decision = production.evaluate_verdict(line, xg, probability, -10.0, odds)
                self.assertEqual(decision, expected)
                if expected == "PARLAY LEG":
                    self.assertIn("Parlay-Only", verdict)
        self.assertEqual(production.evaluate_verdict(2.5, 4, 0.8, None, None), ("CLEARS 2.5 — Odds Unavailable", "PASS"))

    def test_parlays_include_straights_and_prefer_35_for_same_match(self):
        picks = [
            {"event_id": str(i), "decision": "PARLAY LEG" if i % 2 else "TOP PRIORITY",
             "target_line": "Over 2.5", "mixed_parlay_eligible": i != 0,
             "model_prob": 0.70 + i / 100, "proj_xg": 3.5, "edge_pct": -1.0, "selected_odds": -200}
            for i in range(6)
        ]
        picks += [picks[0], {**picks[1], "target_line": "Over 3.5", "selected_odds": -185}]
        tickets = production.build_parlays(picks)
        self.assertEqual([len(ticket["legs"]) for ticket in tickets], [6, 5])
        self.assertEqual([leg["event_id"] for leg in tickets[0]["legs"]], ["5", "4", "3", "2", "1", "0"])
        self.assertEqual(tickets[0]["combined_odds"], "+1039")
        self.assertEqual(len({leg["event_id"] for leg in tickets[1]["legs"]}), 5)
        mixed = production.build_parlays([picks[1], picks[2], picks[3], picks[-1]])[1]
        self.assertEqual(next(p for p in mixed["legs"] if p["event_id"] == "1")["target_line"], "Over 3.5")
        self.assertEqual(production.build_parlays(picks[:1]), [])
        self.assertEqual(production.build_parlays(picks[1:3]), [])
        many = [{**picks[0], "event_id": str(i)} for i in range(20)]
        self.assertEqual(len(production.build_parlays(many)[0]["legs"]), 8)
        prices = [-361, -360, -185, -184, -400]
        priced = [{**picks[0], "event_id": str(i), "selected_odds": price}
                  for i, price in enumerate(prices)]
        self.assertEqual(production.build_parlays(priced), [])
        priced.append({**picks[0], "event_id": "extra", "selected_odds": -200})
        self.assertEqual({leg["selected_odds"] for leg in production.build_parlays(priced)[0]["legs"]},
                         {-360, -200, -185})

    def test_parlay_sizes_and_ranking_exclude_passes(self):
        picks = [
            {"event_id": str(i), "decision": "STRONG LEAN", "target_line": "Over 2.5",
             "mixed_parlay_eligible": True, "model_prob": 0.9 - i / 100,
             "proj_xg": 3.1 + i / 10, "edge_pct": -1.0, "selected_odds": -200}
            for i in range(10)
        ]
        picks.append({**picks[0], "event_id": "pass", "proj_xg": 9.0, "decision": "PASS"})
        for size in (3, 4, 6, 8, 10):
            with self.subTest(size=size):
                tickets = production.build_parlays(picks[:size] + picks[-1:])
                self.assertEqual([len(ticket["legs"]) for ticket in tickets], [min(size, 8)] * 2)
                self.assertEqual([leg["event_id"] for leg in tickets[0]["legs"]],
                                 [str(i) for i in range(size - 1, max(-1, size - 9), -1)])
                self.assertNotIn("pass", [leg["event_id"] for leg in tickets[0]["legs"]])

    def test_main_surfaces_parlay_only_and_straight_separately(self):
        events = [
            {"id": str(i), "home_team": "Home", "away_team": "Away",
             "commence_time": "2026-12-21T12:00:00Z",
             "bookmakers": [{"key": "fanduel", "markets": [{"key": "alternate_totals", "outcomes": [
                 {"name": "Over", "point": 2.5, "price": -250},
                 {"name": "Over", "point": 3.5, "price": -150},
             ]}]}]}
            for i in range(4)
        ]
        stats = team_stats(1.8, 0.95)
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(production, "RESULTS_DIR", Path(directory)), \
                patch.object(production, "LEAGUES", [("sport", "League", "slug")]), \
                patch.dict(production.os.environ, {"ODDS_API_KEY": "test"}), \
                patch.object(production, "fetch_sharp_metrics", return_value={"home": stats, "away": stats}), \
                patch.object(production, "get_events", return_value=events), \
                patch.object(production, "get_alternates", return_value=[]), \
                patch.object(production, "dixon_coles_half_goals", return_value=(0.65, 0.55)):
            production.main()
            slate = json.loads((Path(directory) / "soccer_slate.json").read_text())
            self.assertEqual(len([p for p in slate["picks"] if p["decision"] == "PARLAY LEG"]), 4)
            self.assertEqual(len([p for p in slate["picks"] if p["decision"] == "STRONG LEAN"]), 4)
            self.assertTrue(all("ANTI_STALEMATE" in p["flags"] for p in slate["picks"]))
            self.assertEqual([len(par["legs"]) for par in slate["parlays"]], [4])
            self.assertTrue(all(leg["target_line"] == "Over 2.5" for leg in slate["parlays"][0]["legs"]))
            readme = (Path(directory) / "README.md").read_text()
            self.assertIn("Parlay-Only", readme)
            self.assertIn("Total Legs: **4** | Combined Odds: **+284**", readme)
            self.assertNotIn("Edge: +-", readme)

    def test_qualifying_table_is_chronological_across_dates(self):
        events = []
        for event_id, kickoff, price in (
            ("Monday", "2027-01-04T12:00:00Z", -200),
            ("FridayLate", "2027-01-02T01:00:00Z", -200),
            ("FridayEarly", "2027-01-01T23:00:00Z", -250),
        ):
            events.append({
                "id": event_id, "home_team": "Home", "away_team": event_id,
                "commence_time": kickoff,
                "bookmakers": [{"key": "fanduel", "markets": [{"key": "alternate_totals", "outcomes": [
                    {"name": "Over", "point": 2.5, "price": price},
                    {"name": "Over", "point": 3.5, "price": -150},
                ]}]}],
            })
        stats = team_stats()
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(production, "RESULTS_DIR", Path(directory)), \
                patch.object(production, "LEAGUES", [("sport", "League", "slug")]), \
                patch.dict(production.os.environ, {"ODDS_API_KEY": "test"}), \
                patch.object(production, "fetch_sharp_metrics", return_value={}), \
                patch.object(production, "find_team", return_value=stats), \
                patch.object(production, "get_events", return_value=events), \
                patch.object(production, "get_alternates", return_value=[]), \
                patch.object(production, "dixon_coles_half_goals", return_value=(0.68, 0.55)):
            production.main()
            readme = (Path(directory) / "README.md").read_text()
            table = readme.split("## Qualifying Half-Goal Plays", 1)[1].split("## Parlays", 1)[0]
            rows = [line.split("|") for line in table.splitlines() if line.startswith("| ")][1:]
            self.assertEqual([row[1].strip() for row in rows], ["1", "2", "3", "4", "5", "6"])
            self.assertEqual([row[4].strip() for row in rows],
                             ["FridayEarly @ Home"] * 2 + ["FridayLate @ Home"] * 2 + ["Monday @ Home"] * 2)
            self.assertEqual([row[2].strip() for row in rows],
                             ["Fri 06:00 PM ET"] * 2 + ["Fri 08:00 PM ET"] * 2 + ["Mon 07:00 AM ET"] * 2)
            parlay_section = readme.split("## Parlays", 1)[1].split("## Full 96-Hour Match Board", 1)[0]
            self.assertIn("Total Legs: **3** | Combined Odds:", parlay_section)
            self.assertIn("| Leg # | Time (ET) | League | Matchup | Pick | Market Price | Proj xG |", parlay_section)
            for ticket in parlay_section.split("### ")[1:]:
                legs = [line.split("|") for line in ticket.splitlines() if line.startswith("| ")][1:]
                self.assertEqual([leg[1].strip() for leg in legs], ["1", "2", "3"])
                self.assertEqual([leg[4].strip() for leg in legs],
                                 ["FridayEarly @ Home", "FridayLate @ Home", "Monday @ Home"])
                self.assertEqual([leg[5].strip() for leg in legs], ["Over 2.5"] * 3)
                self.assertEqual([leg[6].strip() for leg in legs],
                                 ["FanDuel -250", "FanDuel -200", "FanDuel -200"])
            self.assertNotIn("STARTING_XI_UNAVAILABLE", table)
            self.assertNotIn("TACTICAL_DATA_UNAVAILABLE", table)
            self.assertIn("STARTING_XI_UNAVAILABLE", readme.split("## Full 96-Hour Match Board", 1)[1])

    def test_no_vig_and_main_line(self):
        self.assertAlmostEqual(production.no_vig_over(-110, None), 110 / 210 - 0.023)
        self.assertAlmostEqual(production.no_vig_over(-110, -110), 0.5)
        self.assertIsNone(production.no_vig_over(None, -110))
        for point in (2.5, 2.75, 3.0, 3.5):
            book = {"markets": [{"key": "totals", "outcomes": [
                {"name": "Under", "point": point, "price": -110},
                {"name": "Over", "point": point, "price": -105},
            ]}]}
            self.assertEqual(production.extract_main_total(book), (point, -105))

    def test_lookahead_and_bulk_totals(self):
        now = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return now

        events = [
            {"id": str(hours), "commence_time": (now + timedelta(hours=hours)).isoformat(), "bookmakers": []}
            for hours in (-1, 48, 95, 96, 97)
        ]
        response = Mock(status_code=200)
        response.json.return_value = events
        with patch.object(production, "datetime", FixedDatetime), patch.object(
            production.requests, "get", return_value=response
        ) as get:
            result = production.get_events("key", "sport")
        self.assertEqual([event["id"] for event in result], ["48", "95", "96"])
        self.assertEqual(get.call_args_list[0].kwargs["params"]["regions"], "us,eu")
        self.assertEqual(get.call_args_list[0].kwargs["params"]["bookmakers"], "fanduel,draftkings,betmgm,pinnacle")
        self.assertEqual(get.call_args_list[0].kwargs["params"]["markets"], "h2h,totals")

    def test_event_query_and_bookmaker_fallbacks(self):
        response = Mock(status_code=200)
        books = [
            {"key": "fanduel", "markets": [{"key": "alternate_totals", "outcomes": [
                {"name": "Over", "point": 2.5, "price": -110}
            ]}]},
            {"key": "draftkings", "markets": [{"key": "totals", "outcomes": [
                {"name": "Over", "point": 2.5, "price": 100},
                {"name": "Under", "point": 2.5, "price": -120},
            ]}]},
            {"key": "betmgm", "markets": [{"key": "alternate_totals", "outcomes": [
                {"name": "Over", "point": 3.5, "price": 150},
                {"name": "Under", "point": 3.5, "price": -170},
            ]}]},
            {"key": "pinnacle", "markets": [{"key": "totals", "outcomes": [
                {"name": "Over", "point": 3.5, "price": 160}
            ]}]},
        ]
        response.json.return_value = {"bookmakers": books}
        with patch.object(production.requests, "get", return_value=response) as get:
            event_books = production.get_alternates("key", "sport", "event")
        self.assertEqual(get.call_args.kwargs["params"]["regions"], "us,eu")
        self.assertEqual(get.call_args.kwargs["params"]["bookmakers"], "fanduel,draftkings,betmgm,pinnacle")
        self.assertEqual(get.call_args.kwargs["params"]["markets"], "totals,alternate_totals")
        self.assertEqual(production.select_total([], event_books, 2.5), (-110, None, "fanduel"))
        self.assertEqual(production.select_total([], event_books[1:], 2.5), (100, -120, "draftkings"))
        self.assertEqual(production.select_total([], event_books, 3.5), (150, -170, "betmgm"))
        self.assertEqual(production.select_total([], event_books[3:], 3.5), (160, None, "pinnacle"))
        self.assertEqual(production.select_total([], [], 3.5), (None, None, None))
        self.assertEqual(production.select_main_total([], event_books), (2.5, -110, "fanduel"))

    def test_main_generates_independent_picks_and_missing_odds(self):
        event = {
            "id": "both", "home_team": "Home", "away_team": "Away",
            "commence_time": "2026-12-21T12:00:00Z",
            "bookmakers": [{"key": "fanduel", "markets": [{"key": "totals", "outcomes": [
                {"name": "Over", "point": 2.75, "price": -115},
                {"name": "Under", "point": 2.75, "price": -105},
            ]}]}],
        }
        no_fd = {
            **event, "id": "missing", "bookmakers": [{"key": "draftkings", "markets": [
                {"key": "totals", "outcomes": [{"name": "Over", "point": 2.5, "price": 100}]}
            ]}],
        }
        no_odds = {**event, "id": "no_odds", "bookmakers": []}
        stats = team_stats(1.72)
        alt = [{"key": "fanduel", "markets": [{"key": "alternate_totals", "outcomes": [
            {"name": "Over", "point": 2.5, "price": -110},
            {"name": "Under", "point": 2.5, "price": -110},
            {"name": "Over", "point": 3.5, "price": 100},
        ]}]}]
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(production, "RESULTS_DIR", Path(directory)), \
                patch.object(production, "LEAGUES", [("sport", "League", "slug")]), \
                patch.dict(production.os.environ, {"ODDS_API_KEY": "test"}), \
                patch.object(production, "fetch_sharp_metrics", return_value={"home": stats, "away": stats}), \
                patch.object(production, "get_events", return_value=[event, no_fd, no_odds]), \
                patch.object(production, "get_alternates", side_effect=[alt, [], []]), \
                patch.object(production, "dixon_coles_half_goals", return_value=(0.61, 0.55)):
            production.main()
            slate = json.loads((Path(directory) / "soccer_slate.json").read_text())
            board = {row["event_id"]: row for row in slate["full_board"]}
            self.assertEqual(board["both"]["fd_line"], "FanDuel Over 2.75 (-115)")
            self.assertEqual(board["both"]["main_point"], 2.75)
            self.assertEqual(board["both"]["edge_25_pct"], 11.0)
            self.assertEqual(board["both"]["edge_35_pct"], 7.3)
            self.assertIn("TOP PRIORITY", board["both"]["verdict_25"])
            self.assertIn("STRONG LEAN", board["both"]["verdict_35"])
            self.assertEqual(board["missing"]["fd_line"], "DraftKings Over 2.5 (+100)")
            self.assertIn("CLEARS 2.5", board["missing"]["verdict_25"])
            self.assertEqual(board["missing"]["verdict_35"], "CLEARS 3.5 — Odds Unavailable")
            self.assertEqual(board["no_odds"]["verdict_25"], "CLEARS 2.5 — Odds Unavailable")
            self.assertEqual(board["no_odds"]["verdict_35"], "CLEARS 3.5 — Odds Unavailable")
            self.assertEqual(board["no_odds"]["fd_line"], "Odds Unavailable")
            self.assertEqual(next(p for p in slate["picks"] if p["event_id"] == "missing")["retail_book"], "DraftKings")
            self.assertEqual({pick["target_line"] for pick in slate["picks"]}, {"Over 2.5", "Over 3.5"})
            self.assertEqual(slate["parlays"], [])
            readme = (Path(directory) / "README.md").read_text()
            self.assertIn("Full 96-Hour Match Board", readme)
            self.assertIn("| FD Line / Fallback | Verdict 2.5 | Verdict 3.5 | Flags |", readme)
            with (Path(directory) / "daily_market_log.csv").open() as handle:
                self.assertEqual(len(list(csv.DictReader(handle))), 3)
            production.append_market_log(slate["picks"], datetime.now(production.ET))
            with (Path(directory) / "daily_market_log.csv").open() as handle:
                self.assertEqual(len(list(csv.DictReader(handle))), 3)


if __name__ == "__main__":
    unittest.main()
