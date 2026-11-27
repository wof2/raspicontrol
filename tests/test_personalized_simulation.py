import contextlib
import ctypes
import io
import json
import os
import random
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
        for feature in ("distance", "pause"):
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
             mock.patch.object(module, "load_profile", return_value=self.profile) as load, \
             mock.patch.object(module.SimulationLimits, "from_config", return_value=limits), \
             mock.patch.object(module, "MouseSim", return_value=sim), \
             mock.patch.object(module, "PersonalizedSimulation", return_value=generator), \
             mock.patch.object(module.signal, "signal"), \
             contextlib.redirect_stdout(io.StringIO()):
            module.main()
        load.assert_called_once_with(os.path.join(os.path.dirname(module.CONFIG_PATH), "profile.json"))
        limits.start.assert_called_once()
        sim.check_running.assert_called_once()
        sim.connect_dbus.assert_called_once()
        generator.step.assert_called_once()
        sim._save_daily_stats.assert_called_once()
        limits.close.assert_called_once()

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
