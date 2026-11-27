import contextlib
import copy
import ctypes
import io
import json
import os
import random
import statistics
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

from mouse.personalized import PersonalizedSimulation
from profiling import behavior_profile as behavior
from profiling import profile_tool
from profiling import windows_mouse_recorder


HEADER = {"type": "header", "version": 1, "time_unit": "seconds", "motion_unit": "raw_counts"}


def fixture_events(variant=0):
    events = []
    for i in range(60):
        t = i * 0.8
        events.extend([
            {"type": "mouse", "t": t, "dx": 2 + i % 4, "dy": 1 + variant,
             "buttons": 0, "wheel": 0},
            {"type": "mouse", "t": t + 0.02, "dx": 3 + i % 3, "dy": -1,
             "buttons": 0, "wheel": 0},
        ])
        if i % 3 == 0:
            events.extend([
                {"type": "mouse", "t": t + 0.04, "dx": 0, "dy": 0,
                 "buttons": 1, "wheel": 0},
                {"type": "mouse", "t": t + 0.1, "dx": 0, "dy": 0,
                 "buttons": 2, "wheel": 0},
            ])
        if i % 4 == 0:
            events.append({"type": "mouse", "t": t + 0.12, "dx": 0, "dy": 0,
                           "buttons": 0x400, "wheel": -120})
    return events


def write_session(path, events):
    with open(path, "w", encoding="utf-8") as file:
        for item in [HEADER] + events:
            file.write(json.dumps(item) + "\n")


class FakeSimulation:
    def __init__(self):
        self.x, self.y = 5, 5
        self.rect_left = self.rect_top = 0
        self.rect_right = self.rect_bottom = 10
        self.stats_moves = self.stats_clicks = self.stats_scrolls = 0
        self.reports = []
        self.elapsed = 0

    def _clamp(self, x, y):
        return (max(self.rect_left, min(self.rect_right, x)),
                max(self.rect_top, min(self.rect_bottom, y)))

    def send_mouse(self, buttons, dx, dy, wheel, release=False):
        self.reports.append((buttons, dx, dy, wheel, release))
        return True

    def wait(self, seconds):
        self.elapsed += seconds

    def log_stats(self):
        pass

    def check_running(self):
        pass


class BehaviorProfileTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.train = os.path.join(self.temp.name, "train.jsonl")
        self.holdout = os.path.join(self.temp.name, "holdout.jsonl")
        write_session(self.train, fixture_events())
        write_session(self.holdout, fixture_events(variant=1))
        self.profile = behavior.build_profile([behavior.read_session(self.train)])

    def test_profile_counts_and_never_contains_raw_trajectory(self):
        self.assertEqual(self.profile["sample_counts"]["movements"], 60)
        self.assertEqual(self.profile["action_counts"], {"move": 60, "click": 20, "scroll": 15})
        self.assertNotIn("events", self.profile)
        self.assertEqual(len(self.profile["movement"]["distance"]), 11)
        self.assertEqual(self.profile["movement"]["distance"], sorted(self.profile["movement"]["distance"]))
        self.assertEqual(self.profile["version"], 2)
        self.assertEqual(self.profile["sample_counts"]["templates"], 60)
        self.assertEqual(self.profile["templates"][0]["points"][0], [0, 0])

    def test_invalid_and_insufficient_recordings_fail(self):
        with self.assertRaisesRegex(ValueError, "insufficient"):
            behavior.build_profile([fixture_events()[:3]])
        bad = os.path.join(self.temp.name, "bad.jsonl")
        write_session(bad, [dict(fixture_events()[0], t=-1)])
        with self.assertRaisesRegex(ValueError, "out-of-order"):
            list(behavior.read_session(bad))
        with open(bad, "w", encoding="utf-8") as file:
            file.write("")
        with self.assertRaisesRegex(ValueError, "empty recording"):
            list(behavior.read_session(bad))

    def test_profile_validation_rejects_bad_versions_and_inconsistent_actions(self):
        with self.assertRaisesRegex(ValueError, "unsupported"):
            behavior.validate_profile(dict(self.profile, version=999))
        counts = dict(self.profile["action_counts"], click=0)
        with self.assertRaisesRegex(ValueError, "counts"):
            behavior.validate_profile(dict(self.profile, action_counts=counts))
        movement = dict(self.profile["movement"], interval=[float("nan")] * 11)
        with self.assertRaisesRegex(ValueError, "interval"):
            behavior.validate_profile(dict(self.profile, movement=movement))

    def test_fit_and_compare_use_distinct_sessions_and_valid_json(self):
        output = os.path.join(self.temp.name, "profile.json")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(profile_tool.main(["fit", "--output", output, self.train]), 0)
        with open(output, encoding="utf-8") as file:
            self.assertEqual(json.load(file), self.profile)
        report = io.StringIO()
        with contextlib.redirect_stdout(report):
            result = profile_tool.main(["compare", "--train", self.train, "--holdout", self.holdout,
                                        "--duration", "30"])
        self.assertEqual(result, 0)
        report = json.loads(report.getvalue())
        self.assertEqual(report["holdout_sessions"], 1)
        for name in ("legacy", "personalized"):
            self.assertIn("features", report[name])
            self.assertGreater(sum(report[name]["simulated_actions"].values()), 0)
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            self.assertEqual(profile_tool.main(
                ["compare", "--train", self.train, "--holdout", self.train]), 1)
        self.assertIn("same recording", errors.getvalue())

    def test_synthetic_holdout_is_closer_than_legacy_for_core_features(self):
        baseline = profile_tool._summary([fixture_events(variant=1)])
        reports = {}
        for algorithm in ("legacy", "personalized"):
            events = profile_tool.simulate(self.profile, algorithm, 300, 1234, 600, 300)
            reports[algorithm] = profile_tool._comparison(baseline, profile_tool._summary([events]))
        for feature in ("distance",):
            self.assertLess(
                reports["personalized"]["features"][feature]["normalized_quantile_distance"],
                reports["legacy"]["features"][feature]["normalized_quantile_distance"])
        self.assertLess(reports["personalized"]["action_total_variation"],
                        reports["legacy"]["action_total_variation"])

    def test_multiple_holdout_sessions_report_real_variability(self):
        second = os.path.join(self.temp.name, "holdout-2.jsonl")
        write_session(second, fixture_events(variant=2))
        report = io.StringIO()
        with contextlib.redirect_stdout(report):
            result = profile_tool.main(["compare", "--train", self.train, "--holdout",
                                        self.holdout, second, "--duration", "30"])
        self.assertEqual(result, 0)
        self.assertEqual(len(json.loads(report.getvalue())["real_session_variability"]), 2)

    def test_no_training_data_when_only_header(self):
        with self.assertRaisesRegex(ValueError, "insufficient"):
            behavior.build_profile([[]])

    def test_existing_profile_is_not_overwritten(self):
        path = os.path.join(self.temp.name, "profile.json")
        behavior.write_profile(self.profile, path)
        with self.assertRaises(FileExistsError):
            behavior.write_profile(self.profile, path)

    def test_profile_excludes_full_span_not_just_net_displacement(self):
        events = fixture_events()
        events.extend([
            {"type": "mouse", "t": 49, "dx": 601, "dy": 0, "buttons": 0, "wheel": 0},
            {"type": "mouse", "t": 49.01, "dx": -300, "dy": 0, "buttons": 0, "wheel": 0},
        ])
        profile = behavior.build_profile([events], area_width=600, area_height=300)
        self.assertEqual(profile["sample_counts"]["movements"], 60)
        self.assertEqual(profile["sample_counts"]["excluded_oversized_movements"], 1)
        self.assertEqual(profile["area"], {"width": 600, "height": 300})
        self.assertEqual(profile["movement"], self.profile["movement"])
        self.assertEqual(profile["templates"], self.profile["templates"])

    def test_statistical_profile_requires_refitting(self):
        profile = dict(self.profile, version=1)
        with self.assertRaisesRegex(ValueError, "no longer supported; refit"):
            behavior.validate_profile(profile)

    def test_template_validation_rejects_bad_shapes_and_counts(self):
        for change in ("missing", "origin", "bounds", "nan", "duration", "count"):
            profile = copy.deepcopy(self.profile)
            if change == "missing":
                del profile["templates"]
            elif change == "origin":
                profile["templates"][0]["points"][0] = [1, 0]
            elif change == "bounds":
                profile["templates"][0]["points"][-1] = [601, 0]
            elif change == "nan":
                profile["templates"][0]["points"][-1] = [float("nan"), 0]
            elif change == "duration":
                profile["templates"][0]["duration"] = 0
            else:
                profile["sample_counts"]["templates"] += 1
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "template"):
                behavior.validate_profile(profile)

    def test_template_library_has_a_deterministic_size_cap(self):
        events = [{"type": "mouse", "t": i * 0.3, "dx": i % 7 + 1, "dy": 1,
                   "buttons": 0, "wheel": 0} for i in range(1010)]
        profile = behavior.build_profile([events])
        self.assertEqual(profile["sample_counts"]["template_eligible"], 1010)
        self.assertEqual(len(profile["templates"]), behavior.MAX_TEMPLATES)
        self.assertEqual(profile["templates"], behavior.build_profile([events])["templates"])

    def test_long_trajectory_is_counted_but_not_stored_as_a_template(self):
        events = fixture_events()
        events.extend({"type": "mouse", "t": 49 + i * 0.12, "dx": 1, "dy": 0,
                       "buttons": 0, "wheel": 0} for i in range(90))
        profile = behavior.build_profile([events])
        self.assertEqual(profile["sample_counts"]["movements"], 61)
        self.assertEqual(profile["sample_counts"]["template_too_long"], 1)
        self.assertEqual(profile["sample_counts"]["templates"], 60)

    def test_template_preserves_curve_and_replays_its_timing(self):
        points = [
            {"t": 0.0, "dx": 5, "dy": 0},
            {"t": 0.01, "dx": 4, "dy": 3},
            {"t": 0.02, "dx": 3, "dy": -2},
            {"t": 0.03, "dx": -1, "dy": 2},
            {"t": 0.04, "dx": 4, "dy": 0},
        ]
        template = behavior._movement_template(points)
        self.assertTrue(any(point[1] > 1 for point in template["points"][1:-1]))
        sim = FakeSimulation()
        sim.rect_right = sim.rect_bottom = 100
        generator = PersonalizedSimulation(sim, self.profile, 1, random.Random(1))
        candidate = generator._template_candidate(template, False)
        generator._replay_template(candidate)
        self.assertAlmostEqual(sim.elapsed, template["duration"])
        self.assertEqual((sim.x, sim.y), (20, 8))
        recorded = []
        x = y = 5
        for _, dx, dy, _, _ in sim.reports:
            x += dx
            y += dy
            recorded.append((x, y))
        self.assertTrue(any(y > 6 for _, y in recorded[:-1]))
        self.assertEqual(recorded[-1], (candidate[-1][1], candidate[-1][2]))

    def test_template_variation_is_smooth_bounded_and_not_identical(self):
        sim = FakeSimulation()
        sim.x = sim.y = 250
        sim.rect_right = sim.rect_bottom = 500
        template = {"duration": 0.3,
                    "points": [[0, 0], [40, 20], [100, 15], [150, 35], [200, 0]]}
        generator = PersonalizedSimulation(sim, self.profile, 1, random.Random(4))
        candidates = [generator._template_candidate(template, True) for _ in range(20)]
        self.assertTrue(all(candidate is not None for candidate in candidates))
        self.assertGreater(len({tuple(candidate) for candidate in candidates}), 1)
        for candidate in candidates:
            self.assertGreaterEqual(candidate[-1][0], 0.27)
            self.assertLessEqual(candidate[-1][0], 0.33)
            self.assertTrue(all(0 <= x <= 500 and 0 <= y <= 500 for _, x, y in candidate))
            self.assertTrue(all(a[0] < b[0] for a, b in zip(candidate, candidate[1:])))

    def test_varied_replay_keeps_a_multiturn_recorded_curve(self):
        sim = FakeSimulation()
        sim.x = sim.y = 250
        sim.rect_right = sim.rect_bottom = 500
        template = {"duration": 0.3,
                    "points": [[0, 0], [20, 12], [50, -8], [80, 12], [100, 0]]}
        profile = dict(self.profile, templates=[template])
        generator = PersonalizedSimulation(sim, profile, 1, random.Random(12))
        generator._move()
        positions = []
        x = y = 250
        for _, dx, dy, _, _ in sim.reports:
            x += dx
            y += dy
            positions.append((x, y))
        self.assertGreater(max(y for _, y in positions), 255)
        self.assertLess(min(y for _, y in positions), 245)
        self.assertEqual(sim.stats_moves, 1)

    def test_full_path_must_fit_even_when_endpoint_would_fit(self):
        sim = FakeSimulation()
        sim.x = 7
        template = {"duration": 0.1, "points": [[0, 0], [5, 0], [0, 3], [-3, 0]]}
        generator = PersonalizedSimulation(sim, self.profile, 1, random.Random(1))
        self.assertIsNone(generator._template_candidate(template, False))
        self.assertEqual((sim.x, sim.y), (7, 5))

    def test_reflection_preserves_entire_template_path_and_timing(self):
        sim = FakeSimulation()
        template = {"duration": 0.1, "points": [[0, 0], [-2, 1], [-3, 2]]}
        generator = PersonalizedSimulation(sim, self.profile, 1, random.Random(1))
        original = generator._template_candidate(template, False)
        reflected = generator._template_candidate(template, False, (1, -1))
        self.assertEqual(reflected, [(t, 2 * sim.x - x, 2 * sim.y - y)
                                     for t, x, y in original])

    def test_template_selects_fitting_path_toward_center_near_edge(self):
        sim = FakeSimulation()
        sim.x = 8
        profile = dict(self.profile, templates=[
            {"duration": 0.01, "points": [[0, 0], [-4, 0]]}
        ])
        generator = PersonalizedSimulation(sim, profile, 1, random.Random(1))
        generator._move()
        self.assertEqual((sim.x, sim.y), (4, 5))
        self.assertEqual(generator.no_fitting_template_count, 0)

    def test_near_edge_selects_closest_fitting_endpoint(self):
        for start, direction in (((9, 5), (-4, 0)), ((1, 5), (4, 0)),
                                 ((5, 9), (0, -4)), ((5, 1), (0, 4))):
            with self.subTest(start=start):
                sim = FakeSimulation()
                sim.x, sim.y = start
                dx, dy = direction
                profile = dict(self.profile, templates=[
                    {"duration": 0.01, "points": [[0, 0], [dx / 4, dy / 4]]},
                    {"duration": 0.01, "points": [[0, 0], [-dx, -dy]]},
                ])
                generator = PersonalizedSimulation(sim, profile, 1, random.Random(4))
                generator._move()
                self.assertEqual((sim.x, sim.y), (5, 5))
                self.assertEqual(generator.recent_templates[-1], 1)

    def test_outside_position_selects_nearest_recovering_template(self):
        for start, direction in (((-3, 5), 1), ((13, 5), -1)):
            with self.subTest(start=start):
                sim = FakeSimulation()
                sim.x, sim.y = start
                profile = dict(self.profile, templates=[
                    {"duration": 0.01, "points": [[0, 0], [2, 0]]},
                    {"duration": 0.01, "points": [[0, 0], [-7, 0]]},
                ])
                generator = PersonalizedSimulation(sim, profile, 1, random.Random(3))
                generator._move()
                self.assertEqual((sim.x, sim.y), (start[0] + direction * 7, 5))
                self.assertEqual(generator.recent_templates[-1], 1)
                self.assertEqual(generator.recovery_fallback_count, 0)

    def test_outside_corner_selects_reflected_path_toward_window(self):
        sim = FakeSimulation()
        sim.x = sim.y = -3
        profile = dict(self.profile, templates=[
            {"duration": 0.01, "points": [[0, 0], [-7, -7]]}
        ])
        generator = PersonalizedSimulation(sim, profile, 1, random.Random(3))
        generator._move()
        self.assertEqual((sim.x, sim.y), (4, 4))
        self.assertEqual(generator.recovery_fallback_count, 0)

    def test_recovery_paths_must_not_move_farther_outside_or_exit_after_entry(self):
        sim = FakeSimulation()
        sim.x = -2
        generator = PersonalizedSimulation(sim, self.profile, 1, random.Random(1))
        away = {"duration": 0.1, "points": [[0, 0], [-1, 0], [3, 0]]}
        reexit = {"duration": 0.1, "points": [[0, 0], [4, 0], [1, 0]]}
        self.assertIsNone(generator._template_candidate(away, False, allow_recovery=True))
        self.assertIsNone(generator._template_candidate(reexit, False, allow_recovery=True))

    def test_recovery_rejects_reentry_and_exit_between_template_points(self):
        sim = FakeSimulation()
        sim.x, sim.y = -2, -50
        sim.rect_right = sim.rect_bottom = 100
        template = {"duration": 0.1, "points": [[0, 0], [0, 150], [102, 0]]}
        generator = PersonalizedSimulation(sim, self.profile, 1, random.Random(1))
        self.assertIsNone(generator._template_candidate(template, False, allow_recovery=True))

    def test_outside_forces_safe_recovery_when_no_template_can_help(self):
        sim = FakeSimulation()
        sim.x = -300
        profile = dict(self.profile, templates=[
            {"duration": 0.01, "points": [[0, 0], [0, 2]]}
        ])
        generator = PersonalizedSimulation(sim, profile, 1, random.Random(2),
                                            pause_mean=1, pause_stddev=0)
        generator._weighted = mock.Mock(side_effect=AssertionError("must recover before other actions"))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            while generator._outside(sim.x, sim.y):
                old_x = sim.x
                generator.step()
                self.assertGreater(sim.x, old_x)
                self.assertTrue(all(not buttons and abs(dx) <= 127 and abs(dy) <= 127
                                    for buttons, dx, dy, _, _ in sim.reports))
        self.assertEqual((sim.x, sim.y), (5, 5))
        self.assertEqual(generator.recovery_fallback_count, 3)
        self.assertEqual(output.getvalue().count("sending a corrective movement"), 1)
        generator._weighted.assert_not_called()

    def test_balance_points_inward_at_each_edge(self):
        sim = FakeSimulation()
        generator = PersonalizedSimulation(sim, self.profile, 1, random.Random(1))
        sim.x = sim.y = 0
        self.assertEqual(generator._balanced_directions(), (1, 1))
        sim.x = sim.y = 10
        self.assertEqual(generator._balanced_directions(), (-1, -1))

    def test_one_sided_profiles_remain_balanced_in_both_axes(self):
        events = [dict(event, dx=-abs(event["dx"]),
                       dy=-abs(event["dy"])) for event in fixture_events(2)]
        profile = behavior.build_profile([events])
        sim = FakeSimulation()
        sim.x = sim.y = 50
        sim.rect_right = sim.rect_bottom = 100
        generator = PersonalizedSimulation(sim, profile, 1, random.Random(14))
        positions = []
        deltas = []
        for _ in range(1000):
            previous = sim.x, sim.y
            generator._move()
            positions.append((sim.x, sim.y))
            deltas.append((sim.x - previous[0], sim.y - previous[1]))
            self.assertTrue(0 <= sim.x <= 100 and 0 <= sim.y <= 100)
        for axis in (0, 1):
            values = [position[axis] for position in positions[100:]]
            self.assertLess(abs(sum(values) / len(values) - 50), 10)
            self.assertTrue(any(delta[axis] < 0 for delta in deltas))
            self.assertTrue(any(delta[axis] > 0 for delta in deltas))

    def test_templates_avoid_recent_choices_when_alternatives_fit(self):
        sim = FakeSimulation()
        profile = dict(self.profile, templates=[
            {"duration": 0.01, "points": [[0, 0], [dx, dy]]}
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1))
        ])
        generator = PersonalizedSimulation(sim, profile, 1, random.Random(5))
        for _ in range(4):
            sim.x = sim.y = 5
            generator._move()
        self.assertEqual(len(set(generator.recent_templates)), 4)

    def test_unfitting_templates_are_reported_without_clipping(self):
        sim = FakeSimulation()
        profile = dict(self.profile, templates=[
            {"duration": 0.01, "points": [[0, 0], [6, 0], [-6, 0]]}
        ])
        generator = PersonalizedSimulation(sim, profile, 1, random.Random(1))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            generator._move()
            generator._move()
        self.assertEqual(output.getvalue().count("No recorded movement"), 1)
        self.assertEqual(generator.no_fitting_template_count, 2)
        self.assertEqual((sim.x, sim.y), (5, 5))
        self.assertEqual(sim.reports, [])
        self.assertAlmostEqual(sim.elapsed, 0.1)

    def test_template_selection_checks_for_interruption(self):
        sim = FakeSimulation()
        sim.check_running = mock.Mock(side_effect=RuntimeError("stopped"))
        generator = PersonalizedSimulation(sim, self.profile, 1, random.Random(1))
        with self.assertRaisesRegex(RuntimeError, "stopped"):
            generator._move()
        self.assertEqual(sim.reports, [])

    def test_template_replay_splits_large_hid_deltas(self):
        sim = FakeSimulation()
        sim.rect_right = 500
        generator = PersonalizedSimulation(sim, self.profile, 1, random.Random(1))
        generator._replay_template([(0, 5, 5), (0.3, 305, 5)])
        self.assertEqual((sim.x, sim.y), (305, 5))
        self.assertAlmostEqual(sim.elapsed, 0.3)
        self.assertTrue(all(abs(dx) <= 127 and abs(dy) <= 127
                            for _, dx, dy, _, _ in sim.reports))

    def test_template_replay_tracks_only_successful_split_reports(self):
        sim = FakeSimulation()
        sim.send_mouse = mock.Mock(side_effect=[True, False])
        generator = PersonalizedSimulation(sim, self.profile, 1, random.Random(1))
        with self.assertRaisesRegex(RuntimeError, "not sent"):
            generator._replay_template([(0, 5, 5), (0.3, 305, 5)])
        self.assertEqual((sim.x, sim.y), (105, 5))

    def test_compare_reports_template_diagnostics_without_corrupting_json(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = profile_tool.main(["compare", "--train", self.train, "--holdout",
                                        self.holdout, "--duration", "120",
                                        "--area-width", "40", "--area-height", "40"])
        self.assertEqual(result, 0)
        report = json.loads(output.getvalue())
        self.assertNotIn("statistical", report)
        self.assertGreaterEqual(report["personalized"]["simulation_diagnostics"]
                                ["no_fitting_template_moves"], 0)

    def test_personalized_pauses_follow_configured_normal_distribution(self):
        sim = FakeSimulation()
        sim.wait = mock.Mock()
        generator = PersonalizedSimulation(sim, self.profile, 1, random.Random(9),
                                            pause_mean=5, pause_stddev=1)
        generator._move = mock.Mock()
        generator._click = mock.Mock()
        generator._scroll = mock.Mock()
        for _ in range(10000):
            generator.step()
        pauses = [call.args[0] for call in sim.wait.call_args_list]
        self.assertEqual(len(pauses), 10000)
        self.assertTrue(all(pause >= 0 for pause in pauses))
        self.assertAlmostEqual(statistics.mean(pauses), 5, delta=0.04)
        self.assertAlmostEqual(statistics.pstdev(pauses), 1, delta=0.04)
        self.assertEqual(sum(method.call_count for method in
                             (generator._move, generator._click, generator._scroll)), len(pauses))

    def test_negative_pause_samples_are_resampled(self):
        sim = FakeSimulation()
        sim.wait = mock.Mock()
        rng = mock.Mock()
        rng.choices.return_value = ["move"]
        rng.normalvariate.side_effect = [-2, 1.5]
        generator = PersonalizedSimulation(sim, self.profile, 1, rng, pause_mean=5, pause_stddev=2)
        generator._move = mock.Mock()
        generator.step()
        sim.wait.assert_called_once_with(1.5)
        self.assertEqual(rng.normalvariate.call_count, 2)

    def test_pause_configuration_validation_and_fixed_pause(self):
        for mean, stddev in ((0, 1), (-1, 1), (float("nan"), 1), (86401, 1),
                             (1, -1), (1, float("inf")), (1, 86401)):
            with self.subTest(mean=mean, stddev=stddev), self.assertRaisesRegex(ValueError, "pause"):
                PersonalizedSimulation(FakeSimulation(), self.profile, 1,
                                       pause_mean=mean, pause_stddev=stddev)
        sim = FakeSimulation()
        sim.wait = mock.Mock()
        generator = PersonalizedSimulation(sim, self.profile, 1, random.Random(2),
                                            pause_mean=3, pause_stddev=0)
        generator._move = mock.Mock()
        generator._click = mock.Mock()
        generator._scroll = mock.Mock()
        generator.step()
        sim.wait.assert_called_once_with(3)

    def test_interrupted_rest_does_not_send_an_action(self):
        sim = FakeSimulation()
        sim.wait = mock.Mock(side_effect=RuntimeError("stopped"))
        generator = PersonalizedSimulation(sim, self.profile, 1, random.Random(2))
        generator._move = mock.Mock()
        generator._click = mock.Mock()
        generator._scroll = mock.Mock()
        with self.assertRaisesRegex(RuntimeError, "stopped"):
            generator.step()
        generator._move.assert_not_called()
        generator._click.assert_not_called()
        generator._scroll.assert_not_called()

    def test_comparison_uses_configured_pause_parameters(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = profile_tool.main(["compare", "--train", self.train, "--holdout",
                                        self.holdout, "--duration", "30",
                                        "--pause-mean-seconds", "7",
                                        "--pause-stddev-seconds", "0"])
        self.assertEqual(result, 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["pause_mean_seconds"], 7)
        self.assertEqual(report["pause_stddev_seconds"], 0)
        self.assertEqual(set(report) & {"legacy", "personalized", "statistical"},
                         {"legacy", "personalized"})
        self.assertGreaterEqual(
            report["personalized"]["features"]["pause"]["simulated_q10_q50_q90"][1], 7)

    def test_comparison_rejects_unknown_algorithm(self):
        with self.assertRaisesRegex(ValueError, "algorithm"):
            profile_tool.simulate(self.profile, "statistical", 30, 1, 600, 300)

    def test_oversized_filter_can_make_data_insufficient(self):
        with self.assertRaisesRegex(ValueError, "after excluding"):
            behavior.build_profile([fixture_events()], area_width=2, area_height=2)

    def test_personalized_reports_respect_virtual_bounds(self):
        sim = FakeSimulation()
        generator = PersonalizedSimulation(sim, self.profile, 1, random.Random(42))
        position = [sim.x, sim.y]
        for _ in range(100):
            before = len(sim.reports)
            generator._move()
            for _, dx, dy, _, _ in sim.reports[before:]:
                self.assertLessEqual(abs(dx), 127)
                self.assertLessEqual(abs(dy), 127)
                position[0] += dx
                position[1] += dy
                self.assertTrue(0 <= position[0] <= 10)
                self.assertTrue(0 <= position[1] <= 10)
            self.assertEqual(tuple(position), (sim.x, sim.y))

    def test_legacy_reports_respect_virtual_bounds_even_with_large_jitter(self):
        module = profile_tool._legacy_module()
        sim = FakeSimulation()
        sim._edge_ratio = lambda: 0
        start = (sim.x, sim.y)
        with mock.patch.object(module.random, "gauss", return_value=100), \
             mock.patch.object(module.random, "uniform", return_value=4):
            module.MouseSim.move_to(sim, 10, 10)
        position = list(start)
        for _, dx, dy, _, _ in sim.reports:
            position[0] += dx
            position[1] += dy
            self.assertTrue(0 <= position[0] <= 10)
            self.assertTrue(0 <= position[1] <= 10)
        self.assertEqual(tuple(position), (sim.x, sim.y))

    def test_legacy_tracks_successful_reports_when_interrupted(self):
        module = profile_tool._legacy_module()
        sim = FakeSimulation()
        sim._edge_ratio = lambda: 0
        sim.wait = mock.Mock(side_effect=RuntimeError("interrupted"))
        with mock.patch.object(module.random, "gauss", return_value=1):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                module.MouseSim.move_to(sim, 10, 10)
        self.assertEqual((sim.x, sim.y), (5 + sim.reports[0][1], 5 + sim.reports[0][2]))

    def test_legacy_does_not_count_a_failed_report_as_movement(self):
        module = profile_tool._legacy_module()
        sim = FakeSimulation()
        sim._edge_ratio = lambda: 0
        sim.send_mouse = mock.Mock(return_value=False)
        with mock.patch.object(module.random, "gauss", return_value=1):
            module.MouseSim.move_to(sim, 10, 10)
        self.assertEqual((sim.x, sim.y), (5, 5))

    def test_click_releases_button_on_interruption(self):
        sim = FakeSimulation()
        generator = PersonalizedSimulation(sim, self.profile, 2, random.Random(1))

        def stop(_):
            raise RuntimeError("interrupted")

        sim.wait = stop
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            generator._click()
        self.assertEqual(sim.reports[0][0], 2)
        self.assertEqual(sim.reports[-1], (0, 0, 0, 0, True))

    def test_click_releases_button_when_press_fails(self):
        sim = FakeSimulation()
        generator = PersonalizedSimulation(sim, self.profile, 1, random.Random(1))
        reports = []

        def send(button, dx, dy, wheel, release=False):
            reports.append((button, release))
            return release

        sim.send_mouse = send
        with self.assertRaisesRegex(RuntimeError, "not sent"):
            generator._click()
        self.assertEqual(reports, [(1, False), (0, True)])

    def test_personalized_selection_requires_a_profile_before_starting(self):
        module = profile_tool._legacy_module()
        with mock.patch.object(module, "ALGORITHM", "personalized"), \
             mock.patch.object(module, "PROFILE_PATH", ""), \
             mock.patch.object(module.SimulationLimits, "from_config") as limits:
            with self.assertRaisesRegex(ValueError, "profile_path"):
                module.main()
            limits.assert_not_called()

    def test_personalized_selection_rejects_mismatched_area(self):
        module = profile_tool._legacy_module()
        profile = dict(self.profile, area={"width": 200, "height": 200})
        with mock.patch.object(module, "ALGORITHM", "personalized"), \
             mock.patch.object(module, "PROFILE_PATH", "profile.json"), \
             mock.patch.object(module, "load_profile", return_value=profile), \
             mock.patch.object(module.SimulationLimits, "from_config") as limits:
            with self.assertRaisesRegex(ValueError, "profile area does not match"):
                module.main()
            limits.assert_not_called()

    def test_personalized_selection_uses_limits_and_closes_them(self):
        module = profile_tool._legacy_module()
        limits = mock.Mock()
        sim = mock.Mock()
        sim.running = True
        generator = mock.Mock()
        generator.step.side_effect = module.SimulationStopped()
        with mock.patch.object(module, "ALGORITHM", "personalized"), \
             mock.patch.object(module, "PROFILE_PATH", "profile.json"), \
             mock.patch.object(module.config, "getfloat", side_effect=[7, 0.5]), \
             mock.patch.object(module, "load_profile", return_value=self.profile) as load, \
             mock.patch.object(module.SimulationLimits, "from_config", return_value=limits), \
             mock.patch.object(module, "MouseSim", return_value=sim), \
             mock.patch.object(module, "PersonalizedSimulation", return_value=generator) as factory, \
             mock.patch.object(module.signal, "signal"), \
             contextlib.redirect_stdout(io.StringIO()) as output:
            module.main()
        load.assert_called_once_with(os.path.join(os.path.dirname(module.CONFIG_PATH), "profile.json"))
        limits.start.assert_called_once()
        sim.check_running.assert_called_once()
        sim.connect_dbus.assert_called_once()
        factory.assert_called_once_with(sim, self.profile, module.LEFT_BUTTON,
                                        pause_mean=7, pause_stddev=0.5)
        self.assertIn("move=60, click=20, scroll=15", output.getvalue())
        self.assertIn("move 63.2%, non-move 36.8%", output.getvalue())
        generator.step.assert_called_once()
        sim._save_daily_stats.assert_called_once()
        limits.close.assert_called_once()

    def test_invalid_configured_pause_is_rejected_before_start(self):
        module = profile_tool._legacy_module()
        with mock.patch.object(module, "ALGORITHM", "personalized"), \
             mock.patch.object(module, "PROFILE_PATH", "profile.json"), \
             mock.patch.object(module.config, "getfloat", side_effect=[float("nan"), 2]), \
             mock.patch.object(module.SimulationLimits, "from_config") as limits:
            with self.assertRaisesRegex(ValueError, "pause_mean_seconds"):
                module.main()
            limits.assert_not_called()

    def test_invalid_algorithm_is_not_silently_accepted(self):
        module = profile_tool._legacy_module()
        with mock.patch.object(module, "ALGORITHM", "unknown"), \
             self.assertRaisesRegex(ValueError, "algorithm"):
            module.main()


class RecorderTest(unittest.TestCase):
    def test_windows_raw_input_is_recorded_and_stopped(self):
        class FakeFunction:
            def __init__(self, function):
                self.function = function

            def __call__(self, *args):
                return self.function(*args)

        class FakeLibrary:
            pass

        delivered = threading.Event()
        stopped = threading.Event()
        callback = []
        messages = [1]
        user32 = FakeLibrary()
        kernel32 = FakeLibrary()
        kernel32.GetModuleHandleW = FakeFunction(lambda _: 1)

        def register_class(value):
            callback.append(value._obj.lpfnWndProc)
            return 1

        def get_message(*_):
            if messages:
                return messages.pop()
            stopped.wait(2)
            return 0

        def get_raw_data(_, __, raw, ___, ____):
            value = raw._obj
            value.header.type = 0
            value.mouse.dx = 4
            value.mouse.dy = -2
            value.mouse.buttons.fields.flags = 0x401
            value.mouse.buttons.fields.data = 65536 - 120
            return ctypes.sizeof(value)

        def dispatch(_):
            callback[0](9, 0x00FF, 0, 1)
            delivered.set()
            return 0

        def stop(*_):
            stopped.set()
            return 1

        for name, function in {
            "RegisterClassW": register_class, "CreateWindowExW": lambda *_: 9,
            "DefWindowProcW": lambda *_: 0, "RegisterRawInputDevices": lambda *_: 1,
            "GetRawInputData": get_raw_data, "GetMessageW": get_message,
            "DispatchMessageW": dispatch, "PostMessageW": stop, "PostThreadMessageW": stop,
            "DestroyWindow": lambda *_: 1, "PostQuitMessage": stop,
        }.items():
            setattr(user32, name, FakeFunction(function))
        msvcrt = types.ModuleType("msvcrt")
        msvcrt.kbhit = delivered.is_set
        msvcrt.getwch = lambda: "\r"
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "recording.jsonl")
            with mock.patch.object(sys, "platform", "win32"), \
                 mock.patch.dict(sys.modules, {"msvcrt": msvcrt}), \
                 mock.patch.object(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, create=True), \
                 mock.patch.object(ctypes, "WinDLL",
                                   side_effect=lambda name, **_: user32 if name == "user32"
                                   else kernel32, create=True), \
                 contextlib.redirect_stdout(io.StringIO()):
                windows_mouse_recorder.record_windows(path)
            events = list(behavior.read_session(path))
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0]["dx"], events[0]["dy"], events[0]["buttons"], events[0]["wheel"]),
                         (4, -2, 0x401, -120))


if __name__ == "__main__":
    unittest.main()
