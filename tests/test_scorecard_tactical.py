import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import production, scorecard, tactical


def event(eid, day="2026-12-19"):
    return {"event_id": eid, "sport": "soccer_epl", "home_team": "Home", "away_team": "Away",
            "matchup": "Away @ Home", "commence_time": f"{day}T15:00:00Z"}


def pick(eid, odds=-200, decision="STRONG LEAN", line="Over 2.5"):
    return {"event_id": eid, "decision": decision, "target_line": line, "selected_odds": odds}


def espn(eid="1", score=(2, 1), completed=True):
    return {"id": eid, "date": "2026-12-19T15:00:00Z", "competitions": [{
        "status": {"period": 2, "type": {"completed": completed, "description": "Final"}},
        "competitors": [
            {"homeAway": "home", "team": {"displayName": "Home"}, "score": str(score[0])},
            {"homeAway": "away", "team": {"displayName": "Away"}, "score": str(score[1])},
        ],
    }]}


def encoded(name, value):
    escaped = json.dumps(value).replace("\\", "\\\\").replace("'", "\\x27")
    return f"{name} = JSON.parse('{escaped}')"


class TacticalTests(unittest.TestCase):
    def setUp(self):
        network = patch.object(tactical.requests, "get", side_effect=AssertionError("Unexpected network access"))
        network.start()
        self.addCleanup(network.stop)

    def test_recent_matches_and_shot_proxies(self):
        games = [{"id": str(i), "isResult": True, "datetime": f"2026-12-{i:02} 12:00:00",
                  "h": {"id": "1"}, "a": {"id": "2"}} for i in range(1, 8)]
        games.append({"id": "99", "isResult": False, "datetime": "2026-12-08 12:00:00",
                      "h": {"id": "1"}, "a": {"id": "2"}})
        matches = tactical.recent_matches(encoded("datesData", games), "1",
                                          datetime(2026, 12, 20, tzinfo=timezone.utc))
        self.assertEqual(matches, [(str(i), "h") for i in range(7, 2, -1)])
        shots = [
            {"xG": ".35", "X": ".90", "Y": ".5", "minute": "45", "result": "Goal"},
            {"xG": ".1", "X": ".84", "Y": ".5", "minute": "46", "result": "Goal"},
            {"xG": ".4", "X": ".9", "Y": ".8", "minute": "30", "result": "SavedShot"},
        ]
        result = tactical.shot_proxies([shots, []])
        self.assertEqual(result, {"big_chances": 1.0, "box_shots": 0.5,
                                  "first_half_rate": 0.5, "matches": 2})
        self.assertLessEqual(abs(tactical.adjustment(result, result)), 0.25)
        extreme = {"big_chances": 100, "box_shots": 100, "first_half_rate": 1}
        self.assertAlmostEqual(tactical.adjustment(extreme, extreme), 0.25)
        self.assertEqual(tactical.adjustment(None, extreme), 0)
        with self.assertRaises(ValueError):
            tactical.shot_proxies([[{**shots[0], "X": "2"}]])

    def test_fetch_shots_and_unavailable_source(self):
        response = Mock()
        response.text = encoded("shotsData", {"h": [], "a": []})
        with patch.object(tactical.requests, "get", return_value=response) as get:
            source = tactical.Understat()
            self.assertEqual(source.team({"recent_matches": [("12", "h")]} )["matches"], 1)
            source.team({"recent_matches": [("12", "a")]})
            self.assertEqual(get.call_count, 1)
        with patch.object(tactical.requests, "get", side_effect=tactical.requests.Timeout("offline")):
            self.assertIsNone(tactical.Understat().team({"recent_matches": [("12", "h")]}))

    def test_understat_league_xg_and_partial_invalid_teams(self):
        now = datetime(2026, 12, 26, tzinfo=timezone.utc)
        rows = [{"date": f"2026-12-{i:02} 12:00:00", "h_a": "h" if i % 2 else "a",
                 "xG": i, "xGA": 1, "scored": 2, "missed": 1} for i in range(1, 7)]
        response = Mock()
        response.text = encoded("teamsData", {"1": {"title": "Manchester United", "history": rows},
                                             "2": {"title": "Bad Team", "history": [{**rows[0], "xG": "nan"}]}})
        get = Mock(return_value=response)
        data = tactical.league_xg("eng.1", 2026, now, get)["Manchester United"]
        self.assertEqual(data["season_xg_for"], 3.5)
        self.assertEqual(data["recent_xg_for"], 4)
        self.assertEqual(data["home_xg_for"], 3)
        self.assertEqual(data["away_xg_for"], 4)
        self.assertEqual(data["source"], "UNDERSTAT_XG")
        response.text = "<html>blocked</html>"
        self.assertEqual(tactical.league_xg("eng.1", 2026, now, get), {})
        self.assertEqual(tactical.embedded_json('teamsData = JSON.parse("{\\\"id\\\": 1}")', "teamsData"), {"id": 1})

    def test_starting_xi_flags_and_missing_lineups(self):
        fixture = event("1")
        now = datetime(2026, 12, 19, 14, tzinfo=timezone.utc)
        def group(team):
            return {"team": {"displayName": team}, "statistics": [{"athletes": [
                {"starter": True, "athlete": {"displayName": f"{team} Player {i}"}} for i in range(11)
            ]}]}
        response = Mock()
        response.json.return_value = {"boxscore": {"players": [group("Home"), group("Away")]}}
        with patch.object(scorecard, "scoreboard", return_value=[espn()]), \
                patch.object(tactical.requests, "get", return_value=response):
            self.assertEqual(tactical.lineup_flags("soccer_epl", fixture, ["Home Player 1"],
                                                  ["Away Missing"], now),
                             ["AWAY_POSSIBLE_KEY_ATTACKER_NOT_IN_XI: Away Missing"])
            self.assertEqual(tactical.lineup_flags("soccer_epl", fixture, [], [], now),
                             ["HOME_KEY_ATTACKERS_UNAVAILABLE", "AWAY_KEY_ATTACKERS_UNAVAILABLE"])
            response.json.return_value = {"boxscore": {"players": []}}
            self.assertEqual(tactical.lineup_flags("soccer_epl", fixture, [], [], now),
                             ["STARTING_XI_UNAVAILABLE"])

    def test_projection_uses_goal_rates_and_archives(self):
        kickoff = datetime.now(timezone.utc) + timedelta(days=1)
        fixture = {"id": "future", "home_team": "Home", "away_team": "Away",
                   "commence_time": kickoff.isoformat(),
                   "bookmakers": [{"key": "fanduel", "markets": [{"key": "totals", "outcomes": [
                       {"name": "Over", "point": 2.5, "price": -200},
                       {"name": "Under", "point": 2.5, "price": 170},
                   ]}]}]}
        team_stats = {"home_goals_for": 1.8, "away_goals_for": 1.8,
                      "home_goals_against": 1.8, "away_goals_against": 1.8,
                      "recent_goals_for": 1.8, "recent_goals_against": 1.8,
                      "season_goals_for": 1.8, "season_goals_against": 1.8}
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(production, "RESULTS_DIR", Path(directory)), \
                patch.object(production, "LEAGUES", [("soccer_epl", "EPL", "EPL")]), \
                patch.dict(production.os.environ, {"ODDS_API_KEY": "test"}), \
                patch.object(production, "fetch_sharp_metrics", return_value={"home": team_stats, "away": team_stats}), \
                patch.object(tactical, "league_xg", return_value={}), \
                patch.object(production, "get_events", return_value=[fixture]), \
                patch.object(production, "get_alternates", return_value=[]), \
                patch.object(tactical, "lineup_flags", return_value=["STARTING_XI_UNAVAILABLE"]), \
                patch.object(production, "dixon_coles_half_goals", return_value=(0.7, 0.4)) as poisson:
            production.main()
            board = json.loads((Path(directory) / "soccer_slate.json").read_text())["full_board"][0]
            self.assertAlmostEqual(board["proj_xg"], 3.6)
            self.assertAlmostEqual(sum(poisson.call_args.args), 3.6)
            self.assertNotIn("TACTICAL_DATA_UNAVAILABLE", board["flags"])
            self.assertIn("STARTING_XI_UNAVAILABLE", board["flags"])
            events, latest, _ = scorecard.load_history(Path(directory) / "soccer_history.jsonl")
            self.assertIn("future", events)
            self.assertEqual(len(latest["future"][1]), 1)
            self.assertIn("0-0-0 | N/A | 1", (Path(directory) / "SOCCER_PERFORMANCE.md").read_text())


class ScorecardTests(unittest.TestCase):
    def setUp(self):
        network = patch.object(scorecard.requests, "get", side_effect=AssertionError("Unexpected network access"))
        network.start()
        self.addCleanup(network.stop)

    def test_latest_pre_kickoff_snapshot_and_persistent_parlays(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history"
            events = [event("1"), event("2"), event("3")]
            legs = [pick("1"), pick("2", -100), pick("3", 150)]
            ticket = {"legs": legs}
            scorecard.archive(path, "2026-12-19T12:00:00+00:00", events, legs, [ticket])
            # A later pass removes the straight but not the published ticket.
            scorecard.archive(path, "2026-12-19T14:00:00+00:00", events, legs[1:], [ticket])
            scorecard.archive(path, "2026-12-19T15:01:00+00:00", events, legs, [ticket])
            loaded_events, latest, tickets = scorecard.load_history(path)
            self.assertEqual(len(loaded_events), 3)
            self.assertEqual(latest["1"][1], [])
            self.assertEqual(len(tickets), 1)
            self.assertEqual(tickets[0][0].hour, 12)

    def test_score_matching_regulation_and_report(self):
        self.assertEqual(scorecard.final_score(espn()), 3)
        structured = espn()
        structured["competitions"][0]["competitors"][0]["score"] = {"displayValue": "2"}
        self.assertEqual(scorecard.final_score(structured), 3)
        structured["competitions"][0]["competitors"][0]["score"] = {"value": 1.5}
        with self.assertRaises(ValueError):
            scorecard.final_score(structured)
        fixture = event("1")
        self.assertIsNotNone(scorecard.match_event([espn()], fixture))
        self.assertIsNone(scorecard.match_event([espn(), espn("2")], fixture))
        extra = espn()
        extra["competitions"][0]["status"]["period"] = 4
        self.assertIsNone(scorecard.final_score(extra))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evs = [event("1"), event("2"), event("3"), event("4")]
            picks = [pick("1"), pick("2", 150), pick("3", -300, "PARLAY LEG"), pick("4")]
            scorecard.archive(root / "soccer_history.jsonl", "2026-12-19T12:00:00+00:00",
                              evs, picks, [{"legs": picks[:3]}])
            (root / "soccer_scores.json").write_text(json.dumps({"1": 3, "2": 1, "3": 3}))
            with patch.object(scorecard, "scoreboard", return_value=[]):
                scorecard.update(root, datetime(2026, 12, 20, tzinfo=timezone.utc))
            report = (root / "SOCCER_PERFORMANCE.md").read_text()
            self.assertIn("| Straight picks | 1-1-0 | 50.0% | 1 | -0.50 | -25.0% |", report)
            self.assertIn("| Published parlays | 0-1-0 | 0.0% | 0 | -1.00 | -100.0% |", report)
            self.assertEqual(scorecard.grade(pick("1", line="Over 3.0"), {"1": 3}), "push")
            self.assertEqual(scorecard.stats([("push", 0), ("pending", 0)])[1], "N/A")

    def test_parlay_win_push_and_pending(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            evs = [event(str(i)) for i in range(1, 7)]
            picks = [pick(str(i), -200) for i in range(1, 7)]
            tickets = [
                {"legs": [picks[0], picks[1], pick("3", -200, line="Over 3.0")]},
                {"legs": [picks[3], picks[4], picks[5]]},
            ]
            scorecard.archive(root / "soccer_history.jsonl", "2026-12-19T12:00:00+00:00",
                              evs, picks, tickets)
            (root / "soccer_scores.json").write_text(json.dumps({"1": 3, "2": 4, "3": 3, "4": 3}))
            with patch.object(scorecard, "scoreboard", return_value=[]):
                scorecard.update(root, datetime(2026, 12, 20, tzinfo=timezone.utc))
            report = (root / "SOCCER_PERFORMANCE.md").read_text()
            self.assertIn("| Published parlays | 1-0-0 | 100.0% | 1 | +1.25 | +125.0% |", report)

    def test_completed_score_is_fetched_and_cached(self):
        response = Mock()
        response.json.return_value = {"events": [espn()]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scorecard.archive(root / "soccer_history.jsonl", "2026-12-19T12:00:00+00:00",
                              [event("1")], [pick("1")], [])
            with patch.object(scorecard.requests, "get", return_value=response) as get:
                scorecard.update(root, datetime(2026, 12, 20, tzinfo=timezone.utc))
            self.assertIn("/soccer/eng.1/scoreboard", get.call_args.args[0])
            self.assertEqual(get.call_count, 3)
            self.assertEqual(get.call_args.kwargs["params"]["dates"], "20261220")
            self.assertEqual(json.loads((root / "soccer_scores.json").read_text()), {"1": 3})
            # setUp rejects any network call: settled scores survive later outages.
            scorecard.update(root, datetime(2026, 12, 21, tzinfo=timezone.utc))
            self.assertIn("| Straight picks | 1-0-0 | 100.0% | 0 | +0.50 | +50.0% |",
                          (root / "SOCCER_PERFORMANCE.md").read_text())


if __name__ == "__main__":
    unittest.main()
