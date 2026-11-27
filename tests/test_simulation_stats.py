import importlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from unittest import mock

import simulation_lifecycle


class SimulationStatsTest(unittest.TestCase):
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
        cls.default_stats_path = cls.simulator.STATS_FILE

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.stats_path = os.path.join(directory.name, "stats.json")
        patcher = mock.patch.object(self.simulator, "STATS_FILE", self.stats_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_stats(self, path, date, moves):
        with open(path, "w", encoding="utf-8") as file:
            json.dump({"date": date, "moves": moves, "clicks": 2,
                       "scrolls": 3, "uptime": 4}, file)

    def test_stats_and_log_share_persistent_directory(self):
        self.assertEqual(os.path.dirname(self.default_stats_path),
                         os.path.dirname(simulation_lifecycle.LOG_FILE))

    def test_current_stats_are_loaded_then_saved(self):
        self.write_stats(self.stats_path, str(datetime.now().date()), 7)
        sim = self.simulator.MouseSim(mock.Mock())
        self.assertEqual((sim.stats_moves, sim.stats_clicks, sim.stats_scrolls, sim.stats_uptime),
                         (7, 2, 3, 4))
        sim.stats_moves += 1
        sim._save_daily_stats()
        with open(self.stats_path, encoding="utf-8") as file:
            self.assertEqual(json.load(file)["moves"], 8)

    def test_missing_stats_start_fresh(self):
        self.assertEqual(self.simulator.MouseSim(mock.Mock()).stats_moves, 0)

    def test_stale_stats_are_not_resumed(self):
        yesterday = str(datetime.now().date() - timedelta(days=1))
        self.write_stats(self.stats_path, yesterday, 7)
        self.assertEqual(self.simulator.MouseSim(mock.Mock()).stats_moves, 0)

    def test_stats_errors_are_reported(self):
        with open(self.stats_path, "w", encoding="utf-8") as file:
            file.write("not json")
        with mock.patch("sys.stderr", new_callable=io.StringIO) as errors:
            sim = self.simulator.MouseSim(mock.Mock())
        self.assertEqual(sim.stats_moves, 0)
        self.assertIn("Cannot read simulation stats", errors.getvalue())

        with mock.patch("builtins.open", side_effect=PermissionError("read-only")), \
             mock.patch("sys.stderr", new_callable=io.StringIO) as errors:
            sim._save_daily_stats()
        self.assertIn("Cannot write simulation stats", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
