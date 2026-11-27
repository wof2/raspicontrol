import importlib
import io
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, time, timedelta
from unittest import mock

from simulation_limits import LimitReached, SimulationLimits


class SimulationIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        dbus = types.ModuleType("dbus")
        dbus.__path__ = []
        dbus.exceptions = types.SimpleNamespace(DBusException=type("DBusException", (Exception,), {}))
        mainloop = types.ModuleType("dbus.mainloop")
        mainloop.__path__ = []
        glib = types.ModuleType("dbus.mainloop.glib")
        with mock.patch.dict(sys.modules, {"dbus": dbus, "dbus.mainloop": mainloop,
                                          "dbus.mainloop.glib": glib}):
            cls.simulator = importlib.import_module("mouse.mouse_simulate")

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = datetime(2026, 11, 27, 19, 59, 59, 950000)
        self.elapsed = 0.0
        self.limits = SimulationLimits(time(8), time(20), 3600,
                                       os.path.join(directory.name, "state"),
                                       lambda: self.now, lambda: self.elapsed)
        self.limits.start()
        self.addCleanup(self.limits.close)
        with mock.patch.object(self.simulator, "STATS_FILE",
                               os.path.join(directory.name, "stats")):
            self.sim = self.simulator.MouseSim(self.limits)
        self.sim.iface = mock.Mock()
        self.clock_patch = mock.patch.object(self.simulator.time, "monotonic",
                                             side_effect=lambda: self.elapsed)
        self.sleep_patch = mock.patch.object(self.simulator.time, "sleep", side_effect=self.advance)
        self.clock_patch.start()
        self.sleep_patch.start()
        self.addCleanup(self.clock_patch.stop)
        self.addCleanup(self.sleep_patch.stop)

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)
        self.elapsed += seconds

    def test_click_releases_button_when_cutoff_interrupts_wait(self):
        with self.assertRaises(LimitReached):
            self.sim.click()
        self.assertEqual(self.sim.iface.send_mouse.call_count, 2)
        self.assertEqual(self.sim.iface.send_mouse.call_args_list[0].args[1][0], 1)
        self.assertEqual(self.sim.iface.send_mouse.call_args_list[1].args[1][0], 0)
        with self.assertRaises(LimitReached):
            self.sim.send_mouse(0, 1, 0, 0)
        self.assertEqual(self.sim.iface.send_mouse.call_count, 2)

    def test_long_pause_stops_at_cutoff(self):
        with self.assertRaises(LimitReached):
            self.sim.wait(60)
        self.assertLessEqual(self.elapsed, 0.1)

    def test_shutdown_interrupts_wait(self):
        self.sim.running = False
        with self.assertRaises(self.simulator.SimulationStopped):
            self.sim.wait(60)

    def test_budget_interrupts_dbus_retry(self):
        self.limits.close()
        self.now = datetime(2026, 11, 27, 8)
        self.limits = SimulationLimits(time(8), time(20), 0.25,
                                       self.limits.state_path,
                                       lambda: self.now, lambda: self.elapsed)
        self.limits.start()
        self.addCleanup(self.limits.close)
        self.sim.limits = self.limits
        dbus_error = self.simulator.dbus.exceptions.DBusException
        with mock.patch.object(self.simulator.dbus, "SystemBus",
                               side_effect=dbus_error("unavailable"), create=True):
            with self.assertRaisesRegex(LimitReached, "daily"):
                self.sim.connect_dbus()
        self.assertAlmostEqual(self.elapsed, 0.25)

    def test_main_enforces_limits_and_releases_budget(self):
        with mock.patch.object(self.simulator.SimulationLimits, "from_config",
                               return_value=self.limits), \
             mock.patch.object(self.limits, "start"), \
             mock.patch.object(self.simulator, "MouseSim", return_value=self.sim), \
             mock.patch.object(self.simulator.signal, "signal"), \
             mock.patch.object(self.sim, "run", side_effect=lambda: self.sim.wait(60)), \
             mock.patch.object(self.sim, "_save_daily_stats"):
            self.simulator.main()
        self.assertIsNone(self.limits.lock_file)


class LedPatternTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rpi = types.ModuleType("RPi")
        rpi.__path__ = []
        gpio = types.ModuleType("RPi.GPIO")
        with mock.patch.dict(sys.modules, {"RPi": rpi, "RPi.GPIO": gpio}):
            cls.control = importlib.import_module("gpio_control")

    def test_three_flash_pattern(self):
        for moment, expected in ((0.0, True), (0.1, False), (0.15, False),
                                 (0.2, True), (0.3, False), (0.4, True),
                                 (0.5, False), (1.9, False), (2.0, True)):
            with self.subTest(moment=moment):
                self.assertEqual(self.control.limit_led_on(moment), expected)

    def test_power_led_restores_active_trigger(self):
        with tempfile.TemporaryDirectory() as directory:
            trigger = os.path.join(directory, "trigger")
            brightness = os.path.join(directory, "brightness")
            with open(trigger, "w", encoding="utf-8") as file:
                file.write("none [default-on] heartbeat")
            with open(brightness, "w", encoding="utf-8") as file:
                file.write("255")
            led = self.control.PowerLed(directory)
            led.show(False)
            with open(trigger, encoding="utf-8") as file:
                self.assertEqual(file.read(), "none")
            with open(brightness, encoding="utf-8") as file:
                self.assertEqual(file.read(), "0")
            led.show(True)
            with open(brightness, encoding="utf-8") as file:
                self.assertEqual(file.read(), "1")
            led.restore()
            with open(trigger, encoding="utf-8") as file:
                self.assertEqual(file.read(), "default-on")

    def test_power_led_restores_manual_brightness(self):
        with tempfile.TemporaryDirectory() as directory:
            trigger = os.path.join(directory, "trigger")
            brightness = os.path.join(directory, "brightness")
            with open(trigger, "w", encoding="utf-8") as file:
                file.write("[none] default-on")
            with open(brightness, "w", encoding="utf-8") as file:
                file.write("42")
            led = self.control.PowerLed(directory)
            led.show(False)
            led.restore()
            with open(trigger, encoding="utf-8") as file:
                self.assertEqual(file.read(), "none")
            with open(brightness, encoding="utf-8") as file:
                self.assertEqual(file.read(), "42")

    def test_unavailable_power_led_is_logged_once_per_block(self):
        with tempfile.TemporaryDirectory() as directory, \
             mock.patch("sys.stderr", new_callable=io.StringIO) as errors:
            led = self.control.PowerLed(os.path.join(directory, "missing"))
            led.show(True)
            led.show(False)
            self.assertEqual(errors.getvalue().count("Cannot control power LED"), 1)
            led.restore()
            led.show(True)
            self.assertEqual(errors.getvalue().count("Cannot control power LED"), 2)

    def test_power_led_is_restored_after_brightness_write_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            trigger = os.path.join(directory, "trigger")
            brightness = os.path.join(directory, "brightness")
            with open(trigger, "w", encoding="utf-8") as file:
                file.write("none [default-on]")
            with open(brightness, "w", encoding="utf-8") as file:
                file.write("1")
            real_open = open

            def failing_open(path, mode="r", **kwargs):
                if path == brightness and mode == "w":
                    raise PermissionError("brightness is read-only")
                return real_open(path, mode, **kwargs)

            with mock.patch("builtins.open", side_effect=failing_open), \
                 mock.patch("sys.stderr", new_callable=io.StringIO) as errors:
                self.control.PowerLed(directory).show(True)
            self.assertIn("Cannot control power LED", errors.getvalue())
            with open(trigger, encoding="utf-8") as file:
                self.assertEqual(file.read(), "default-on")

    def test_power_led_retries_failed_restore(self):
        with tempfile.TemporaryDirectory() as directory:
            trigger = os.path.join(directory, "trigger")
            brightness = os.path.join(directory, "brightness")
            with open(trigger, "w", encoding="utf-8") as file:
                file.write("none [default-on]")
            with open(brightness, "w", encoding="utf-8") as file:
                file.write("1")
            led = self.control.PowerLed(directory)
            led.show(False)
            with mock.patch("builtins.open", side_effect=PermissionError("read-only")), \
                 mock.patch("sys.stderr", new_callable=io.StringIO) as errors:
                led.restore()
            self.assertIn("Cannot restore power LED", errors.getvalue())
            led.restore()
            with open(trigger, encoding="utf-8") as file:
                self.assertEqual(file.read(), "default-on")

    def test_button_toggles_simulation_independently_of_boot_setting(self):
        for running, action in ((False, "start"), (True, "stop")):
            with self.subTest(running=running), \
                 mock.patch.object(self.control, "is_sim_running", return_value=running), \
                 mock.patch.object(self.control.subprocess, "run") as run:
                self.control.toggle_sim()
                run.assert_called_once_with(["systemctl", action, "raspicontrol-sim"])

    def test_status_reads_are_cached_and_refreshed_on_transitions(self):
        control = self.control
        limits = mock.Mock()
        limits.window.side_effect = [(True, "day")] * 5 + [(False, "day")]
        limits.blocked_reason.side_effect = [None, None, None, "outside window"]
        with mock.patch.object(control.SimulationLimits, "from_config", return_value=limits), \
             mock.patch.object(control.signal, "signal"), \
             mock.patch.object(control.GPIO, "setmode", create=True), \
             mock.patch.object(control.GPIO, "setup", create=True), \
             mock.patch.object(control.GPIO, "input", return_value=1, create=True), \
             mock.patch.object(control.GPIO, "BCM", 0, create=True), \
             mock.patch.object(control.GPIO, "IN", 0, create=True), \
             mock.patch.object(control.GPIO, "PUD_UP", 0, create=True), \
             mock.patch.object(control.GPIO, "LOW", 0, create=True), \
             mock.patch.object(control, "led_init"), \
             mock.patch.object(control, "led_set"), \
             mock.patch.object(control, "PowerLed") as power_led, \
             mock.patch.object(control, "cleanup"), \
             mock.patch.object(control, "is_sim_running",
                               side_effect=[False, False, False, False, True, False, False]), \
             mock.patch.object(control.time, "monotonic",
                               side_effect=[0, 1, 299, 300, 301, 302, 303]), \
             mock.patch.object(control.time, "sleep", side_effect=[None] * 6 + [StopIteration]):
            with self.assertRaises(StopIteration):
                control.main()
        self.assertEqual(limits.blocked_reason.call_count, 4)
        power_led.return_value.show.assert_called_once_with(False)
        self.assertGreaterEqual(power_led.return_value.restore.call_count, 1)

    def test_both_leds_follow_limit_pattern_and_restore_after_unblocking(self):
        control = self.control
        moments = [0.0, 0.15, 0.25, 0.35, 0.45, 0.55, 2.0, 2.15]
        pattern = [True, False, True, False, True, False, True, False]
        for reason in ("outside the allowed simulation window",
                       "daily simulation time limit reached"):
            limits = mock.Mock()
            limits.window.side_effect = [(False, "day")] * len(moments) + [(True, "day")]
            limits.blocked_reason.side_effect = [reason, None]
            with self.subTest(reason=reason), \
                 mock.patch.object(control.SimulationLimits, "from_config", return_value=limits), \
                 mock.patch.object(control.signal, "signal"), \
                 mock.patch.object(control.GPIO, "setmode", create=True), \
                 mock.patch.object(control.GPIO, "setup", create=True), \
                 mock.patch.object(control.GPIO, "input", return_value=1, create=True), \
                 mock.patch.object(control.GPIO, "BCM", 0, create=True), \
                 mock.patch.object(control.GPIO, "IN", 0, create=True), \
                 mock.patch.object(control.GPIO, "PUD_UP", 0, create=True), \
                 mock.patch.object(control.GPIO, "LOW", 0, create=True), \
                 mock.patch.object(control, "led_init"), \
                 mock.patch.object(control, "led_set") as led_set, \
                 mock.patch.object(control, "PowerLed") as power_led, \
                 mock.patch.object(control, "cleanup"), \
                 mock.patch.object(control, "is_sim_running", return_value=False), \
                 mock.patch.object(control.time, "monotonic", side_effect=moments + [2.2]), \
                 mock.patch.object(control.time, "sleep",
                                   side_effect=[None] * len(moments) + [StopIteration]):
                with self.assertRaises(StopIteration):
                    control.main()
            self.assertEqual(led_set.call_args_list,
                             [mock.call(on) for on in pattern] + [mock.call(False)])
            self.assertEqual(power_led.return_value.show.call_args_list,
                             [mock.call(on) for on in pattern])
            self.assertEqual(power_led.return_value.restore.call_count, 2)


if __name__ == "__main__":
    unittest.main()
