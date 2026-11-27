import importlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import datetime
from unittest import mock

import simulation_lifecycle
from simulation_limits import LimitReached


class SimulationLifecycleTest(unittest.TestCase):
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
        self.path = os.path.join(directory.name, "state", "simulation.log")
        patcher = mock.patch.object(simulation_lifecycle, "LOG_FILE", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def records(self):
        with open(self.path, encoding="utf-8") as file:
            return [json.loads(line) for line in file]

    def test_multiple_runs_append_timestamped_single_line_records(self):
        simulation_lifecycle.run_logged(lambda: None)
        simulation_lifecycle.run_logged(lambda: "limit\nreached")
        records = self.records()
        self.assertEqual([record["event"] for record in records],
                         ["start", "stop", "start", "stop"])
        self.assertEqual(records[-1]["reason"], "limit\nreached")
        for record in records:
            self.assertIsNotNone(datetime.fromisoformat(record["time"]).utcoffset())
            self.assertEqual(record["pid"], os.getpid())

    def test_limit_stop_is_logged_with_reason(self):
        limits = mock.Mock()
        limits.start.side_effect = LimitReached("outside the allowed simulation window")
        with mock.patch.object(self.simulator, "ALGORITHM", "legacy"), \
             mock.patch.object(self.simulator.SimulationLimits, "from_config",
                               return_value=limits), \
             mock.patch.object(self.simulator.signal, "signal"):
            simulation_lifecycle.run_logged(self.simulator.main)
        records = self.records()
        self.assertEqual([record["event"] for record in records], ["start", "stop"])
        self.assertEqual(records[-1]["reason"], "outside the allowed simulation window")
        limits.close.assert_called_once()

    def test_sigterm_stops_simulation_and_logs_once(self):
        limits = mock.Mock()
        sim = mock.Mock()
        handlers = {}

        def stop():
            handlers[signal.SIGTERM](signal.SIGTERM, None)

        sim.run.side_effect = stop
        with mock.patch.object(self.simulator, "ALGORITHM", "legacy"), \
             mock.patch.object(self.simulator.SimulationLimits, "from_config",
                               return_value=limits), \
             mock.patch.object(self.simulator, "MouseSim", return_value=sim), \
             mock.patch.object(self.simulator.signal, "signal",
                               side_effect=lambda sig, handler: handlers.update({sig: handler})):
            simulation_lifecycle.run_logged(self.simulator.main)
        self.assertFalse(sim.running)
        self.assertEqual([record["event"] for record in self.records()], ["start", "stop"])
        sim._save_daily_stats.assert_called_once()
        limits.close.assert_called_once()

    def test_runtime_and_cleanup_failures_are_logged_and_propagated(self):
        for failure_in in ("run", "cleanup"):
            with self.subTest(failure_in=failure_in):
                limits = mock.Mock()
                sim = mock.Mock()
                if failure_in == "run":
                    sim.run.side_effect = RuntimeError("run\nfailed")
                else:
                    limits.close.side_effect = RuntimeError("cleanup failed")
                with mock.patch.object(self.simulator, "ALGORITHM", "legacy"), \
                     mock.patch.object(self.simulator.SimulationLimits, "from_config",
                                       return_value=limits), \
                     mock.patch.object(self.simulator, "MouseSim", return_value=sim), \
                     mock.patch.object(self.simulator.signal, "signal"):
                    with self.assertRaises(RuntimeError):
                        simulation_lifecycle.run_logged(self.simulator.main)
        records = self.records()
        self.assertEqual([record["event"] for record in records],
                         ["start", "failure", "start", "failure"])
        self.assertEqual(records[1]["reason"], "RuntimeError: run\nfailed")
        self.assertEqual(records[3]["reason"], "RuntimeError: cleanup failed")

    def test_real_entry_point_logs_import_failures(self):
        script = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                              "mouse", "mouse_simulate.py")
        command = (
            "import runpy, sys, simulation_lifecycle; "
            "simulation_lifecycle.LOG_FILE = sys.argv[1]; "
            "sys.modules['dbus'] = None; "
            "runpy.run_path(sys.argv[2], run_name='__main__')"
        )
        result = subprocess.run([sys.executable, "-c", command, self.path, script],
                                capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        records = self.records()
        self.assertEqual([record["event"] for record in records], ["start", "failure"])
        self.assertIn("ModuleNotFoundError", records[-1]["reason"])
        self.assertIn("dbus", records[-1]["reason"])

    def test_log_write_failure_is_reported_without_hiding_simulation_failure(self):
        with mock.patch.object(simulation_lifecycle.os, "open",
                               side_effect=PermissionError("read-only")), \
             mock.patch("sys.stderr") as errors:
            with self.assertRaisesRegex(RuntimeError, "simulation failed"):
                simulation_lifecycle.run_logged(
                    mock.Mock(side_effect=RuntimeError("simulation failed")))
        self.assertEqual(errors.write.call_count, 4)
        self.assertIn("Cannot write simulation lifecycle log",
                      "".join(call.args[0] for call in errors.write.call_args_list))


if __name__ == "__main__":
    unittest.main()
