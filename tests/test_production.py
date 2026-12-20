import csv
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import production


class ProductionTests(unittest.TestCase):
    def setUp(self):
        network = patch.object(production.requests, "get", side_effect=AssertionError("Unexpected network access"))
        network.start()
        self.addCleanup(network.stop)
        lineups = patch.object(production.tactical, "lineup_flags", return_value=["STARTING_XI_UNAVAILABLE"])
        lineups.start()
        self.addCleanup(lineups.stop)

    def test_verdict_thresholds_and_probability_gates(self):
        cases = [
            (2.5, 3.10, 0.61, -240, "STRONG LEAN"),
            (2.5, 3.35, 0.61, -240, "TOP PRIORITY"),
            (2.5, 3.10, 0.61, -241, "PARLAY LEG"),
            (2.5, 3.10, 0.61, -360, "PARLAY LEG"),
            (2.5, 3.10, 0.61, -361, "PASS"),
            (2.5, 3.099, 0.61, -110, "PASS"),
            (2.5, 3.10, 0.609, -110, "PASS"),
            (3.5, 3.65, 0.55, -185, "STRONG LEAN"),
            (3.5, 3.90, 0.55, -185, "TOP PRIORITY"),
            (3.5, 3.90, 0.55, -186, "PASS"),
            (3.5, 3.649, 0.55, 100, "PASS"),
            (3.5, 3.65, 0.549, 100, "PASS"),
        ]
        for line, xg, probability, odds, expected in cases:
            with self.subTest(line=line, xg=xg, probability=probability, odds=odds):
                verdict, decision = production.evaluate_verdict(line, xg, probability, -10.0, odds)
                self.assertEqual(decision, expected)
                if expected == "PARLAY LEG":
                    self.assertIn("Parlay-Only", verdict)
        self.assertEqual(production.evaluate_verdict(2.5, 4, 0.8, None, None), ("PASS — Odds Unavailable", "PASS"))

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
        stats = {"h_npxg": 1.8, "a_npxg": 1.8, "h_npxga": 1.8, "a_npxga": 1.8,
                 "avg_npxg": 0.95, "avg_ppda": 11, "avg_deep": 6, "rest_days": 7}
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
        stats = {"h_npxg": 1.8, "a_npxg": 1.8, "h_npxga": 1.8, "a_npxga": 1.8,
                 "avg_npxg": 1.5, "avg_ppda": 11, "avg_deep": 6, "rest_days": 7}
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
        stats = {
            "h_npxg": 1.72, "a_npxg": 1.72, "h_npxga": 1.72, "a_npxga": 1.72,
            "avg_npxg": 1.5, "avg_ppda": 11, "avg_deep": 6, "rest_days": 7,
        }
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
            self.assertEqual(board["missing"]["verdict_35"], "PASS — Odds Unavailable")
            self.assertEqual(board["no_odds"]["verdict_25"], "PASS — Odds Unavailable")
            self.assertEqual(board["no_odds"]["verdict_35"], "PASS — Odds Unavailable")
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
