import json
import os
import tempfile
import unittest
from datetime import datetime, time, timedelta
from unittest import mock

from simulation_limits import LimitReached, SimulationLimits


class Clock:
    def __init__(self, now):
        self.now = now
        self.elapsed = 0.0

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)
        self.elapsed += seconds


class SimulationLimitsTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = os.path.join(self.directory.name, "limits.json")
        self.clock = Clock(datetime(2026, 11, 27, 8))

    def limits(self, start=time(8), end=time(20), maximum=30):
        limits = SimulationLimits(start, end, maximum, self.path,
                                  lambda: self.clock.now,
                                  lambda: self.clock.elapsed)
        self.addCleanup(limits.close)
        return limits

    def state(self):
        with open(self.path, encoding="utf-8") as file:
            return json.load(file)

    def test_cumulative_budget_survives_restarts_and_stops_at_exact_limit(self):
        first = self.limits()
        first.start()
        self.clock.advance(7)
        first.close()
        self.assertAlmostEqual(self.state()["used_seconds"], 7)

        second = self.limits()
        second.start()
        self.clock.advance(10)
        second.check()
        self.clock.advance(10)
        second.check()
        self.clock.advance(3)
        with self.assertRaisesRegex(LimitReached, "daily"):
            second.check()
        second.close()
        self.assertEqual(self.state()["used_seconds"], 30)
        with self.assertRaisesRegex(LimitReached, "daily"):
            self.limits().start()

    def test_wall_time_cutoff_and_next_window_reset(self):
        self.clock.now = datetime(2026, 11, 27, 19, 59, 59)
        limits = self.limits()
        limits.start()
        self.clock.advance(1)
        with self.assertRaisesRegex(LimitReached, "window"):
            limits.check()
        limits.close()
        with self.assertRaisesRegex(LimitReached, "window"):
            self.limits().start()
        self.clock.now = datetime(2026, 11, 28, 8)
        next_day = self.limits()
        next_day.start()
        self.assertEqual(self.state()["period"], "2026-11-28")

    def test_overnight_window_keeps_budget_across_midnight(self):
        self.clock.now = datetime(2026, 11, 27, 23, 59, 55)
        limits = self.limits(time(20), time(8), 10)
        limits.start()
        self.clock.advance(5)
        limits.check()
        self.assertEqual(self.state()["period"], "2026-11-27")
        self.clock.advance(5)
        with self.assertRaises(LimitReached):
            limits.check()
        limits.close()
        self.clock.now = datetime(2026, 11, 28, 7, 59)
        with self.assertRaisesRegex(LimitReached, "daily"):
            self.limits(time(20), time(8), 10).start()
        self.clock.now = datetime(2026, 11, 28, 8)
        self.assertIsNotNone(self.limits(time(20), time(8)).blocked_reason())
        self.clock.now = datetime(2026, 11, 28, 20)
        self.assertIsNone(self.limits(time(20), time(8)).blocked_reason())

    def test_crash_reservation_and_exclusive_lock(self):
        first = self.limits(maximum=900)
        first.start()
        with self.assertRaisesRegex(RuntimeError, "already running"):
            self.limits(maximum=900).start()
        self.clock.advance(3)
        first.lock_file.close()
        first.lock_file = None
        second = self.limits(maximum=900)
        second.start()
        second.close()
        self.assertEqual(self.state()["used_seconds"], 300)

    def test_delayed_checks_charge_overrun(self):
        limits = self.limits(maximum=900)
        limits.start()
        self.clock.advance(625)
        with mock.patch.object(limits, "_write_state", wraps=limits._write_state) as write:
            limits.check()
            self.assertEqual(write.call_count, 1)
        limits.close()
        self.assertEqual(self.state()["used_seconds"], 625)

    def test_slow_state_write_cannot_grant_extra_time(self):
        limits = self.limits(maximum=600)
        limits.start()
        self.clock.advance(300)
        write_state = limits._write_state

        def slow_write(period, used):
            write_state(period, used)
            self.clock.advance(301)

        with mock.patch.object(limits, "_write_state", side_effect=slow_write):
            with self.assertRaisesRegex(LimitReached, "daily"):
                limits.check()

    def test_limit_checkpoints_are_five_minutes_apart(self):
        limits = self.limits(maximum=900)
        with mock.patch.object(limits, "_write_state", wraps=limits._write_state) as write:
            limits.start()
            self.assertEqual(write.call_count, 1)
            self.clock.advance(299)
            limits.check()
            self.assertEqual(write.call_count, 1)
            self.clock.advance(1)
            limits.check()
            self.assertEqual(write.call_count, 2)
            self.clock.advance(299)
            limits.check()
            self.assertEqual(write.call_count, 2)
            limits.close()
            self.assertEqual(write.call_count, 3)

    def test_corrupt_state_and_clock_rollback_fail_closed(self):
        with open(self.path, "w", encoding="utf-8") as file:
            file.write("{")
        with self.assertRaises(ValueError):
            self.limits().start()
        with open(self.path, "w", encoding="utf-8") as file:
            json.dump({"period": "2026-11-28", "used_seconds": 1}, file)
        with self.assertRaisesRegex(ValueError, "future"):
            self.limits().start()

    def test_configuration_validation(self):
        config_path = os.path.join(self.directory.name, "config.ini")
        for content in (
                "allowed_start_time = 8:00\n",
                "allowed_start_time = 08:00\nallowed_end_time = 08:00\n",
                "max_hours = 0\n",
                "max_hours = NaN\n"):
            with self.subTest(content=content):
                with open(config_path, "w", encoding="utf-8") as file:
                    file.write("[simulation]\n" + content)
                with self.assertRaises(ValueError):
                    SimulationLimits.from_config(config_path, self.path)
        with self.assertRaises(FileNotFoundError):
            SimulationLimits.from_config(os.path.join(self.directory.name, "missing"), self.path)


if __name__ == "__main__":
    unittest.main()
