import csv
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import production


class ProductionTests(unittest.TestCase):
    def test_verdict_thresholds_and_probability_gates(self):
        cases = [
            (2.5, 3.15, 0.58, 3.5, "TOP PRIORITY"),
            (2.5, 2.95, 0.58, 2.0, "STRONG LEAN"),
            (2.5, 2.80, 0.58, 1.5, "LEAN"),
            (3.5, 3.55, 0.48, 4.0, "TOP PRIORITY"),
            (3.5, 3.30, 0.48, 2.0, "STRONG LEAN"),
            (3.5, 3.15, 0.48, 1.5, "LEAN"),
            (2.5, 3.15, 0.5799, 3.5, "PASS"),
            (3.5, 3.55, 0.4799, 4.0, "PASS"),
            (2.5, 2.799, 0.7, 5.0, "PASS"),
            (3.5, 3.15, 0.5, 1.49, "PASS"),
        ]
        for line, xg, probability, edge, expected in cases:
            with self.subTest(line=line, xg=xg, probability=probability, edge=edge):
                verdict, decision = production.evaluate_verdict(line, xg, probability, edge, -110)
                self.assertEqual(decision, expected)
                self.assertTrue(verdict.startswith("PASS (" if expected == "PASS" else f"CLEARS {line} ("))
        self.assertEqual(production.evaluate_verdict(2.5, 4, 0.8, None, None), ("PASS — Odds Unavailable", "PASS"))

    def test_juiced_parlay_leg_and_straight_boundaries(self):
        for odds in (-350, -340, -205, -200):
            with self.subTest(odds=odds):
                verdict, decision = production.evaluate_verdict(2.5, 3.25, 0.65, -8.0, odds)
                self.assertEqual(decision, "PARLAY LEG")
                self.assertIn("Parlay-Only", verdict)
        for xg, probability, odds in ((3.249, 0.65, -250), (3.25, 0.649, -250), (3.25, 0.65, -351)):
            self.assertEqual(production.evaluate_verdict(2.5, xg, probability, 10.0, odds)[1], "PASS")
        self.assertEqual(production.evaluate_verdict(2.5, 3.25, 0.65, 4.0, -199)[1], "TOP PRIORITY")
        for odds in (-150, -110, 100, 140):
            self.assertEqual(production.evaluate_verdict(3.5, 3.65, 0.55, -2.0, odds)[1], "STRONG LEAN")
            self.assertEqual(production.evaluate_verdict(3.5, 3.65, 0.55, 4.0, odds)[1], "TOP PRIORITY")
        self.assertEqual(production.evaluate_verdict(3.5, 3.65, 0.55, -2.0, -151)[1], "PASS")
        self.assertEqual(production.evaluate_verdict(3.5, 3.649, 0.55, -2.0, -150)[1], "PASS")
        self.assertEqual(production.evaluate_verdict(3.5, 3.65, 0.549, -2.0, -150)[1], "PASS")

    def test_parlays_use_ranked_unique_parlay_legs_and_posted_odds(self):
        picks = [
            {"event_id": str(i), "decision": "PARLAY LEG", "target_line": "Over 2.5",
             "model_prob": 0.70 + i / 100, "proj_xg": 3.5, "edge_pct": -1.0, "selected_odds": -200}
            for i in range(6)
        ]
        picks += [picks[0], {**picks[1], "event_id": "straight", "decision": "TOP PRIORITY"}]
        tickets = production.build_parlays(picks)
        self.assertEqual([len(ticket["legs"]) for ticket in tickets], [2, 3, 6])
        self.assertEqual([leg["event_id"] for leg in tickets[0]["legs"]], ["5", "4"])
        self.assertEqual(tickets[0]["combined_odds"], "+125")
        self.assertEqual(tickets[1]["combined_odds"], "+238")
        self.assertEqual(len({leg["event_id"] for leg in tickets[2]["legs"]}), 6)
        self.assertEqual(production.build_parlays(picks[:1]), [])
        self.assertEqual([len(ticket["legs"]) for ticket in production.build_parlays(picks[:2])], [2, 2])
        many = [{**picks[0], "event_id": str(i)} for i in range(20)]
        self.assertEqual(production.build_parlays(many)[-1]["combined_odds"], "+332426")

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
                 "avg_npxg": 1.5, "avg_ppda": 11, "avg_deep": 6, "rest_days": 7}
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
            self.assertEqual([len(par["legs"]) for par in slate["parlays"]], [2, 3, 4])
            self.assertTrue(all(leg["target_line"] == "Over 2.5"
                                for par in slate["parlays"] for leg in par["legs"]))
            readme = (Path(directory) / "README.md").read_text()
            self.assertIn("Parlay-Only", readme)
            self.assertIn("Combined odds: **-104**", readme)
            self.assertNotIn("Edge: +-", readme)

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
            "h_npxg": 1.69, "a_npxg": 1.69, "h_npxga": 1.69, "a_npxga": 1.69,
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
                patch.object(production, "dixon_coles_half_goals", return_value=(0.60, 0.55)):
            production.main()
            slate = json.loads((Path(directory) / "soccer_slate.json").read_text())
            board = {row["event_id"]: row for row in slate["full_board"]}
            self.assertEqual(board["both"]["fd_line"], "FanDuel Over 2.75 (-115)")
            self.assertEqual(board["both"]["main_point"], 2.75)
            self.assertEqual(board["both"]["edge_25_pct"], 10.0)
            self.assertEqual(board["both"]["edge_35_pct"], 7.3)
            self.assertIn("TOP PRIORITY", board["both"]["verdict_25"])
            self.assertIn("TOP PRIORITY", board["both"]["verdict_35"])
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
            self.assertIn("| FD Line / Fallback | Verdict 2.5 | Verdict 3.5 |", readme)
            with (Path(directory) / "daily_market_log.csv").open() as handle:
                self.assertEqual(len(list(csv.DictReader(handle))), 3)
            production.append_market_log(slate["picks"], datetime.now(production.ET))
            with (Path(directory) / "daily_market_log.csv").open() as handle:
                self.assertEqual(len(list(csv.DictReader(handle))), 3)


if __name__ == "__main__":
    unittest.main()
