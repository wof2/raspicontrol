"""Persistent, per-window limits for the mouse simulation."""

import configparser
import fcntl
import json
import math
import os
import tempfile
import time
from datetime import datetime, timedelta


CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.ini")
STATE_PATH = "/var/lib/raspicontrol/simulation-limit.json"
RESERVATION_SECONDS = 300.0


class LimitReached(Exception):
    """The simulation is outside its allowed window or has used its budget."""


class SimulationLimits:
    def __init__(self, start, end, max_seconds, state_path=STATE_PATH,
                 wall_clock=datetime.now, monotonic=time.monotonic):
        if start == end:
            raise ValueError("simulation allowed_start_time and allowed_end_time must differ")
        if not math.isfinite(max_seconds) or max_seconds <= 0:
            raise ValueError("simulation max_hours must be a positive finite number")
        self.start_time = start
        self.end_time = end
        self.max_seconds = max_seconds
        self.state_path = state_path
        self.wall_clock = wall_clock
        self.monotonic = monotonic
        self.lock_file = None
        self.period = None
        self.reserved_until = None

    @classmethod
    def from_config(cls, config_path=CONFIG_PATH, state_path=STATE_PATH):
        config = configparser.ConfigParser()
        with open(config_path, encoding="utf-8") as file:
            config.read_file(file)

        def parse_time(name, default):
            value = config.get("simulation", name, fallback=default)
            try:
                parsed = datetime.strptime(value, "%H:%M").time()
                if parsed.strftime("%H:%M") != value:
                    raise ValueError
                return parsed
            except ValueError:
                raise ValueError("simulation %s must be in HH:MM format" % name) from None

        return cls(parse_time("allowed_start_time", "08:00"),
                   parse_time("allowed_end_time", "20:00"),
                   config.getfloat("simulation", "max_hours", fallback=8) * 3600,
                   state_path)

    def window(self):
        now = self.wall_clock()
        current = now.time()
        if self.start_time < self.end_time:
            allowed = self.start_time <= current < self.end_time
        else:
            allowed = current >= self.start_time or current < self.end_time
        period = now.date()
        if current < self.start_time:
            period -= timedelta(days=1)
        return allowed, period.isoformat()

    def _read_state(self):
        try:
            with open(self.state_path, encoding="utf-8") as file:
                state = json.load(file)
        except FileNotFoundError:
            return None
        if (not isinstance(state, dict) or
                not isinstance(state.get("period"), str) or
                type(state.get("used_seconds")) not in (int, float) or
                not math.isfinite(state["used_seconds"]) or
                state["used_seconds"] < 0):
            raise ValueError("invalid simulation limit state in %s" % self.state_path)
        try:
            parsed_period = datetime.strptime(state["period"], "%Y-%m-%d").date()
            if parsed_period.isoformat() != state["period"]:
                raise ValueError
        except ValueError:
            raise ValueError("invalid period in simulation limit state") from None
        return state

    def _write_state(self, period, used_seconds):
        directory = os.path.dirname(self.state_path) or "."
        fd, temp_path = tempfile.mkstemp(prefix=".simulation-limit-", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump({"period": period, "used_seconds": used_seconds}, file)
                file.flush()
                os.fsync(file.fileno())
            os.replace(temp_path, self.state_path)
            directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if os.path.exists(temp_path):
                os.unlink(temp_path)

    def blocked_reason(self):
        allowed, period = self.window()
        if not allowed:
            return "outside the allowed simulation window"
        state = self._read_state()
        if state and state["period"] > period:
            raise ValueError("simulation limit state is from a future period; check the system clock")
        if state and state["period"] == period and state["used_seconds"] >= self.max_seconds:
            return "daily simulation time limit reached"
        return None

    def start(self):
        os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        self.lock_file = open(self.state_path + ".lock", "a", encoding="utf-8")
        try:
            try:
                fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("another simulation is already running") from None
            reason = self.blocked_reason()
            if reason:
                raise LimitReached(reason)
            _, self.period = self.window()
            self._reserve(self.monotonic())
        except BaseException:
            self.lock_file.close()
            self.lock_file = None
            raise

    def _reserve(self, now, overrun=0.0):
        state = self._read_state()
        used = state["used_seconds"] if state and state["period"] == self.period else 0.0
        available = self.max_seconds - used
        if available <= 0:
            self.reserved_until = None
            raise LimitReached("daily simulation time limit reached")
        intervals = math.floor(overrun / RESERVATION_SECONDS) + 1
        amount = min(RESERVATION_SECONDS * intervals, available)
        self._write_state(self.period, used + amount)
        self.reserved_until = now + amount

    def check(self):
        while True:
            allowed, period = self.window()
            if not allowed:
                raise LimitReached("outside the allowed simulation window")
            if period != self.period:
                raise LimitReached("simulation window changed; start the simulation again")
            now = self.monotonic()
            if now < self.reserved_until:
                return
            # Charge any overrun instead of granting extra time after a delayed check.
            self._reserve(self.reserved_until, now - self.reserved_until)

    def seconds_until_check(self):
        now = self.wall_clock()
        end_date = now.date()
        if now.time() >= self.end_time:
            end_date += timedelta(days=1)
        until_end = (datetime.combine(end_date, self.end_time) - now).total_seconds()
        return max(0.0, min(until_end, self.reserved_until - self.monotonic()))

    def close(self):
        if self.lock_file is None:
            return
        try:
            if self.reserved_until is not None:
                state = self._read_state()
                if state is None or state["period"] != self.period:
                    raise ValueError("simulation limit state changed while running")
                adjustment = self.monotonic() - self.reserved_until
                used = min(self.max_seconds, max(0.0, state["used_seconds"] + adjustment))
                self._write_state(self.period, used)
        finally:
            self.lock_file.close()
            self.lock_file = None
