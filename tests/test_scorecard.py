import csv
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import scorecard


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


class ScorecardTests(unittest.TestCase):
    def setUp(self):
        for target in ("get", "Session"):
            network = patch.object(scorecard.requests, target, side_effect=AssertionError("Unexpected network access"))
            network.start()
            self.addCleanup(network.stop)

    def test_latest_pre_kickoff_snapshot_and_persistent_parlays(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history"
            events = [event("1"), event("2"), event("3")]
            legs = [pick("1"), pick("2", -100), pick("3", 150)]
            ticket = {"legs": legs}
            scorecard.archive(path, "2026-12-19T12:00:00+00:00", events, legs, [ticket])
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
            self.assertEqual(scorecard.grade(pick("1", line="Under 2.5"), {"1": 3}), "loss")
            self.assertEqual(scorecard.grade(pick("1", line="Under 2.5"), {"1": 2}), "win")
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
            self.assertIn("| Published parlays | 1-0-0 | 100.0% | 1 | +1.25 | +125.0% |",
                          (root / "SOCCER_PERFORMANCE.md").read_text())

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
            scorecard.update(root, datetime(2026, 12, 21, tzinfo=timezone.utc))
            self.assertIn("| Straight picks | 1-0-0 | 100.0% | 0 | +0.50 | +50.0% |",
                          (root / "SOCCER_PERFORMANCE.md").read_text())

    def test_seed_play_pass_and_latest_market_dedup_without_fabricated_under_odds(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            events = [{**event("1"), "fd_o25": "FanDuel -200"},
                      {**event("2"), "fd_o25": "FanDuel +120"}]
            scorecard.archive(root / "soccer_history.jsonl", "2026-12-19T12:00:00+00:00",
                              events, [pick("1")], [])
            (root / "soccer_scores.json").write_text(json.dumps({"1": 3, "2": 1}))
            scorecard.append_history(root, [])
            with (root / "history_log.csv").open() as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 2)
            self.assertEqual([row["decision"] for row in rows], ["PLAY", "PASS"])
            self.assertEqual({row["target_line"] for row in rows}, {"Over 2.5"})
            report = "\n".join(scorecard.performance(root))
            self.assertIn("| PLAY | 1-0-0 | 100.0% | 0 | +0.50 | +50.0%", report)
            self.assertIn("| PASS | 0-1-0 | 0.0% | 0 | -1.00 | -100.0%", report)
            changed = {**rows[0], "issued": "2026-12-19T14:00:00+00:00", "decision": "PASS"}
            scorecard.append_history(root, [changed, changed])
            # A post-kickoff snapshot cannot change either bucket.
            scorecard.append_history(root, [{**changed, "issued": "2026-12-19T16:00:00+00:00", "decision": "PLAY"}])
            report = "\n".join(scorecard.performance(root))
            self.assertIn("| PLAY | 0-0-0 | N/A", report)
            self.assertIn("| PASS | 1-1-0 | 50.0% | 0 | -0.50 | -25.0%", report)

    def test_blocked_unpriced_and_pending_are_not_fabricated_settlements(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rows = [{**event(str(i)), **pick(str(i)), "decision": "PASS", "blocked": False,
                     "issued": "2026-12-19T12:00:00+00:00"} for i in range(3)]
            rows[0]["blocked"] = True
            rows[1]["selected_odds"] = None
            scorecard.append_history(root, rows)
            (root / "soccer_scores.json").write_text(json.dumps({"0": 3, "1": 3}))
            self.assertIn("| PASS | 0-0-0 | N/A | 1 | +0.00 | N/A | 1 |",
                          "\n".join(scorecard.performance(root)))

    def test_unsupported_markets_are_neither_logged_nor_counted(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = {**event("1"), **pick("1"), "decision": "PLAY", "blocked": False,
                    "issued": "2026-12-19T12:00:00+00:00"}
            rows = [{**base, "target_line": line, "selected_odds": price}
                    for line, price in (("Over 2.5", -110), ("Over 3.5", 120),
                                        ("Over 2.0", -165), ("Over 2.0", -170),
                                        ("Over 1.5", -110), ("Under 2.5", 100))]
            scorecard.append_history(root, rows)
            with (root / "history_log.csv").open(newline="") as handle:
                saved = list(csv.DictReader(handle))
            self.assertEqual({row["target_line"] for row in saved}, {"Over 2.5", "Over 3.5", "Over 2.0"})
            with (root / "history_log.csv").open("a", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=scorecard.HISTORY_FIELDS, extrasaction="ignore")
                writer.writerows(rows[3:])
            report = "\n".join(scorecard.performance(root))
            self.assertIn("| PLAY | 0-0-0 | N/A | 3 |", report)


if __name__ == "__main__":
    unittest.main()
