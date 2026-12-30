import csv
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from scripts import feeds, production, scorecard, slate


def team_stats(rate=1.8):
    return {**{f"{period}_goals_{direction}": rate
               for period in ("season", "home", "away", "last10", "recent")
               for direction in ("for", "against")}, "source": "ESPN_GOALS"}


def fixture(eid="match", days=1, price=100):
    return {"id": eid, "home_team": "Home", "away_team": "Away",
            "commence_time": (datetime.now(timezone.utc) + timedelta(days=days)).isoformat(),
            "bookmakers": [{"key": "fanduel", "markets": [{"key": "totals", "outcomes": [
                {"name": "Over", "point": 2.5, "price": price},
                {"name": "Under", "point": 2.5, "price": -110},
            ]}]}]}


class ProductionTests(unittest.TestCase):
    def setUp(self):
        for target in ("get", "Session"):
            mock = patch.object(requests, target, side_effect=AssertionError("Unexpected network access"))
            mock.start()
            self.addCleanup(mock.stop)

    def test_bookmaker_filter_and_lookahead(self):
        now = datetime.now(timezone.utc)
        events = [{**fixture(str(hours)), "commence_time": (now + timedelta(hours=hours)).isoformat()}
                  for hours in (-1, 48, 95, 97)]
        response = Mock(status_code=200)
        response.json.return_value = events
        with patch.object(requests, "get", return_value=response) as get:
            self.assertEqual([e["id"] for e in production.get_events("test", "sport")], ["48", "95"])
            self.assertEqual(get.call_args.kwargs["params"]["bookmakers"], "fanduel,draftkings")
            response.json.return_value = {"bookmakers": []}
            production.get_alternates("test", "sport", "eid")
            self.assertEqual(get.call_args.kwargs["params"]["bookmakers"], "fanduel,draftkings")
        with patch.object(requests, "get", side_effect=requests.Timeout("offline")):
            with self.assertRaises(RuntimeError):
                production.get_events("test", "sport")

    def test_side_specific_price_fallback_never_uses_other_books(self):
        books = fixture()["bookmakers"]
        books[0]["markets"][0]["outcomes"].pop()
        books += [{"key": "draftkings", "markets": [{"key": "alternate_totals", "outcomes": [
            {"name": "Under", "point": 2.5, "price": 105},
        ]}]}, {"key": "pinnacle", "markets": [{"key": "totals", "outcomes": [
            {"name": "Under", "point": 2.5, "price": 200},
        ]}]}]
        self.assertEqual(production.select_total(books, [], 2.5), (100, None, "fanduel"))
        self.assertEqual(production.select_total(books, [], 2.5, side="Under"), (None, 105, "draftkings"))
        self.assertEqual(production.select_total(books[2:], [], 2.5, side="Under"), (None, None, None))

    def test_espn_structured_multihorizon_and_season_fallback(self):
        standings = Mock()
        standings.json.return_value = {"standings": {"entries": [{
            "team": {"id": "1", "displayName": "Home"},
            "stats": [{"name": k, "value": v} for k, v in
                      (("gamesPlayed", 12), ("pointsFor", 24), ("pointsAgainst", 12))],
        }]}}
        matches = []
        for i in range(1, 13):
            matches.append({"id": str(i), "date": f"2026-01-{i:02}T12:00:00Z", "competitions": [{
                "status": {"period": 2, "type": {"completed": True, "description": "Final"}},
                "competitors": [
                    {"team": {"id": "1"}, "homeAway": "home" if i % 2 else "away", "score": "2",
                     "statistics": [{"name": "expectedGoals", "value": i / 10}]},
                    {"team": {"id": "2"}, "homeAway": "away" if i % 2 else "home", "score": "1",
                     "statistics": [{"name": "expectedGoals", "value": 1}]},
                ],
            }]})
        schedule, styles = Mock(), Mock()
        schedule.json.return_value = {"events": matches}
        styles.json.return_value = {"stats": [{"name": "openPlayChancesPer90", "value": 10}]}
        with patch.object(production, "stats_get", side_effect=[standings, schedule, styles]):
            data = production.fetch_sharp_metrics("eng.1")["home"]
        self.assertEqual(data["source"], "ESPN_XG")
        self.assertAlmostEqual(data["home_xg_for"], .6)
        self.assertAlmostEqual(data["last10_xg_for"], .75)
        self.assertAlmostEqual(data["recent_xg_for"], 1.0)
        self.assertEqual(data["open_play_chances"], 10)
        with patch.object(production, "stats_get", side_effect=[standings, requests.Timeout(), styles]):
            data = production.fetch_sharp_metrics("eng.1")["home"]
        self.assertEqual(data["source"], "ESPN_SEASON_GOALS")
        self.assertEqual(data["recent_goals_for"], 2)

    def test_cache_survives_outage_without_renewing_or_accepting_scraped_data(self):
        now = datetime.now(timezone.utc)
        old = {**team_stats(), "observed_at": (now - timedelta(days=2)).isoformat()}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(production, "RESULTS_DIR", Path(directory)), \
                patch.object(production, "fetch_sharp_metrics", return_value={"home": old}) as fetch:
            production.team_metrics("eng.1")
            fetch.return_value = {"home": {**team_stats(.8), "source": "ESPN_SEASON_GOALS"}}
            fallback = production.team_metrics("eng.1")["home"]
            self.assertEqual(fallback["observed_at"], old["observed_at"])
            self.assertEqual(fallback["recent_goals_for"], 1.8)
            self.assertEqual(fallback["season_goals_for"], .8)
            self.assertTrue(fallback["cache_fallback"])
            path = Path(directory) / "soccer_tactical_cache.json"
            cache = json.loads(path.read_text())
            cache["eng.1"]["teams"]["home"]["observed_at"] = (now - timedelta(days=31)).isoformat()
            path.write_text(json.dumps(cache))
            fetch.return_value = {}
            self.assertEqual(production.team_metrics("eng.1"), {})
        self.assertFalse(production.valid_metrics({**team_stats(), "source": "UNDERSTAT_XG"}))

    def run_pipeline(self, directory, events, pool=None, statuses=(), provider=None, alternates=()):
        if provider is None:
            provider = Mock()
            provider.squads.return_value = {}
        provider.fixtures.return_value = list(statuses)
        provider.match_cache = {}
        with patch.object(production, "RESULTS_DIR", Path(directory)), \
                patch.object(production, "LEAGUES", [("soccer_epl", "EPL", "eng.1")]), \
                patch.dict(production.os.environ, {"ODDS_API_KEY": "test"}), \
                patch.object(production, "team_metrics", return_value=pool if pool is not None else {
                    "home": team_stats(), "away": team_stats()}), \
                patch.object(production, "get_events", return_value=events), \
                patch.object(production, "get_alternates", return_value=list(alternates)), \
                patch.object(feeds, "ESPN", return_value=provider), \
                patch.object(feeds, "fpl_squads", return_value={}):
            production.main()
        return json.loads((Path(directory) / "daily_slate.json").read_text())

    def test_confirmed_lineup_does_not_leak_into_a_later_fixture(self):
        near, later = fixture("near"), fixture("later", 2)
        near["commence_time"] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        statuses = [{"id": event["id"], "date": event["commence_time"], "competitions": [{
            "status": {"type": {"name": "STATUS_SCHEDULED"}}, "competitors": [
                {"homeAway": "home", "team": {"displayName": "Home"}},
                {"homeAway": "away", "team": {"displayName": "Away"}}]}]} for event in (near, later)]
        provider = Mock()
        provider.squads.return_value = {"home": {"team_id": "1", "players": [], "flags": []}}

        def lineup(slug, event, squads):
            squads["home"]["starter_ids"] = [str(i) for i in range(11)]

        provider.lineup.side_effect = lineup
        with tempfile.TemporaryDirectory() as directory:
            data = self.run_pipeline(directory, [near, later], statuses=statuses, provider=provider)
        self.assertIn("starter_ids", data["matches"][0]["home_squad"])
        self.assertNotIn("starter_ids", data["matches"][1]["home_squad"])
        self.assertEqual(provider.lineup.call_count, 1)

    def test_complete_export_raw_edge_and_compact_chronological_tables(self):
        events = [fixture("late", 3), fixture("early", 1), fixture("middle", 2, -300)]
        with tempfile.TemporaryDirectory() as directory:
            data = self.run_pipeline(directory, events)
            self.assertEqual(data["slate_count"], 3)
            self.assertEqual(len(data["evaluations"]), 6)
            self.assertEqual({row["decision"] for row in data["evaluations"]}, {"PLAY", "PASS"})
            early = next(row for row in data["evaluations"] if row["event_id"] == "early"
                         and row["target_line"] == "Over 2.5")
            self.assertAlmostEqual(early["edge_pct"], 100 * (early["model_prob"] - .5))
            self.assertEqual(early["tier"], "TOP PRIORITY")
            middle = next(row for row in data["evaluations"] if row["event_id"] == "middle"
                          and row["target_line"] == "Over 2.5")
            self.assertEqual(middle["decision"], "PASS")
            self.assertGreater(middle["model_prob"], .60)
            readme = (Path(directory) / "README.md").read_text()
            self.assertIn("PLAY (TOP PRIORITY)", readme)
            self.assertEqual(readme.count("### "), 3)
            self.assertEqual(readme.count("| Time (ET) | Match | Proj (A-H) |"), 3)
            self.assertNotIn("Under", readme)
            self.assertNotIn("Over 1.5", readme)
            self.assertEqual(readme.count("| Over 3.5 |"), 3)
            with (Path(directory) / "history_log.csv").open() as handle:
                self.assertEqual(len(list(csv.DictReader(handle))), 6)
            self.assertEqual(data, json.loads((Path(directory) / "soccer_slate.json").read_text()))
            archived = json.loads((Path(directory) / "soccer_history.jsonl").read_text())
            self.assertEqual(len(archived["picks"]), 6)

    def test_missing_data_and_missing_odds_stay_on_board(self):
        events = [fixture(), {**fixture("no-odds"), "bookmakers": []}]
        with tempfile.TemporaryDirectory() as directory:
            data = self.run_pipeline(directory, events, pool={})
            self.assertEqual(len(data["evaluations"]), 4)
            self.assertTrue(all(row["decision"] == "PASS" for row in data["evaluations"]))
            priced = next(row for row in data["evaluations"] if row["event_id"] == "match")
            self.assertIsNotNone(priced["model_prob"])
            self.assertIn("MARKET_IMPLIED_ESTIMATE", priced["flags"])
            self.assertTrue(all(row["model_prob"] is None for row in data["evaluations"]
                                if row["event_id"] == "no-odds"))
            self.assertIsNone(data["matches"][1]["lambda_home"])
            self.assertIn("Unavailable", (Path(directory) / "README.md").read_text())

    def test_partial_season_and_alternates_use_win_probability_and_real_prices(self):
        event = fixture(price=-110)
        offers = [
            {"key": "fanduel", "markets": [{"key": "alternate_totals", "outcomes": [
                {"name": "Over", "point": 1.5, "price": -180},
                {"name": "Over", "point": 2.0, "price": -140}]}]},
            {"key": "draftkings", "markets": [{"key": "alternate_totals", "outcomes": [
                {"name": "Over", "point": 1.5, "price": -150}]}]},
        ]
        partial = {"season_goals_for": 1.34, "season_goals_against": 1.34,
                   "source": "ESPN_SEASON_GOALS"}
        self.assertTrue(production.valid_metrics(partial))
        with tempfile.TemporaryDirectory() as directory:
            data = self.run_pipeline(directory, [event], pool={"home": partial, "away": partial},
                                     alternates=offers)
            rows = {row["target_line"]: row for row in data["evaluations"]}
            self.assertEqual(rows["Over 2.5"]["decision"], "PASS")
            self.assertNotIn("Over 1.5", rows)
            self.assertNotIn("Under 2.5", rows)
            self.assertEqual(rows["Over 2.0"]["decision"], "PASS")
            self.assertGreater(rows["Over 2.0"]["push_prob"], 0)
            conditional = rows["Over 2.0"]["model_prob"] / (1 - rows["Over 2.0"]["push_prob"])
            self.assertAlmostEqual(rows["Over 2.0"]["edge_pct"], 100 * (conditional - 140 / 240))

    def test_same_book_market_fallback_and_insufficient_market(self):
        books = fixture()["bookmakers"]
        total = production.market_total(books, [])
        over = 1 - production.model.under_probability(total / 2, total / 2)
        self.assertAlmostEqual(over, .5 / (.5 + 110 / 210))
        books[0]["markets"][0]["outcomes"].pop()
        self.assertIsNone(production.market_total(books, []))

    def test_whole_goal_alternate_can_play_with_push_adjusted_edge(self):
        offers = [{"key": "fanduel", "markets": [{"key": "alternate_totals", "outcomes": [
            {"name": "Over", "point": 2.0, "price": -150}]}]}]
        with tempfile.TemporaryDirectory() as directory:
            data = self.run_pipeline(directory, [fixture(price=-200)],
                                     pool={"home": team_stats(1.6), "away": team_stats(1.6)},
                                     alternates=offers)
            rows = {row["target_line"]: row for row in data["evaluations"]}
            self.assertEqual(rows["Over 2.5"]["decision"], "PASS")
            self.assertEqual(rows["Over 2.0"]["decision"], "PLAY")
            self.assertGreater(rows["Over 2.0"]["push_prob"], 0)
            self.assertEqual(rows["Over 2.0"]["model_prob"], rows["Over 2.5"]["model_prob"])

    def test_market_only_fallback_can_evaluate_a_priced_over_35(self):
        offers = [{"key": "fanduel", "markets": [{"key": "alternate_totals", "outcomes": [
            {"name": "Over", "point": 3.5, "price": 200}]}]}]
        with tempfile.TemporaryDirectory() as directory:
            data = self.run_pipeline(directory, [fixture()], pool={}, alternates=offers)
            row = next(row for row in data["evaluations"] if row["target_line"] == "Over 3.5")
            self.assertIn("MARKET_IMPLIED_ESTIMATE", row["flags"])
            self.assertEqual(row["selected_odds"], 200)

    def test_over_20_price_filter_even_when_over_25_plays(self):
        for price, included in [(-165, True), (-170, True), (-200, True), (-201, False), (100, True)]:
            with self.subTest(price=price), tempfile.TemporaryDirectory() as directory:
                offers = [{"key": "fanduel", "markets": [{"key": "alternate_totals", "outcomes": [
                    {"name": "Over", "point": 2.0, "price": price}]}]}]
                data = self.run_pipeline(directory, [fixture()], alternates=offers)
                rows = {row["target_line"]: row for row in data["evaluations"]}
                self.assertEqual(rows["Over 2.5"]["decision"], "PLAY")
                self.assertEqual("Over 2.0" in rows, included)
                if included and rows["Over 2.0"]["decision"] == "PLAY":
                    self.assertGreaterEqual(rows["Over 2.0"]["model_prob"], .60)
                    self.assertGreater(rows["Over 2.0"]["edge_pct"], 0)
                if price == -200:
                    self.assertEqual(rows["Over 2.0"]["decision"], "PLAY")
                    self.assertIn("Consensus override", rows["Over 2.0"]["reason"])

    def test_over_35_is_independent_and_obeys_price_cap(self):
        for price, decision in [(-165, "PLAY"), (-170, "PLAY"), (-200, "PLAY"), (-201, "PASS")]:
            with self.subTest(price=price), tempfile.TemporaryDirectory() as directory:
                offers = [{"key": "fanduel", "markets": [{"key": "alternate_totals", "outcomes": [
                    {"name": "Over", "point": 3.5, "price": price}]}]}]
                data = self.run_pipeline(directory, [fixture(price=-300)],
                                         pool={"home": team_stats(3), "away": team_stats(3)},
                                         alternates=offers)
                rows = {row["target_line"]: row for row in data["evaluations"]}
                self.assertEqual(rows["Over 2.5"]["decision"], "PASS")
                self.assertGreater(rows["Over 3.5"]["model_prob"], .60)
                self.assertGreater(rows["Over 3.5"]["edge_pct"], 0)
                self.assertEqual(rows["Over 3.5"]["decision"], decision)

    def test_render_groups_date_league_and_sorts_by_kickoff_et(self):
        base = {"event_id": "1", "league": "EPL", "matchup": "Late @ Home",
                "lambda_home": 1.0, "lambda_away": 2.0, "target_line": "Over 2.5",
                "selected_odds": -110, "retail_book": "FanDuel", "model_prob": .5,
                "edge_pct": -2.0, "decision": "PASS", "tier": "PASS",
                "reason": "Win probability below minimum"}
        rows = [
            {**base, "commence_time": "2027-01-02T18:00:00Z"},
            {**base, "event_id": "2", "matchup": "Early @ Home", "commence_time": "2027-01-02T14:00:00Z"},
            {**base, "event_id": "3", "league": "La Liga", "commence_time": "2027-01-02T15:00:00Z"},
            {**base, "event_id": "5", "league": "EFL Championship", "matchup": "Brentford @ Coventry City",
             "commence_time": "2027-01-02T15:30:00Z"},
            {**base, "event_id": "4", "commence_time": "2027-01-03T02:00:00Z"},
            {**base, "target_line": "Under 2.5", "commence_time": "2027-01-02T14:00:00Z"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            slate.render(Path(directory), rows)
            readme = (Path(directory) / "README.md").read_text()
        self.assertEqual(readme.count("### Jan 2, 2027 — EPL"), 1)
        self.assertEqual(readme.count("### Jan 2, 2027 — La Liga"), 1)
        championship = readme.split("### Jan 2, 2027 — EFL Championship")[1].split("###")[0]
        self.assertIn("Brentford @ Coventry City", championship)
        epl = readme.split("### Jan 2, 2027 — EPL")[1].split("###")[0]
        self.assertNotIn("Brentford @ Coventry City", epl)
        self.assertLess(epl.index("Early @ Home"), epl.index("Late @ Home"))
        self.assertIn("09:00 PM", epl)
        self.assertNotIn("Under", readme)

    def test_consensus_override_applies_with_positive_edge(self):
        with tempfile.TemporaryDirectory() as directory:
            data = self.run_pipeline(directory, [fixture("cap", price=-165), fixture("juice", price=-170)],
                                     pool={"home": team_stats(2), "away": team_stats(2)})
            rows = {row["event_id"]: row for row in data["evaluations"]
                    if row["target_line"] == "Over 2.5"}
            self.assertEqual(rows["cap"]["decision"], "PLAY")
            self.assertGreater(rows["juice"]["edge_pct"], 0)
            self.assertEqual(rows["juice"]["decision"], "PLAY")
            self.assertIn("Consensus override", rows["juice"]["reason"])

    def test_override_uses_unrounded_signals_and_explains_passes(self):
        info = {"lambda_home": 1.0, "lambda_away": 1.0, "blocked": False, "flags": []}
        cases = ((.707, -170, "PLAY", "Consensus override"),
                 (.68, -200, "PASS", "Consensus override not met"),
                 (.72, -200, "PLAY", "Consensus override"),
                 (.72, -201, "PASS", "Price exceeds cap"),
                 (.60, -170, "PASS", "Non-positive edge"))
        for probability, odds, decision, reason in cases:
            with self.subTest(probability=probability, odds=odds), \
                    patch.object(production, "dixon_coles_half_goals", return_value=(probability, 0)):
                row = slate.evaluate(production, info, {}, 2.5, odds, "fanduel")
                self.assertEqual(row["decision"], decision)
                self.assertIn(reason, row["reason"])

    def test_championship_pipeline_uses_its_own_competition(self):
        self.assertIn(("soccer_efl_champ", "EFL Championship", "eng.2"), production.LEAGUES)
        self.assertEqual(scorecard.ESPN_LEAGUES["soccer_efl_champ"], "eng.2")
        provider = Mock()
        provider.squads.return_value = {}
        provider.fixtures.return_value = []
        provider.match_cache = {}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(production, "RESULTS_DIR", Path(directory)), \
                patch.object(production, "LEAGUES", [("soccer_efl_champ", "EFL Championship", "eng.2")]), \
                patch.dict(production.os.environ, {"ODDS_API_KEY": "test"}), \
                patch.object(production, "team_metrics", return_value={"home": team_stats(), "away": team_stats()}) as metrics, \
                patch.object(production, "get_events", return_value=[fixture()]), \
                patch.object(production, "get_alternates", return_value=[]), \
                patch.object(feeds, "ESPN", return_value=provider):
            production.main()
            data = json.loads((Path(directory) / "daily_slate.json").read_text())
            self.assertIn("EFL Championship", (Path(directory) / "README.md").read_text())
        metrics.assert_called_once_with("eng.2", provider)
        provider.fixtures.assert_called_once()
        self.assertEqual(provider.fixtures.call_args.args[0], "eng.2")
        self.assertEqual(data["evaluations"][0]["sport"], "soccer_efl_champ")
        self.assertEqual(data["evaluations"][0]["league"], "EFL Championship")

    def test_only_postponed_cancelled_events_are_blocked(self):
        events = [fixture("postponed"), fixture("active"), fixture("cancelled")]
        statuses = []
        for event, status in zip(events, ("STATUS_POSTPONED", "STATUS_SCHEDULED", "STATUS_CANCELED")):
            statuses.append({"id": event["id"], "date": event["commence_time"], "competitions": [{
                "status": {"type": {"name": status}}, "competitors": [
                    {"homeAway": "home", "team": {"displayName": "Home"}},
                    {"homeAway": "away", "team": {"displayName": "Away"}}]}]})
        # Unique kickoffs are needed for the provider's deliberately strict matcher.
        for index, event in enumerate(events):
            event["commence_time"] = (datetime.now(timezone.utc) + timedelta(days=1, hours=13 * index)).isoformat()
            statuses[index]["date"] = event["commence_time"]
        with tempfile.TemporaryDirectory() as directory:
            data = self.run_pipeline(directory, events, statuses=statuses)
            by_id = {row["event_id"]: row for row in data["matches"]}
            self.assertTrue(by_id["postponed"]["blocked"])
            self.assertTrue(by_id["cancelled"]["blocked"])
            self.assertFalse(by_id["active"]["blocked"])
            self.assertEqual(by_id["active"]["decision"], "PLAY")
            self.assertTrue(all(row["lambda_home"] is not None for row in data["matches"]))


if __name__ == "__main__":
    unittest.main()
