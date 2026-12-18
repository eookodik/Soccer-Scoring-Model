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
                verdict, decision = production.evaluate_verdict(line, xg, probability, edge)
                self.assertEqual(decision, expected)
                self.assertTrue(verdict.startswith("PASS (" if expected == "PASS" else f"CLEARS {line} ("))
        self.assertEqual(production.evaluate_verdict(2.5, 4, 0.8, None), ("PASS (N/A)", "PASS"))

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
        self.assertEqual(get.call_args_list[0].kwargs["params"]["regions"], "us")
        self.assertEqual(get.call_args_list[0].kwargs["params"]["markets"], "totals")

    def test_alternate_totals_do_not_use_draftkings_as_fanduel(self):
        response = Mock(status_code=200)
        response.json.return_value = {"bookmakers": [{
            "key": "draftkings", "markets": [{"key": "alternate_totals", "outcomes": [
                {"name": "Over", "point": 2.5, "price": 100}
            ]}]
        }]}
        with patch.object(production.requests, "get", return_value=response):
            self.assertEqual(production.get_alternates("key", "sport", "event"), ({}, {}))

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
        stats = {
            "h_npxg": 1.69, "a_npxg": 1.69, "h_npxga": 1.69, "a_npxga": 1.69,
            "avg_npxg": 1.5, "avg_ppda": 11, "avg_deep": 6, "rest_days": 7,
        }
        alt = {2.5: {"Over": -110, "Under": -110}, 3.5: {"Over": 100}}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(production, "RESULTS_DIR", Path(directory)), \
                patch.object(production, "LEAGUES", [("sport", "League", "slug")]), \
                patch.dict(production.os.environ, {"ODDS_API_KEY": "test"}), \
                patch.object(production, "fetch_sharp_metrics", return_value={"home": stats, "away": stats}), \
                patch.object(production, "get_events", return_value=[event, no_fd]), \
                patch.object(production, "get_alternates", side_effect=[(alt, {}), ({}, {})]), \
                patch.object(production, "dixon_coles_half_goals", return_value=(0.60, 0.55)):
            production.main()
            slate = json.loads((Path(directory) / "soccer_slate.json").read_text())
            board = {row["event_id"]: row for row in slate["full_board"]}
            self.assertEqual(board["both"]["fd_line"], "Over 2.75 (-115)")
            self.assertEqual(board["both"]["main_point"], 2.75)
            self.assertEqual(board["both"]["edge_25_pct"], 10.0)
            self.assertEqual(board["both"]["edge_35_pct"], 7.3)
            self.assertIn("TOP PRIORITY", board["both"]["verdict_25"])
            self.assertIn("TOP PRIORITY", board["both"]["verdict_35"])
            self.assertEqual(board["missing"]["verdict_25"], "PASS (N/A)")
            self.assertEqual(board["missing"]["verdict_35"], "PASS (N/A)")
            self.assertEqual({pick["target_line"] for pick in slate["picks"]}, {"Over 2.5", "Over 3.5"})
            self.assertEqual(slate["parlays"], [])
            readme = (Path(directory) / "README.md").read_text()
            self.assertIn("Full 96-Hour Match Board", readme)
            self.assertIn("| FD Line | Verdict 2.5 | Verdict 3.5 |", readme)
            with (Path(directory) / "daily_market_log.csv").open() as handle:
                self.assertEqual(len(list(csv.DictReader(handle))), 2)
            production.append_market_log(slate["picks"], datetime.now(production.ET))
            with (Path(directory) / "daily_market_log.csv").open() as handle:
                self.assertEqual(len(list(csv.DictReader(handle))), 2)


if __name__ == "__main__":
    unittest.main()
