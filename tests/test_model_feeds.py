import math
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from scripts import feeds, model, tactics


def player(pid, role="FWD", status="a", minutes=900, xgi=.5, xga=1.0, **kwargs):
    return {"id": pid, "name": pid, "position": role, "status": status, "minutes": minutes,
            "starts": minutes / 90, "xgi90": xgi, "xga90": xga, **kwargs}


class ModelTests(unittest.TestCase):
    def test_horizon_weights(self):
        self.assertAlmostEqual(model.rate({"home_xg_for": 2, "season_xg_for": 1.8,
                                          "recent_xg_for": 3}, "home", "for"), 2.55)
        self.assertAlmostEqual(model.rate({"season_goals_for": 2, "home_goals_for": 3,
                                          "recent_goals_for": 1}, "home", "for"), 1.9)

    def test_net_attack_doubtful_and_better_replacement(self):
        starter = player("star", status="i", regular_starter=True, xgi=.8)
        backup = player("backup", minutes=180, xgi=.4)
        self.assertAlmostEqual(model.squad_delta({"players": [starter, backup]})["attack"], -.4)
        starter["status"] = "d"
        self.assertAlmostEqual(model.squad_delta({"players": [starter, backup]})["attack"], -.2)
        starter["xgi90"] = .1
        self.assertEqual(model.squad_delta({"players": [starter, backup]})["attack"], .1)
        starter.update(status="i", xgi90=3)
        self.assertEqual(model.squad_delta({"players": [starter, backup]})["attack"], -.45)

    def test_one_to_one_specific_and_youth_replacements(self):
        players = [player("out1", status="i", regular_starter=True, replacement_id="specific", xgi=.5),
                   player("out2", status="s", regular_starter=True, xgi=.5),
                   player("bench", xgi=.3), player("specific", minutes=180, xgi=.45)]
        result = model.squad_delta({"players": players})
        self.assertAlmostEqual(result["attack"], -.25)
        self.assertEqual([d["replacement"] for d in result["details"]], ["specific", "bench"])
        players += [player("youth", minutes=0, xgi=None)]
        result = model.squad_delta({"players": players, "starter_ids": ["youth", "specific"]})
        self.assertEqual(result["details"][1]["replacement"], "youth")
        self.assertIn("POSITION_BASELINE", result["flags"])
        self.assertGreater(result["attack"], -.45)

    def test_other_regular_starter_not_reused_as_backup(self):
        result = model.squad_delta({"players": [
            player("out", status="i", regular_starter=True),
            player("regular", regular_starter=True),
            player("bench", minutes=90, xgi=.3)], "starter_ids": ["regular", "bench"]})
        self.assertEqual(result["details"][0]["replacement"], "bench")

    def test_defender_goalkeeper_and_returning_direction_and_bounds(self):
        starter = player("cb", "CB", status="i", regular_starter=True, xga=1)
        backup = player("reserve", "CB", minutes=90, xga=2)
        squad = {"players": [starter, backup]}
        self.assertEqual(model.squad_delta(squad)["defense"], .25)
        starter.update(status="a", returning=True)
        self.assertEqual(model.squad_delta(squad)["defense"], -.25)
        starter = player("keeper", "GK", status="i", regular_starter=True, save_pct=.8)
        backup = player("reserve", "GK", minutes=90, save_pct=.6, xga=2)
        result = model.squad_delta({"players": [starter, backup]})
        self.assertEqual(result["defense"], .35)

    def test_missing_metrics_neutral_and_flagged(self):
        result = model.squad_delta({"players": [
            player("out", status="i", regular_starter=True, xgi=None),
            player("bench", minutes=0, xgi=None)]})
        self.assertEqual(result["attack"], 0)
        self.assertIn("PLAYER_METRICS_UNAVAILABLE", result["flags"])

    def test_tactical_interaction_high_tempo_and_low_block(self):
        high = {"open_play_chances": 15, "pressing_intensity": 2}
        self.assertGreater(model.matchup(high, high, 2.2, 2.1, 0), 1)
        self.assertLess(model.matchup({}, {"low_block": 1}, .9, .8, -.4),
                        model.matchup({}, {"low_block": 1}, .9, .8, 0))
        self.assertEqual(model.matchup({}, {}, 1.4, 1.4, 0), 1)

    def test_project_applies_own_attack_and_opposing_defense_without_a_blocker(self):
        stats = {f"{period}_xg_{direction}": 1.4
                 for period in ("home", "away", "season", "last10", "recent")
                 for direction in ("for", "against")}
        depleted = {"players": [
            player("out", status="i", regular_starter=True, xgi=.9),
            player("bench", minutes=90, xgi=.3)]}
        injured_defense = {"players": [
            player("cb", "DEF", status="d", regular_starter=True, xga=.8),
            player("back", "DEF", minutes=90, xga=1.6)]}
        result = model.project(stats, stats, depleted, injured_defense)
        self.assertAlmostEqual(result["lambda_home"], 1.4 - .45 + .1)
        self.assertAlmostEqual(result["lambda_away"], 1.4)

    def test_exact_probability_complement_no_grid_tail_loss(self):
        for lh, la in ((1.7, 1.2), (10, 9), (0, 0), (.1, 5)):
            expected = math.exp(-lh-la) * (1 + lh + la + (lh+la)**2 / 2)
            self.assertAlmostEqual(model.under_probability(lh, la), expected, places=14)
            self.assertTrue(0 <= model.under_probability(lh, la, 1.5) <= 1)
        with self.assertRaises(ValueError):
            model.under_probability(float("nan"), 1)

    def test_composite_is_continuous_with_no_price_or_missing_veto(self):
        scores = [model.composite(.75, 8, 80, odds)[0] for odds in (100, -165, -166, -200, -250)]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertLess(scores[1] - scores[2], .5)
        self.assertEqual(model.tier(scores[-1]), "TOP PRIORITY")
        self.assertAlmostEqual(model.composite(None, None, None, None)[0], 50)
        self.assertEqual(model.tier(model.composite(.75, None, 80, None)[0]), "STRONG LEAN")
        for score, expected in ((75, "TOP PRIORITY"), (74.99, "STRONG LEAN"), (65, "STRONG LEAN"),
                                (64.99, "LEAN"), (58, "LEAN"), (57.99, "PASS")):
            self.assertEqual(model.tier(score), expected)

    def test_understat_blend_cache_and_outage(self):
        def match(day, venue, xg, ppda):
            return {"date": f"2026-09-{day:02} 15:00:00", "h_a": venue, "xG": xg, "xGA": 1, "deep": 6,
                    "deep_allowed": 9, "scored": 1, "missed": 1, "ppda": ppda,
                    "ppda_allowed": {"att": 200, "def": 20}}

        history = [match(day, "h" if day % 2 else "a", 2 if day > 2 else 1, {"att": 100, "def": 10})
                   for day in range(1, 8)]
        response = Mock(cookies={})
        response.json.return_value = {"teams": {"1": {"title": "Home", "history": history}}}
        now = datetime.now(timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "understat.json"
            get = Mock(return_value=response)
            stats = tactics.understat_teams(get, "eng.1", 2026, now, path)["home"]
            self.assertIn("/getLeagueData/EPL/2026", get.call_args.args[0])
            self.assertEqual((stats["recent_ppda"], stats["season_oppda"]), (10, 10))
            self.assertAlmostEqual(model.rate(stats, "home", "for"), .55 * 2 + .45 * 1.75)
            offline = Mock(side_effect=requests.Timeout())
            fallback = tactics.understat_teams(offline, "eng.1", 2026, now + timedelta(days=1), path)
            self.assertTrue(fallback["home"]["understat_cache_fallback"])
            self.assertEqual(tactics.understat_teams(offline, "eng.1", 2026, now + timedelta(days=8), path), {})
            self.assertEqual(tactics.understat_teams(offline, "eng.2", 2026, now, path), {})

    def test_tactical_score_rewards_mismatch_and_skips_missing_signals(self):
        attack = {"season_deep_for": 11, "season_deep_against": 11}
        strong = tactics.assess(attack, attack)
        self.assertEqual((strong["score"], strong["signals"], strong["source"]), (100, ["box-entry"], "Understat"))
        self.assertIsNone(tactics.assess({"season_deep_for": 11}, None)["score"])


class FeedTests(unittest.TestCase):
    def setUp(self):
        for target in ("get", "Session"):
            guard = patch.object(requests, target, side_effect=AssertionError("Unexpected network access"))
            guard.start()
            self.addCleanup(guard.stop)

    def test_fpl_keeps_available_and_injured_players_and_all_rates(self):
        response = Mock()
        response.json.return_value = {"teams": [{"id": 1, "name": "Home"}], "elements": [
            {"id": i, "team": 1, "first_name": "Player", "second_name": str(i), "element_type": role,
             "status": availability, "chance_of_playing_next_round": chance, "minutes": 900,
             "expected_goals_per_90": ".2", "expected_assists_per_90": ".3",
             "expected_goal_involvements_per_90": ".5", "expected_goals_conceded_per_90": "1.1",
             "saves": 30, "goals_conceded": 10}
            for i, role, availability, chance in ((1, 1, "a", 100), (2, 4, "i", 0), (3, 3, "d", 50))]}
        get = Mock(return_value=response)
        squad = feeds.fpl_squads(get)["home"]
        self.assertEqual(len(squad["players"]), 3)
        self.assertEqual([p["status"] for p in squad["players"]], ["a", "i", "d"])
        self.assertEqual(squad["players"][0]["save_pct"], .75)
        self.assertEqual(squad["players"][1]["xgi90"], .5)
        self.assertEqual(squad["players"][2]["chance_of_playing_next_round"], 50)
        self.assertEqual(get.call_args.args[0], feeds.FPL)

    def test_espn_roster_and_per90_with_missing_xg_not_fabricated(self):
        teams, roster, stats = Mock(), Mock(), Mock()
        teams.json.return_value = {"sports": [{"leagues": [{"teams": [{"team": {
            "id": "1", "displayName": "Home"}}]}]}]}
        roster.json.return_value = {"athletes": [
            {"id": "12", "displayName": "Forward", "position": {"abbreviation": "F"},
             "injuries": [{"status": "Out"}]},
            {"id": "13", "displayName": "Back", "position": {"abbreviation": "D"},
             "status": {"type": "active"},
             "statistics": [{"name": "minutes", "value": 180}, {"name": "goals", "value": 2}]},
        ]}
        stats.json.return_value = {"stats": [{"name": key, "value": value} for key, value in
                                             (("minutes", 450), ("expectedGoals", 2), ("expectedAssists", 1))]}
        for slug in ("esp.1", "ger.1", "ita.1", "fra.1", "uefa.champions", "por.1"):
            get = Mock(side_effect=[teams, roster, stats])
            squad = feeds.ESPN(get).squads(slug, {"home"})["home"]
            self.assertEqual(squad["players"][0]["status"], "i")
            self.assertAlmostEqual(squad["players"][0]["xgi90"], .6)
            self.assertIsNone(squad["players"][1]["xgi90"])
            self.assertIn("PLAYER_METRICS_UNAVAILABLE", squad["flags"])
            self.assertIn(f"/{slug}/teams/1/roster", get.call_args_list[1].args[0])

    def test_column_stats_use_latest_season_and_preserve_missing_values(self):
        data = {"names": ["minutes", "expectedGoals"], "statistics": [
            {"season": {"year": 2025}, "stats": ["90", "1.0"]},
            {"season": {"year": 2026}, "stats": ["180", "1.5"]}]}
        self.assertEqual(feeds.statistics(data), {"minutes": 180, "expectedGoals": 1.5})
        self.assertIsNone(feeds.number("nan"))
        self.assertIsNone(feeds.player_rates({"saves": 0, "goalsConceded": 0}, 0)["save_pct"])

    def test_feed_failures_explicit_and_no_network(self):
        get = Mock(side_effect=requests.Timeout("offline"))
        self.assertEqual(feeds.fpl_squads(get), {})
        self.assertEqual(feeds.ESPN(get).squads("fra.1", {"home"}), {})
        self.assertEqual(feeds.ESPN(get).fixtures("fra.1", datetime.now(timezone.utc)), [])

    def test_confirmed_espn_lineup_maps_fpl_ids_and_keeps_unlogged_youth(self):
        roster = [{"starter": True, "athlete": {
            "id": str(i + 100), "displayName": f"Player {i}", "position": {"abbreviation": "F"}}}
            for i in range(11)]
        response = Mock()
        response.json.return_value = {"rosters": [{"team": {"displayName": "Home"}, "roster": roster}]}
        squad = {"players": [{"id": f"fpl-{i}", "name": f"Player {i}", "position": "FWD"}
                             for i in range(10)]}
        feeds.ESPN(Mock(return_value=response)).lineup("eng.1", {"id": "match"}, {"home": squad})
        self.assertEqual(squad["starter_ids"][:10], [f"fpl-{i}" for i in range(10)])
        self.assertEqual(len(squad["players"]), 11)
        self.assertEqual(squad["players"][-1]["id"], "110")
        self.assertIsNone(squad["players"][-1]["xgi90"])

    def test_final_match_metrics_cache_avoids_refetch_and_does_not_store_player_boxscores(self):
        response = Mock()
        response.json.return_value = {"boxscore": {"teams": [{"team": {"id": "1"}, "statistics": [
            {"name": "expectedGoals", "displayValue": "1.5"}]}], "players": [{"private": "unused"}]}}
        get = Mock(return_value=response)
        provider = feeds.ESPN(get)
        first = provider.match_stats("eng.1", "12")
        self.assertEqual(first, {"1": {"expectedGoals": 1.5}})
        self.assertEqual(provider.match_stats("eng.1", "12"), first)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(provider.summaries, {})

    def test_returns_detected_only_from_fresh_prior_status(self):
        now = datetime.now(timezone.utc)
        squad = {"team_id": "1", "players": [player("cb", "CB")]}
        old = {"1": {"observed_at": (now - timedelta(days=1)).isoformat(),
                     "players": [player("cb", "CB", status="i")]}}
        feeds.mark_returns({"home": squad}, old, now)
        self.assertTrue(squad["players"][0]["returning"])
        stale = {"team_id": "1", "players": [player("cb", "CB")]}
        old["1"]["observed_at"] = (now - timedelta(days=9)).isoformat()
        feeds.mark_returns({"home": stale}, old, now)
        self.assertNotIn("returning", stale["players"][0])


if __name__ == "__main__":
    unittest.main()
