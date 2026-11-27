import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import simulation_autostart


ROOT = Path(__file__).resolve().parent.parent


class AutostartConditionTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = Path(self.directory.name) / "config.ini"

    def test_boot_setting_and_default(self):
        for setting, expected in (("", 1), ("auto_start = false\n", 1),
                                  ("auto_start = true\n", 0),
                                  ("auto_start = yes\n", 0)):
            with self.subTest(setting=setting):
                self.config.write_text("[simulation]\n" + setting, encoding="utf-8")
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(simulation_autostart.main(self.config), expected)

    def test_missing_or_invalid_config_is_an_error(self):
        for contents in (None, "[simulation]\nauto_start = invalid\n", "[bad\n"):
            with self.subTest(contents=contents):
                if contents is not None:
                    self.config.write_text(contents, encoding="utf-8")
                errors = io.StringIO()
                with contextlib.redirect_stderr(errors):
                    self.assertEqual(simulation_autostart.main(self.config), 255)
                self.assertIn("Cannot read simulation auto_start", errors.getvalue())


class ServiceInstallationTest(unittest.TestCase):
    def test_install_migrates_existing_simulation_and_enables_boot_condition(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            sudo = directory / "sudo"
            sudo.write_text(
                "#!/bin/bash\n"
                "if [ \"$1\" = tee ]; then\n"
                "  tee \"$TEST_OUTPUT/$(basename \"$2\")\"\n"
                "elif [ \"$1\" = systemctl ]; then\n"
                "  shift\n"
                "  printf '%s\\n' \"$*\" >> \"$TEST_OUTPUT/systemctl.log\"\n"
                "else\n"
                "  exit 1\n"
                "fi\n",
                encoding="utf-8",
            )
            sudo.chmod(0o755)
            env = dict(os.environ, PATH=str(directory) + os.pathsep + os.environ["PATH"],
                       TEST_OUTPUT=str(directory))
            subprocess.run(["bash", str(ROOT / "install_service.sh")], env=env,
                           check=True, capture_output=True, text=True)
            calls = (directory / "systemctl.log").read_text(encoding="utf-8").splitlines()
            self.assertIn("disable raspicontrol-sim.service", calls)
            self.assertNotIn("enable raspicontrol-sim.service", calls)
            self.assertNotIn("start raspicontrol-sim.service", calls)
            self.assertIn("enable raspicontrol-sim-autostart.service", calls)

            unit = (directory / "raspicontrol-sim-autostart.service").read_text(
                encoding="utf-8")
            self.assertIn("ExecCondition=/usr/bin/python3 %s/simulation_autostart.py" % ROOT,
                          unit)
            self.assertIn("ExecStart=/usr/bin/systemctl start raspicontrol-sim.service", unit)
            self.assertIn("WantedBy=multi-user.target", unit)

    def test_uninstall_stops_a_running_disabled_simulation(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            commands = {
                "sudo": "#!/bin/bash\nprintf '%s\\n' \"$*\" >> \"$TEST_OUTPUT/sudo.log\"\n",
                "systemctl": (
                    "#!/bin/bash\n"
                    "if [ \"$1\" = is-enabled ] && "
                    "[ \"$2\" = raspicontrol-sim-autostart.service ]; then exit 0; fi\n"
                    "if [ \"$1\" = is-active ] && "
                    "[ \"$3\" = raspicontrol-sim.service ]; then exit 0; fi\n"
                    "exit 1\n"
                ),
                "bluetoothctl": "#!/bin/bash\nexit 0\n",
            }
            for name, contents in commands.items():
                command = directory / name
                command.write_text(contents, encoding="utf-8")
                command.chmod(0o755)
            env = dict(os.environ, PATH=str(directory) + os.pathsep + os.environ["PATH"],
                       TEST_OUTPUT=str(directory))
            subprocess.run(["bash", str(ROOT / "uninstall.sh")], env=env,
                           check=True, capture_output=True, text=True)
            calls = (directory / "sudo.log").read_text(encoding="utf-8").splitlines()
            self.assertIn("systemctl disable --now raspicontrol-sim-autostart.service", calls)
            self.assertIn("systemctl stop raspicontrol-sim.service", calls)
            self.assertIn("rm -f /etc/systemd/system/raspicontrol-sim-autostart.service", calls)


if __name__ == "__main__":
    unittest.main()
