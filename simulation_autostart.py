#!/usr/bin/python3
"""Systemd boot condition for the optional simulation auto-start."""

import configparser
import sys

from simulation_limits import CONFIG_PATH


def main(config_path=CONFIG_PATH):
    config = configparser.ConfigParser()
    try:
        with open(config_path, encoding="utf-8") as file:
            config.read_file(file)
        enabled = config.getboolean("simulation", "auto_start", fallback=False)
    except (OSError, configparser.Error, ValueError) as error:
        print("Cannot read simulation auto_start: %s" % error, file=sys.stderr)
        return 255

    if not enabled:
        print("Simulation auto-start is disabled.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
